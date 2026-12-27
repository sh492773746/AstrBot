"""Activity acceptance with synthetic Telegram responses and a real SQLite store."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter, TimedOut
from test_superbot_community import community, private  # noqa: F401
from test_superbot_moderation import setup  # noqa: F401

from data.plugins.astrbot_plugin_superbot.activities import Activities
from data.plugins.astrbot_plugin_superbot.activity_ui import public_action
from data.plugins.astrbot_plugin_superbot.group_authority import (
    GroupAuthority,
    versions,
)
from data.plugins.astrbot_plugin_superbot.group_game import GroupGame
from data.plugins.astrbot_plugin_superbot.group_points import migrate
from data.plugins.astrbot_plugin_superbot.store import Rejected, encode

CHAT = "-1001"


@pytest.fixture
def activity_case(community):  # noqa: F811
    """Enable activities in the isolated group and initialize the deletion queue."""
    s = community
    migrate(s.store, CHAT)
    GroupGame(s.runtime)
    s.runtime.activities = Activities(s.runtime)
    s.store.db.execute("UPDATE ga_config SET enabled=1 WHERE chat=?", (CHAT,))
    s.bot.edit_message_text = AsyncMock()
    s.bot.send_message.return_value = SimpleNamespace(message_id=900)
    for uid in range(2, 9):
        s.members[uid] = SimpleNamespace(
            status="member",
            is_member=True,
            user=SimpleNamespace(
                id=uid, is_bot=False, full_name=f"U{uid}", username=""
            ),
        )
    return s


def active(
    s, *, kind="rank", designated=(), minimum=1, preset="standard", identity="a"
):
    """Insert an already delivered fixture panel and its immutable rules."""
    cfg = {
        "kind": kind,
        "title": "Only test prizes",
        "description": "",
        "start": 0,
        "duration": 3600,
        "preset": preset,
        "minimum": minimum,
        "profile": False,
        "link": "",
        "prizes": [f"Prize {i}" for i in range(1, max(1, len(designated)) + 1)],
        "_epoch": list(versions(s.store, CHAT)),
    }
    if designated:
        cfg.update(
            selection="designated",
            winners=[
                {"uid": str(uid), "name": f"Private nominee {uid}"}
                for uid in designated
            ],
        )
    starts, ends = s.clock[0] - 300, s.clock[0] + 60
    s.store.db.execute(
        "INSERT INTO ga_activities(id,chat,actor,state,config,starts,ends,created,message) "
        "VALUES(?,?,?,'active',?,?,?,?,?)",
        (identity, CHAT, "1", encode(cfg), starts, ends, starts, 888),
    )
    return ends


def speech(s, uid, message, *, at=None, strict=1):
    """Record one synthetic speech receipt without storing a message body."""
    s.store.db.execute(
        "INSERT INTO ga_receipts(chat,message,uid,name,at,day,digest,standard,strict) "
        "VALUES(?,?,?,?,?,?,?,1,?)",
        (
            CHAT,
            message,
            str(uid),
            f"U{uid}",
            s.clock[0] - 1 if at is None else at,
            "2026-09-22",
            str(message),
            strict,
        ),
    )


def test_candidate_schema_upgrade_preserves_existing_review(activity_case):
    db = activity_case.store.db
    db.execute("DROP INDEX ga_member_check_due")
    db.execute("ALTER TABLE ga_candidates DROP COLUMN member_check_at")
    db.execute(
        "INSERT INTO ga_candidates(activity,uid,name,position,count,reached,review,reviewer) "
        "VALUES('old','2','U2',1,2,0,'pass','1')"
    )
    for _ in range(2):
        Activities(activity_case.runtime)
        row = db.execute(
            "SELECT uid,position,review,reviewer,member_check_at FROM ga_candidates"
        ).fetchone()
        assert tuple(row) == ("2", 1, "pass", "1", None)


@pytest.mark.asyncio
async def test_designated_enforces_cutoff_and_preserves_prize_positions(activity_case):
    s = activity_case
    service = s.runtime.activities
    cutoff = active(s, designated=(2, 3, 4, 5, 6), minimum=2, preset="strict")
    for uid in (3, 4, 5, 6):
        await service.enroll("a", str(uid), f"U{uid}")
    await service.enroll("a", "3", "U3", leave=True)
    speech(s, 4, 10)
    speech(s, 4, 11, strict=0)
    speech(s, 4, 12, at=cutoff)
    for uid in (5, 6):
        speech(s, uid, uid * 10)
        speech(s, uid, uid * 10 + 1)
    s.members[5].status = "left"
    s.members[6].status = "restricted"
    s.clock[0] = cutoff
    with pytest.raises(Rejected, match="已截止"):
        await service.enroll("a", "2", "U2")
    await service.tick()
    rows = s.store.db.execute(
        "SELECT uid,position,count,review,reason FROM ga_candidates ORDER BY position"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("review:a:1", 1, 0, "hold", "截止前未报名"),
        ("review:a:2", 2, 0, "hold", "已退出报名"),
        ("review:a:3", 3, 1, "hold", "有效发言不足（1/2条）"),
        ("review:a:4", 4, 2, "hold", "核验时已不是本群真人成员"),
        ("6", 5, 2, "pending", ""),
    ]
    async with GroupAuthority(s.runtime).session("1", CHAT):
        with pytest.raises(Rejected, match="待审核"):
            service.finalize("1", "a", service.row("a")["version"])
        with pytest.raises(Rejected, match="只能确认空缺"):
            await service.review(
                "1", "a", rows[0]["uid"], "pass", "", service.row("a")["version"]
            )
        for candidate in rows[:-1]:
            await service.review(
                "1",
                "a",
                candidate["uid"],
                "reject",
                candidate["reason"],
                service.row("a")["version"],
            )
        await service.review("1", "a", "6", "pass", "", service.row("a")["version"])
        service.finalize("1", "a", service.row("a")["version"])
    results = s.store.db.execute("SELECT place,uid FROM ga_results ORDER BY place")
    assert list(map(tuple, results)) == [
        (1, None),
        (2, None),
        (3, None),
        (4, None),
        (5, "6"),
    ]
    await service.tick()
    assert service.row("a")["state"] == "closed"
    assert "tg://user?id=6" in s.bot.send_message.await_args.kwargs["text"]
    assert [
        row["message"]
        for row in s.store.db.execute("SELECT message FROM gt_delete ORDER BY message")
    ] == [888, 900]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rank", "random"])
async def test_auto_activity_keeps_legacy_candidate_flow(activity_case, kind):
    s = activity_case
    service = s.runtime.activities
    cutoff = active(s, kind=kind)
    for uid in (2, 3, 4):
        await service.enroll("a", str(uid), f"U{uid}")
    speech(s, 2, 20)
    speech(s, 3, 30)
    speech(s, 3, 31)
    s.clock[0] = cutoff
    await service.tick()
    assert service.row("a")["state"] == "review"
    rows = [
        tuple(row)
        for row in s.store.db.execute(
            "SELECT uid,count,review FROM ga_candidates ORDER BY position"
        )
    ]
    expected = [("3", 2, "pending"), ("2", 1, "pending")]
    assert rows == expected if kind == "rank" else sorted(rows) == sorted(expected)
    await service.freeze("a")
    assert rows == [
        tuple(row)
        for row in s.store.db.execute(
            "SELECT uid,count,review FROM ga_candidates ORDER BY position"
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("limited", [False, True])
async def test_designated_membership_failure_retries_after_reload(
    activity_case, limited
):
    s = activity_case
    service = s.runtime.activities
    cutoff = active(s, designated=(2, 3))
    for uid in (2, 3):
        await service.enroll("a", str(uid), f"U{uid}")
        speech(s, uid, uid)
    s.clock[0] = cutoff
    s.bot.get_chat_member.reset_mock()

    def lookup(chat, uid):
        if uid == 2:
            if limited:
                raise RetryAfter(timedelta(seconds=60))
            raise TimedOut("synthetic lookup failure")
        return s.members[uid]

    s.bot.get_chat_member.side_effect = lookup
    await service.tick()
    row = s.store.db.execute("SELECT * FROM ga_candidates WHERE position=1").fetchone()
    delay = 61 if limited else 30
    assert row["uid"] == "2"
    assert row["review"] == "hold"
    assert row["reason"] == "暂时无法核验群成员身份，等待重试"
    assert row["member_check_at"] == cutoff + delay
    if limited:
        service = s.runtime.activities = Activities(s.runtime)
    s.clock[0] += 1
    await service.tick()
    assert s.bot.get_chat_member.await_count == (1 if limited else 2)
    async with GroupAuthority(s.runtime).session("1", CHAT):
        with pytest.raises(Rejected, match="待审核"):
            service.finalize("1", "a", service.row("a")["version"])
    service = s.runtime.activities = Activities(s.runtime)
    s.bot.get_chat_member.side_effect = lambda chat, uid: s.members[uid]
    s.clock[0] = cutoff + delay
    s.store.db.execute("UPDATE ga_receipts SET revoked=1 WHERE uid='2'")
    await service.tick()
    row = s.store.db.execute("SELECT * FROM ga_candidates WHERE position=1").fetchone()
    assert (row["uid"], row["position"], row["review"], row["count"]) == (
        "2",
        1,
        "pending",
        1,
    )
    assert row["member_check_at"] is None


@pytest.mark.asyncio
async def test_public_rank_progress_and_rules_do_not_read_designated_names(
    activity_case,
):
    s = activity_case
    service = s.runtime.activities
    cutoff = active(s, kind="random", designated=(2, 3), minimum=2)
    for uid in (2, 4):
        await service.enroll("a", str(uid), f"U{uid}")
    speech(s, 2, 20)
    speech(s, 4, 40)
    speech(s, 4, 41)
    render, _ = service.render("a")
    assert all(
        label not in render[0] for label in ("Private nominee", "等概率", "候补")
    )
    assert "指定成员发奖" in render[0]
    s.clock[0] = cutoff
    await service.tick()
    update = SimpleNamespace(
        message=None,
        effective_chat=s.group,
        effective_user=s.members[2].user,
        callback_query=SimpleNamespace(
            data="ga:a:rank",
            message=SimpleNamespace(message_id=888, from_user=SimpleNamespace(id=9)),
        ),
    )
    for op in ("rank", "progress", "rules"):
        update.callback_query.data = f"ga:a:{op}"
        await public_action(s.runtime, update)
        sent = s.bot.send_message.await_args.kwargs["text"]
        assert "Private nominee" not in sent
        if op == "rank":
            assert "U4 · 2条" in sent
        elif op == "progress":
            assert "我的有效发言：1条" in sent
        else:
            assert "指定成员发奖" in sent and "资格不符的名次空缺" in sent
            assert "等概率" not in sent and "候补" not in sent
    assert s.store.db.execute("SELECT 1 FROM gt_delete WHERE message=900").fetchone()


@pytest.mark.asyncio
async def test_designated_wizard_resumes_next_place_and_rejects_duplicates(
    activity_case,
):
    s = activity_case
    service, ui = s.runtime.activities, s.runtime.ui
    ui.render = AsyncMock()
    update = private()
    async with GroupAuthority(s.runtime).session("1", CHAT):
        identity = service.draft("1", CHAT)
        row = service.row(identity)
        cfg = json.loads(row["config"])
        cfg.update(title="Synthetic", selection="designated", prizes=["A", "B"])
        service.save_draft("1", identity, cfg, row["version"])
    view = {"action": "activity_view", "chat": CHAT, "id": identity}
    await ui.action(update, view)
    update.message = SimpleNamespace(text="完成")
    await ui.input(update, s.store.dialog("1"))
    assert "第1名" in ui.render.await_args.args[1]
    update.message.text = "2"
    await ui.input(update, s.store.dialog("1"))
    await ui.action(
        update,
        next(
            p for label, p in ui.render.await_args.args[2] if label == "保存草稿并返回"
        ),
    )
    assert s.store.dialog("1") is None
    await ui.action(update, view)
    await ui.action(
        update,
        next(p for label, p in ui.render.await_args.args[2] if label == "奖品填完"),
    )
    assert "第2名" in ui.render.await_args.args[1]
    with pytest.raises(Rejected, match="不能占多个名次"):
        await ui.input(update, s.store.dialog("1"))
    s.members[3].status = "left"
    update.message.text = "3"
    with pytest.raises(Rejected, match="仍在本群"):
        await ui.input(update, s.store.dialog("1"))
    s.members[3].status = "member"
    await ui.input(update, s.store.dialog("1"))
    preview = ui.render.await_args.args[1]
    assert "1. U2（UID 2）" in preview and "2. U3（UID 3）" in preview
    await ui.action(
        update,
        next(p for label, p in ui.render.await_args.args[2] if label == "确认发布"),
    )
    assert service.row(identity)["state"] == "publishing"


@pytest.mark.asyncio
async def test_incomplete_designated_list_cannot_publish(activity_case):
    s = activity_case
    service = s.runtime.activities
    async with GroupAuthority(s.runtime).session("1", CHAT):
        identity = service.draft("1", CHAT)
        row = service.row(identity)
        cfg = json.loads(row["config"])
        cfg.update(
            title="Incomplete",
            selection="designated",
            prizes=["A", "B"],
            winners=[{"uid": "2", "name": "U2"}],
        )
        service.save_draft("1", identity, cfg, row["version"])
        with pytest.raises(Rejected, match="活动信息不完整"):
            service.publish("1", identity, service.row(identity)["version"])
    assert service.row(identity)["state"] == "draft"
