"""Group activity queries, durable lotteries and invitation reward evidence."""

import asyncio
import copy
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from astrbot.builtin_stars.wangshangliao_moderation import activities, activity_store
from astrbot.builtin_stars.wangshangliao_moderation.activities import (
    ADMIN_COMMANDS,
    GroupActivities,
)
from astrbot.builtin_stars.wangshangliao_moderation.commands import Commands
from astrbot.builtin_stars.wangshangliao_moderation.syntax import recognize_command
from astrbot.core.platform.sources.wangshangliao.storage import Ledger
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError


def member(uid):
    return {
        "userId": str(uid),
        "nimId": str(900 + int(uid)),
        "userNick": f"Member {uid}",
        "groupMemberNick": f"Member {uid}",
        "accountState": "ACCOUNT_STATE_GOOD",
        "groupRole": "GROUP_ROLE_MEMBER",
    }


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(activities.time, "time", lambda: now[0])
    monkeypatch.setattr(activities, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(activity_store, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(activities, "is_managed_account", lambda uid: str(uid) == "8")
    roster = {str(uid): member(uid) for uid in [1, 2, 3, 4, 9]}
    ledger = Ledger(tmp_path / "messages.sqlite3")
    await ledger.open()
    adapter = SimpleNamespace(
        account="1",
        groups={"5": "905", "6": "906"},
        config={
            "id": "activity-fixture",
            "enable": True,
            "enabled_groups": ["5", "6"],
            "reply_groups": {"5": True},
            "proactive_send": {"enabled": True, "targets": ["5"]},
        },
        stopping=asyncio.Event(),
        connection_state="online",
        ledger=ledger,
        send_reply_text=AsyncMock(return_value="accepted"),
    )

    async def directory(_group):
        return {"complete": True, "groupMemberInfo": list(roster.values())}

    adapter.get_moderation_members = AsyncMock(side_effect=directory)
    mapping = {}

    async def inviters(group, *, members):
        items = []
        for uid in members:
            inviter = mapping.get(uid, "")
            items.append(
                {
                    "member_id": uid,
                    "member_nim_id": roster[uid]["nimId"],
                    "inviter_id": inviter,
                    "inviter_nim_id": roster[inviter]["nimId"]
                    if inviter in roster
                    else "",
                    "status": "attributed" if inviter in roster else "unattributed",
                    "member_state": roster[uid]["accountState"],
                    "inviter_state": roster[inviter]["accountState"]
                    if inviter in roster
                    else "",
                    "apply_id": "verified-record",
                }
            )
        return {
            "group_id": group,
            "complete": True,
            "source": "business_current_member_inviter",
            "items": items,
        }

    adapter.get_group_inviters = AsyncMock(side_effect=inviters)
    config = {"admins_id": ["9"]}
    context = SimpleNamespace(get_config=lambda _: config)
    service = GroupActivities(context)
    yield service, adapter, roster, mapping, now, config
    await ledger.close()


def event(adapter, uid="9", *, private=True, admin=None, mid="message"):
    return SimpleNamespace(
        platform=adapter,
        is_private_chat=lambda: private,
        is_admin=lambda: (uid == "9") if admin is None else admin,
        get_sender_id=lambda: uid,
        get_sender_name=lambda: f"Member {uid}",
        get_group_id=lambda: "" if private else "5",
        unified_msg_origin=f"fixture:{'FriendMessage' if private else 'GroupMessage'}:1/{uid if private else '5'}",
        message_obj=SimpleNamespace(message_id=mid),
        get_extra=lambda _: {"created_at": activities.time.time() * 1000},
        set_extra=Mock(),
    )


async def configure(setup, *, capacity=15):
    service, adapter, _, _, _, _ = setup
    caller = event(adapter)
    for action, argument in [
        ("抽奖奖励", "18元猪脚饭"),
        ("中奖人数", "3"),
        ("抽奖倒计时", "1"),
        ("参与上限", str(capacity)),
        ("领奖联系人", "秦铭"),
    ]:
        assert "已设置" in await service.command(caller, "5", action, argument)
    return caller


def test_lottery_notice_size_boundary():
    from astrbot.builtin_stars.wangshangliao_moderation.activities import (
        GroupActivities,
    )

    notice = GroupActivities._result_notice_text
    assert notice("名" * 2000, 3, "结算时间") == "名" * 2000
    summary = notice("名" * 2001, 3, "结算时间")
    assert len(summary) < 2000
    assert "中奖名单 3" not in summary and "我要领奖 3" in summary
    assert "结算时间" in summary


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [["announce"], []])
async def test_lottery_claims_bound_to_original_identity_and_auto_settled(setup, permissions):
    from astrbot.builtin_stars.wangshangliao_moderation import lottery_claims as claims

    service, adapter, roster, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    roster["2"]["userNick"] = roster["3"]["userNick"] = "同名"
    roster["2"]["groupMemberNick"] = roster["3"]["groupMemberNick"] = "同名"
    roster["1"]["groupRole"] = roster["9"]["groupRole"] = "GROUP_ROLE_ADMIN"
    adapter.members = {"5": {uid: row["nimId"] for uid, row in roster.items()}}
    adapter.config.update(
        _open_integrated=True,
        _open_groups={"5": {"native_role": "GROUP_ROLE_ADMIN"}},
        _open_native_roles={"5": "GROUP_ROLE_ADMIN"},
        _open_managers={"5": ["9"]},
        moderation={"enabled": True, "permissions": {"5": permissions}},
    )
    async def publish(request, *, authorize):
        assert request.action == "announce" and request.group == 5
        assert latest(adapter)["status"] == "finished"
        await authorize()
        return {"status": "verified"}

    adapter.execute_action = AsyncMock(side_effect=publish)
    adapter.quote_message = AsyncMock(return_value={"client": "original", "peer": "902"})
    with closing(activity_store.database(adapter)) as db:
        row = db.execute("SELECT rowid AS number,* FROM lotteries").fetchone()
        db.execute("INSERT INTO lottery_entries VALUES(?,?,?,?,?)", (row["id"], "2", "902", "同名", now[0]))
        db.commit()

    def message(uid, reply=None):
        msg = event(adapter, uid, private=False)
        msg.actor_identity = SimpleNamespace(account=adapter.account, peer=roster[uid]["nimId"], verified_uid=uid)
        payload = {"sender": uid, "recall_route": {"peer": roster[uid]["nimId"], "time": now[0]}}
        if reply is not None:
            payload["reply"] = reply
        msg.get_extra = lambda key: payload if key == "wangshangliao_payload" else None
        return msg

    def guard():
        service.authorize(adapter, "5")

    assert "未开放" in await service.command(message("2"), "5", "我要领奖", "")
    now[0] += 65
    assert "已开奖" in await service.draw(adapter, row["id"])
    await service.draw(adapter, row["id"])
    result = adapter.send_reply_text.await_args
    if permissions:
        adapter.execute_action.assert_awaited_once()
        assert adapter.execute_action.await_args.args[0].text == result.args[2]
    else:
        adapter.execute_action.assert_not_awaited()
    assert f"我要领奖 {row['number']}" in result.args[2]
    assert result.kwargs["auto_recall"] is False
    expected = "领奖登记截止时间：北京时间 01月01日 16:17:45。"
    assert result.args[2].splitlines()[1] == expected
    span = result.kwargs["mentions"][0]
    encoded = result.args[2].encode("utf-16-le")
    assert encoded[span["start"]*2:span["end"]*2].decode("utf-16-le") == "@同名 "
    snapshot = await claims.list_claims(adapter, "5", "", guard)
    assert snapshot["rounds"][0]["notice"] == ("verified" if permissions else "chat_only")
    assert not snapshot["items"][0].get("reference")
    forged = message("2")
    forged.actor_identity.verified_uid = "3"
    assert "未能核实" in await service.command(forged, "5", "我要领奖", "")
    early = message("2")
    early.get_extra("wangshangliao_payload")["recall_route"]["time"] -= 1
    assert "公布后" in await service.command(early, "5", "我要领奖", "")
    assert not (await claims.list_claims(adapter, "5", "", guard))["items"][0].get("reference")
    assert "未中奖" in await service.command(message("3"), "5", "我要领奖", "")
    assert snapshot["rounds"][0]["deadline"] == now[0] + 8 * 3600
    now[0] += 1
    replies = await asyncio.gather(*(
        service.command(message("2"), "5", "我要领奖", str(row["number"])) for _ in range(2)
    ))
    assert replies[0] == replies[1] and "已登记" in replies[0]
    assert expected in replies[0]
    snapshot = await claims.list_claims(adapter, "5", row["id"], guard)
    ref = snapshot["items"][0]["reference"]
    assert ref and ref not in replies[0]
    assert "未开放" in await service.command(message("2"), "5", "我要领奖", "999")
    roster["2"]["nimId"] = adapter.members["5"]["2"] = "999"
    assert "不一致" in await service.command(message("2"), "5", "我要领奖", "")
    roster["2"]["nimId"] = adapter.members["5"]["2"] = "902"
    now[0] = snapshot["rounds"][0]["deadline"] + 3
    result = await service.command(message("2"), "5", "我要领奖", "")
    assert "领奖登记已结束（北京时间 01月01日 16:17:48）" in result
    assert "预计" not in result
    snapshot = await claims.list_claims(adapter, "5", "", guard)
    assert snapshot["items"][0]["settled"] == now[0]
    assert not snapshot["items"][0]["paid"] and "paid_by" not in snapshot["items"][0]
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT paid_by FROM lottery_claims").fetchone()[0] is None
        assert db.execute("SELECT count(*) FROM lottery_claim_archives").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [1, 8, 24])
async def test_auto_settlement_archive_is_atomic_and_restarts(setup, monkeypatch, hours):
    import gzip

    from astrbot.builtin_stars.wangshangliao_moderation import lottery_claims as claims

    service, adapter, _, _, now, _ = setup
    winners = [{"name": "同名", "uid": u, "peer": "90" + u} for u in ("2", "3")]
    with closing(activity_store.database(adapter)) as db:
        number = db.execute(
            "INSERT INTO lotteries(id,account,group_id,prize,status,results) "
            "VALUES('paid-test',?,'5','礼品','finished',?)",
            (adapter.account, json.dumps(winners)),
        ).lastrowid
        db.execute("UPDATE lotteries SET settlement_hours=?", (hours,))
        db.execute("INSERT INTO lottery_claim_rounds VALUES('paid-test',?,'verified')", (now[0],))
        db.execute(
            "INSERT INTO lottery_claims VALUES('paid-test','2','902','AAA',?,NULL,NULL)",
            (now[0]-5,),
        )
        db.commit()
        assert not activity_store.settle_claims(db, "other", "paid-test", now[0]+86401)
    now[0] += hours*3600-1
    await service.tick(adapter)
    with closing(activity_store.database(adapter)) as db:
        assert not db.execute("SELECT 1 FROM lottery_claim_archives").fetchone()
    now[0] += 1
    with monkeypatch.context() as patch:
        patch.setattr(activity_store.gzip, "compress", Mock(side_effect=OSError("disk")))
        await service.tick(adapter)
    with closing(activity_store.database(adapter)) as db:
        assert not db.execute("SELECT 1 FROM lottery_claim_archives").fetchone()
    restarted = GroupActivities(service.context)
    await asyncio.gather(restarted.tick(adapter), service.tick(adapter))
    snapshot = await claims.list_claims(adapter, "5", "", lambda: None)
    assert len(snapshot["items"]) == 2
    assert all(i["settled"] == now[0] and not i.get("paid") for i in snapshot["items"])
    with closing(activity_store.database(adapter)) as db:
        assert tuple(db.execute("SELECT COUNT(*),COUNT(paid) FROM lottery_claims").fetchone()) == (1, 0)
        (archive,) = db.execute("SELECT roster_gzip FROM lottery_claim_archives").fetchall()
        assert json.loads(gzip.decompress(archive[0])) == {
            "number": number,
            "winners": [{"name": "同名", "uid": u} for u in ("2", "3")],
        }


def test_claim_commands_and_settlement_time():
    from datetime import datetime

    from astrbot.builtin_stars.wangshangliao_moderation.lottery_time import (
        settlement_text,
    )
    from astrbot.builtin_stars.wangshangliao_moderation.open_service import (
        recognize_integrated,
    )

    for command in ("我要领奖", "我要领奖 12"):
        assert recognize_integrated(command) == command
        assert recognize_command(command) == command
    assert not recognize_command("我要领奖 12 34")
    assert not recognize_command("核奖 @同名")
    for command in ("核奖", "核奖 12", "@同名😀 以发放", "@带 空格 已发放 21", "@成员 已结算"):
        assert not recognize_integrated(command)
        assert not recognize_command(command)
    for invalid in ("已发放", "以发放", "@一 @二 已发放", "@成员 已发放 0", "@成员 可能已发放"):
        assert not recognize_integrated(invalid)
    deadline = datetime.fromisoformat("2026-12-15T00:00:10.385083+00:00").timestamp()
    assert settlement_text(deadline) == "领奖登记截止时间：北京时间 12月15日 08:00:10。"


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [1, 3, 5])
async def test_entry_reminders_keep_cadence_skip_missed_slots_and_stop_at_end(
    setup, minutes
):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET reminder_minutes=?,duration=3600,entry_phrase=?",
            (minutes, "报名测试，完整口令！"),
        )
    await service.command(caller, "5", "开启抽奖", "")
    opening = adapter.send_reply_text.await_args
    assert opening.kwargs["auto_recall"] is False
    assert "报名测试，完整口令！" in opening.args[2]
    with activity_store.database(adapter) as db:
        db.execute("UPDATE lottery_settings SET prize='下一期',entry_phrase='新口令'")
    adapter.send_reply_text.reset_mock()
    start = now[0]
    step = minutes * 60
    now[0] = start + step - 1
    await service.tick(adapter)
    adapter.send_reply_text.assert_not_awaited()
    now[0] += 4
    await service.tick(adapter)
    call = adapter.send_reply_text.await_args
    assert call.args[1].startswith("lottery-reminder/")
    assert call.args[1].endswith(f"/{int(start + step)}")
    assert call.args[2] == opening.args[2]
    assert call.kwargs["auto_recall"] is False
    now[0] = start + step * 2
    await service.tick(adapter)
    assert adapter.send_reply_text.await_count == 2
    now[0] = start + step * 5 + 4
    await service.tick(adapter)
    await service.tick(adapter)
    assert adapter.send_reply_text.await_count == 3
    now[0] = start + step * 7 - 5
    await service.tick(adapter)
    assert adapter.send_reply_text.await_args.kwargs["auto_recall"] is False
    now[0] = start + step * 7
    with pytest.raises(ProtocolError, match="lottery_closed"):
        adapter.send_reply_text.await_args.kwargs["authorize"]()
    now[0] = start + 3595
    await service.tick(adapter)
    call = adapter.send_reply_text.await_args
    assert call.args[2] == opening.args[2]
    assert call.kwargs["auto_recall"] is False
    now[0] = start + 3600
    with pytest.raises(ProtocolError, match="lottery_closed"):
        call.kwargs["authorize"]()
    await service.tick(adapter)
    assert adapter.send_reply_text.await_args.args[1].startswith("lottery-result/")


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [1, 3, 5])
async def test_two_hour_roster_keeps_five_minute_phrase_and_verified_peers(setup, minutes):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    with activity_store.database(adapter) as db:
        db.execute(
            "UPDATE lottery_settings SET reminder_minutes=?,duration=18000", (minutes,)
        )
    await service.command(caller, "5", "开启抽奖", "")
    opening = adapter.send_reply_text.await_args.args[2]
    adapter.send_reply_text.reset_mock()
    adapter.members = {
        "5": {"2": "902", "3": "903", "4": "904", "6": "996", "7": "907"},
        "6": {"5": "905", "6": "906"},
    }
    row = latest(adapter)
    with activity_store.database(adapter) as db:
        db.executemany(
            "INSERT INTO lottery_entries VALUES(?,?,?,?,?)",
            [
                (row["id"], "2", "902", "同名\U0001f31f", now[0] + 2),
                (row["id"], "3", "903", "同名\U0001f31f", now[0] + 1),
                (row["id"], "4", "904", "９０４", now[0] + 3),
                (row["id"], "5", "905", "已离群", now[0] + 4),
                (row["id"], "6", "906", "映射变化", now[0] + 5),
                ("old", "7", "907", "往期", now[0]),
            ],
        )
    start = now[0]
    for elapsed in (minutes * 60, 7200 - minutes * 60):
        now[0] = start + elapsed
        await service.tick(adapter)
        call = adapter.send_reply_text.await_args
        assert call.args[2] == opening and not call.kwargs.get("mentions")
    assert adapter.send_reply_text.await_count == 2
    adapter.send_reply_text.reset_mock()
    service = GroupActivities(service.context)
    row = latest(adapter)
    now[0] = start + 7200
    await service.remind_entry(adapter, row)
    await service.remind_entry(adapter, row)
    adapter.send_reply_text.assert_awaited_once()
    call = adapter.send_reply_text.await_args
    assert call.kwargs["auto_recall"] is False
    text = call.args[2]
    if minutes != 5:
        assert text == opening and not call.kwargs.get("mentions")
        return
    assert text == opening + "\n已参与人数：5\n@同名\U0001f31f @同名\U0001f31f @群友 "
    assert [m["uid"] for m in call.kwargs["mentions"]] == [903, 902, 904]
    encoded = text.encode("utf-16-le")
    for m in call.kwargs["mentions"]:
        span = encoded[m["start"] * 2 : m["end"] * 2]
        assert span.decode("utf-16-le") == f"@{m['nick']} "
    for elapsed in (7500, 14100, 14400):
        now[0] = start + elapsed
        await service.tick(adapter)
        call = adapter.send_reply_text.await_args
        assert bool(call.kwargs.get("mentions")) == (elapsed == 14400)
    assert adapter.send_reply_text.await_count == 4


@pytest.mark.asyncio
async def test_draw_snapshots_verified_public_numbers_without_leaking_transport_ids(setup):
    service, adapter, roster, _, now, _ = setup
    caller = await configure(setup)
    roster["2"].update(accountId=123456789, groupMemberNick="甲\U0001f600")
    roster["3"]["accountId"] = "555555"
    roster["4"]["accountId"] = 555555
    await service.command(caller, "5", "开启抽奖", "")
    for uid in ("2", "3", "4"):
        await service.command(event(adapter, uid, private=False), "5", "参加抽奖", "")
    now[0] += 61
    await service.tick(adapter)
    call = adapter.send_reply_text.await_args
    text = call.args[2]
    assert text.count("旺商号：123456789") == 1
    assert "555555" not in text and "902" not in text
    assert len(call.kwargs["mentions"]) == 3
    encoded = text.encode("utf-16-le")
    for mention in call.kwargs["mentions"]:
        span = encoded[mention["start"] * 2:mention["end"] * 2]
        assert span.decode("utf-16-le") == f"@{mention['nick']} "
    roster["2"]["accountId"] = "88888"
    assert await service.command(caller, "5", "中奖名单", "") == text


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["prize", "contact", "both"])
async def test_empty_activity_draft_cannot_start_or_post(setup, missing):
    service, adapter, _, _, _, _ = setup
    with activity_store.database(adapter) as db:
        db.execute(
            "INSERT INTO lottery_settings(account,group_id,prize,contact) VALUES(?,?,?,?)",
            (
                adapter.account,
                "5",
                "" if missing in {"prize", "both"} else "Test",
                "" if missing in {"contact", "both"} else "Admin",
            ),
        )
    reply = await service.command(event(adapter), "5", "开启抽奖", "")
    assert "请先私聊设置" in reply
    adapter.send_reply_text.assert_not_awaited()
    with activity_store.database(adapter) as db:
        assert db.execute("SELECT COUNT(*) FROM lotteries").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM invite_credits").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["owner", "group", "account", "disabled"])
async def test_busy_activity_configuration_cannot_survive_revocation(
    setup, tmp_path, change
):
    service, adapter, _, _, _, config = setup
    with closing(activity_store.database(adapter)):
        pass
    blocker = sqlite3.connect(tmp_path / "activities.sqlite3")
    blocker.execute("BEGIN IMMEDIATE")
    work = asyncio.create_task(
        service.command(event(adapter), "5", "抽奖奖励", "test-prize")
    )
    try:
        await asyncio.sleep(0.03)
        assert not work.done()
        if change == "owner":
            config["admins_id"] = []
        elif change == "group":
            adapter.config["enabled_groups"] = []
        elif change == "account":
            adapter.account = "another"
        else:
            adapter.config["_business_active"] = False
        blocker.rollback()
        with pytest.raises(ProtocolError):
            await asyncio.wait_for(work, 3)
        assert blocker.execute("SELECT COUNT(*) FROM lottery_settings").fetchone() == (
            0,
        )
        adapter.send_reply_text.assert_not_awaited()
    finally:
        blocker.rollback()
        blocker.close()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


def latest(adapter):
    with closing(activity_store.database(adapter)) as db:
        return dict(
            db.execute(
                "SELECT * FROM lotteries ORDER BY created DESC,id DESC LIMIT 1"
            ).fetchone()
        )


def credits(adapter):
    with closing(activity_store.database(adapter)) as db:
        return [
            dict(r) for r in db.execute("SELECT * FROM invite_credits ORDER BY member")
        ]


@pytest.mark.asyncio
async def test_fifteen_entries_three_winners_and_single_native_notification(setup):
    service, adapter, roster, _, now, _ = setup
    caller = await configure(setup)
    opened = await service.command(caller, "5", "开启抽奖", "")
    assert "已开启：18元猪脚饭，3 个名额，1 分钟后开奖" in opened
    assert "群通知已受理" in opened and "抽奖状态" in opened
    for uid in range(20, 35):
        roster[str(uid)] = member(uid)
        assert "参加抽奖成功。" in await service.command(
            event(adapter, str(uid), private=False), "5", "参加抽奖", ""
        )
    now[0] += 61
    await service.tick(adapter)
    row = latest(adapter)
    assert row["status"] == "finished" and row["total"] == 15
    results = json.loads(row["results"])
    assert len(results) == 3 and len({r["uid"] for r in results}) == 3
    call = adapter.send_reply_text.await_args
    assert "总共参与：15，综合中奖率20.00%" in call.args[2]
    assert "领奖请联系秦铭" in call.args[2]
    assert len(call.kwargs["mentions"]) == 3
    assert call.kwargs["auto_recall"] is False and call.kwargs["proactive"] is True
    await service.tick(adapter)
    assert adapter.send_reply_text.await_count == 2
    assert json.loads(latest(adapter)["results"]) == results


@pytest.mark.asyncio
async def test_concurrent_duplicate_signup_and_capacity(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup, capacity=3)
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    replies = await asyncio.gather(
        *[service.command(user, "5", "参加抽奖", "") for _ in range(8)]
    )
    assert sum(reply.endswith("参加抽奖成功。") for reply in replies) == 1
    assert replies.count("你已参加本次抽奖，请勿重复报名。") == 7
    for uid in ["3", "4"]:
        assert "成功" in await service.command(
            event(adapter, uid, private=False), "5", "参加抽奖", ""
        )
    assert "已满" in await service.command(
        event(adapter, "9", private=False), "5", "参加抽奖", ""
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("display", ["card", "profile", "sender", "uid"])
async def test_signup_uses_verified_roster_display_names_when_envelope_is_blank(
    setup, display
):
    service, adapter, roster, _, _, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    roster["2"]["groupMemberNick"] = "Verified Group Card"
    roster["2"]["userNick"] = "Verified Profile"
    user.get_sender_name = lambda: ""
    if display != "card":
        roster["2"]["groupMemberNick"] = ""
    if display in {"sender", "uid"}:
        roster["2"]["userNick"] = ""
    if display == "sender":
        user.get_sender_name = lambda: "Envelope Sender"
    expected = {
        "card": "Verified Group Card",
        "profile": "Verified Profile",
        "sender": "Envelope Sender",
        "uid": "2",
    }[display]
    reply = await service.command(user, "5", "参加抽奖", "")
    assert reply.endswith(
        "已参与人数：1\n"
        + (f"{expected}，" if display != "uid" else "")
        + "参加抽奖成功。"
    )
    with closing(activities.database(adapter)) as db:
        entry = db.execute("SELECT * FROM lottery_entries").fetchone()
        assert entry["member"] == "2" and entry["peer"] == "902"
        assert entry["name"] == expected


@pytest.mark.asyncio
async def test_settings_frozen_after_open_and_deadline_rejects_signup(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    assert "不会修改" in await service.command(caller, "5", "抽奖奖励", "新奖品")
    now[0] += 60
    assert "没有开放" in await service.command(
        event(adapter, "2", private=False), "5", "参加抽奖", ""
    )
    assert latest(adapter)["prize"] == "18元猪脚饭"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "private,admin", [(False, True), (False, False), (True, False)]
)
async def test_all_activity_admin_controls_require_private_authority(
    setup, private, admin
):
    service, adapter, _, _, _, _ = setup
    caller = event(adapter, "2", private=private, admin=admin)
    for action in ADMIN_COMMANDS:
        assert await service.command(caller, "5", action, "5") == "无权限"
    adapter.send_reply_text.assert_not_awaited()
    adapter.get_moderation_members.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_command_dispatch_keeps_public_group_queries(setup):
    service, adapter, _, _, _, _ = setup
    commands = Commands(activities=service)
    public = event(adapter, "2", private=False, admin=False)
    assert await commands.run(public, "抽奖状态") == "尚未开启抽奖。"
    assert "尚未开启邀请统计" in await commands.run(public, "我的邀请")
    assert await commands.run(public, "设置邀请奖励 5") is None
    assert not commands.selections
    adapter.send_reply_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("uid", ["2", "9"])
@pytest.mark.parametrize(
    "text", ["群列表", "选择群 1", "抽奖奖励 奖品", "开启抽奖", "抽奖状态"]
)
async def test_private_activity_commands_have_no_dispatch_or_selection(
    setup, uid, text
):
    service, adapter, _, _, _, _ = setup
    service.command = AsyncMock()
    commands = Commands(activities=service)
    assert await commands.run(event(adapter, uid), text) is None
    assert not commands.selections
    service.command.assert_not_awaited()
    adapter.get_moderation_members.assert_not_awaited()
    adapter.send_reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_applied_invitation_record_overrides_provisional_nim_attribution(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = event(adapter)
    assert "已开启" in await service.command(caller, "5", "开启邀请统计", "")
    roster["10"] = member(10)
    mapping["10"] = "2"
    now[0] += 36
    await service.scan_invitations(adapter, "5")
    assert credits(adapter) == [
        {
            "account": "1",
            "group_id": "5",
            "member": "10",
            "inviter": "2",
            "member_peer": "910",
            "inviter_peer": "902",
            "amount": 0,
            "recorded": 1036.0,
        }
    ]
    with closing(activity_store.database(adapter)) as db:
        db.execute(
            "UPDATE invite_attributions SET source='nim_provisional' "
            "WHERE account=? AND group_id=? AND member=?",
            ("1", "5", "10"),
        )
        db.commit()
    mapping["10"] = "3"
    now[0] += 301
    await service.scan_invitations(adapter, "5")
    assert credits(adapter)[0]["inviter"] == "3"
    with closing(activity_store.database(adapter)) as db:
        evidence = dict(
            db.execute(
                "SELECT source,event_id FROM invite_attributions "
                "WHERE account=? AND group_id=? AND member=?",
                ("1", "5", "10"),
            ).fetchone()
        )
    assert evidence == {
        "source": "business_apply_log",
        "event_id": "verified-record",
    }


@pytest.mark.asyncio
async def test_native_join_operator_alone_is_not_invitation_evidence(setup):
    service, adapter, roster, _, now, _ = setup
    caller = event(adapter)
    assert "已开启" in await service.command(caller, "5", "开启邀请统计", "")
    roster["10"] = member(10)
    await adapter.ledger.ingest(
        "1",
        "5",
        "team-invite",
        {
            "kind": "team_invite",
            "inviter_peer": "902",
            "member_peers": ["910"],
        },
    )
    await adapter.ledger.mark("1", "5", "team-invite", "invite_notification")
    now[0] += 36
    await service.scan_invitations(adapter, "5")
    assert credits(adapter) == []
    adapter.get_group_inviters.assert_awaited_once_with("5", members=["10"])
    async with adapter.ledger.db.execute(
        "SELECT state,payload FROM inbox WHERE account=? AND team=? AND message=?",
        ("1", "5", "team-invite"),
    ) as cursor:
        state, payload = await cursor.fetchone()
    assert state == "invite_notification"
    assert json.loads(payload) == {
        "kind": "team_invite",
        "inviter_peer": "902",
        "member_peers": ["910"],
    }


@pytest.mark.asyncio
async def test_no_proactive_grant_no_announcement_and_no_implicit_grants(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    before = copy.deepcopy(adapter.config)
    adapter.config["proactive_send"]["targets"] = []
    with pytest.raises(ProtocolError, match="proactive"):
        await service.command(caller, "5", "开启抽奖", "")
    adapter.send_reply_text.assert_not_awaited()
    assert adapter.config["enabled_groups"] == before["enabled_groups"]


@pytest.mark.asyncio
async def test_removed_or_changed_members_do_not_win_and_empty_draw_finishes(setup):
    service, adapter, roster, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    for uid in ["2", "3"]:
        await service.command(event(adapter, uid, private=False), "5", "参加抽奖", "")
    roster.pop("2")
    roster["3"]["nimId"] = "1999"
    now[0] += 61
    await service.tick(adapter)
    row = latest(adapter)
    assert row["status"] == "finished"
    assert json.loads(row["results"]) == [] and row["total"] == 0
    assert "暂无中奖用户" in adapter.send_reply_text.await_args.args[2]


@pytest.mark.asyncio
async def test_disabled_business_does_not_draw_overdue_lottery(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    now[0] += 61
    adapter.config["_business_active"] = False
    before = dict(latest(adapter))
    sent = adapter.send_reply_text.await_count
    await service.tick(adapter)
    assert dict(latest(adapter)) == before
    assert adapter.send_reply_text.await_count == sent


@pytest.mark.asyncio
async def test_unknown_publication_retains_winners_without_reroll(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    await service.command(event(adapter, "2", private=False), "5", "参加抽奖", "")
    adapter.send_reply_text.return_value = "unknown"
    now[0] += 61
    await service.tick(adapter)
    row = latest(adapter)
    assert row["status"] == "result_unknown" and len(json.loads(row["results"])) == 1
    await service.tick(adapter)
    assert adapter.send_reply_text.await_count == 2
    assert "Member 2" in await service.command(caller, "5", "中奖名单", "")


@pytest.mark.asyncio
async def test_restart_uncertain_boundary_never_republishes_or_rerolls(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    row = latest(adapter)
    with closing(activity_store.database(adapter)) as db, db:
        db.execute(
            "UPDATE lotteries SET status='drawing',results=?,total=1 WHERE id=?",
            (json.dumps([{"uid": "2", "peer": "902", "name": "Member 2"}]), row["id"]),
        )
    now[0] += 61
    restarted = GroupActivities(service.context)
    await restarted.tick(adapter)
    assert latest(adapter)["status"] == "result_unknown"
    assert adapter.send_reply_text.await_count == 1


@pytest.mark.asyncio
async def test_offline_resume_and_creator_revocation(setup):
    service, adapter, _, _, now, config = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    now[0] += 61
    adapter.connection_state = "reconnecting"
    await service.tick(adapter)
    assert latest(adapter)["status"] == "open"
    adapter.connection_state = "online"
    config["admins_id"] = []
    await service.tick(adapter)
    assert latest(adapter)["status"] == "blocked"
    assert adapter.send_reply_text.await_count == 1
    config["admins_id"] = ["9"]
    assert "已开奖" in await service.command(caller, "5", "立即开奖", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,value",
    [
        ("中奖人数", "0"),
        ("中奖人数", "101"),
        ("中奖人数", "３"),
        ("抽奖倒计时", "0"),
        ("抽奖倒计时", "10081"),
        ("参与上限", "-1"),
        ("参与上限", "10001"),
        ("抽奖邀请门槛", "1.5"),
        ("领奖联系人", ""),
        ("设置邀请奖励", "-1"),
        ("设置邀请奖励", "1.001"),
        ("设置邀请奖励", "1000000"),
        ("设置邀请奖励", "NaN"),
    ],
)
async def test_invalid_settings_never_post_or_award(setup, action, value):
    service, adapter, _, _, _, _ = setup
    response = await service.command(event(adapter), "5", action, value)
    assert "已设置" not in response
    assert credits(adapter) == []
    adapter.send_reply_text.assert_not_awaited()


async def enable_rewards(setup, rate="5"):
    service, adapter, _, _, _, _ = setup
    caller = event(adapter)
    assert "已设置" in await service.command(caller, "5", "设置邀请奖励", rate)
    assert "已开启" in await service.command(caller, "5", "开启邀请奖励", "")
    return caller


@pytest.mark.asyncio
async def test_baseline_then_native_invitation_reward_exactly_once(setup):
    service, adapter, roster, mapping, now, _ = setup
    await enable_rewards(setup, "5.25")
    mapping["3"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert credits(adapter) == []
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert len(credits(adapter)) == 1
    assert (
        credits(adapter)[0]["amount"] == 525 and credits(adapter)[0]["inviter"] == "2"
    )
    now[0] += 36
    await service.tick(adapter)
    roster.pop("6")
    now[0] += 36
    await service.tick(adapter)
    roster["6"] = member("6")
    mapping["6"] = "4"
    now[0] += 36
    await service.tick(adapter)
    assert len(credits(adapter)) == 1 and credits(adapter)[0]["inviter"] == "2"
    result = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )
    assert (
        "累计有效邀请：1 人" in result
        and "当前在群：1 人" in result
        and "目前已退群：0 人" in result
        and "5.25 积分" in result
    )
    roster.pop("6")
    now[0] += 36
    await service.tick(adapter)
    result = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )
    assert "当前在群：0 人" in result and "目前已退群：1 人" in result
    overview = await service.command(event(adapter), "5", "邀请统计", "")
    assert (
        "Member 2：邀请 1 人｜在群 0 人｜退群 1 人" in overview
        and "累计有效邀请：1 人" in overview
    )
    roster["6"] = member("6")
    now[0] += 36
    await service.tick(adapter)
    restored = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )
    assert "当前在群：1 人" in restored and "目前已退群：0 人" in restored


@pytest.mark.asyncio
async def test_member_can_only_read_own_confirmed_invitee_names(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = event(adapter)
    assert "已开启" in await service.command(caller, "5", "开启邀请统计", "")
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)

    details = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请明细", ""
    )
    assert "我邀请的成员" in details
    assert "Member 6（在群）" in details

    roster.pop("6")
    now[0] += 36
    await service.tick(adapter)
    details = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请明细", ""
    )
    assert "Member 6（已退群）" in details

    explanation = await service.command(
        event(adapter, "2", private=False), "5", "邀请统计说明", ""
    )
    assert "统计开启后首次入群" in explanation
    assert "机器人账号" in explanation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["pending", "unattributed", "self", "bot", "bad_peer", "banned"]
)
async def test_pending_ambiguous_self_bot_or_mismatched_invites_never_award(
    setup, kind
):
    service, adapter, roster, mapping, now, _ = setup
    await enable_rewards(setup)
    uid = "8" if kind == "bot" else "6"
    if kind != "pending":
        roster[uid] = member(uid)
    mapping[uid] = "" if kind == "unattributed" else uid if kind == "self" else "2"
    if kind == "banned":
        roster[uid]["accountState"] = "ACCOUNT_STATE_BAN"
    if kind == "bad_peer":
        original = adapter.get_group_inviters.side_effect

        async def forged(group, *, members):
            result = await original(group, members=members)
            result["items"][0]["inviter_nim_id"] = "9999"
            return result

        adapter.get_group_inviters.side_effect = forged
    now[0] += 36
    await service.tick(adapter)
    assert credits(adapter) == []


@pytest.mark.asyncio
async def test_rate_changes_do_not_reprice_pending_or_paid_credits(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = await enable_rewards(setup)
    roster["6"] = member("6")
    now[0] += 36
    await service.tick(adapter)
    assert credits(adapter) == []
    await service.command(caller, "5", "设置邀请奖励", "10")
    mapping["6"] = "2"
    roster["7"] = member("7")
    mapping["7"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert {r["member"]: r["amount"] for r in credits(adapter)} == {"6": 500, "7": 1000}


@pytest.mark.asyncio
async def test_pause_resume_rebaselines_and_preserves_credits(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = await enable_rewards(setup)
    await service.command(caller, "5", "暂停邀请奖励", "")
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    await service.command(caller, "5", "开启邀请奖励", "")
    now[0] += 36
    await service.tick(adapter)
    # The invite happened while rewards were paused, so it remains a
    # tracked invitation with a zero reward instead of being repriced later.
    assert [(row["member"], row["amount"]) for row in credits(adapter)] == [("6", 0)]
    roster["7"] = member("7")
    mapping["7"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert {r["member"]: r["amount"] for r in credits(adapter)} == {
        "6": 0,
        "7": 500,
    }


@pytest.mark.asyncio
async def test_paused_rewards_continue_refreshing_credited_member_presence(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = await enable_rewards(setup)
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert [r["member"] for r in credits(adapter)] == ["6"]
    await service.command(caller, "5", "暂停邀请奖励", "")
    roster.pop("6")
    now[0] += 36
    await service.tick(adapter)
    result = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )
    assert "当前在群：0 人" in result and "目前已退群：1 人" in result
    assert [r["member"] for r in credits(adapter)] == ["6"]


@pytest.mark.asyncio
async def test_invitation_gate_and_uniform_credit_lookup(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = await enable_rewards(setup)
    await configure(setup)
    await service.command(caller, "5", "抽奖邀请门槛", "1")
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    assert "当前为0" in await service.command(user, "5", "参加抽奖", "")
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert "参加抽奖成功。" in await service.command(user, "5", "参加抽奖", "")


@pytest.mark.asyncio
async def test_historical_results_and_settings_remain_queryable(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    settings = await service.command(caller, "5", "抽奖设置", "")
    assert "18元猪脚饭" in settings and "中奖人数：3" in settings
    await service.command(caller, "5", "开启抽奖", "")
    await service.command(event(adapter, "2", private=False), "5", "参加抽奖", "")
    await service.command(caller, "5", "立即开奖", "")
    await service.command(caller, "5", "抽奖奖励", "下一期奖品")
    await service.command(event(adapter, mid="next"), "5", "开启抽奖", "")
    records = await service.command(caller, "5", "抽奖记录", "")
    assert "第1期" in records and "第2期" in records
    result = await service.command(caller, "5", "中奖名单", "1")
    assert "18元猪脚饭" in result and "Member 2" in result
    assert "尚未开奖" in await service.command(caller, "5", "中奖名单", "")


@pytest.mark.asyncio
async def test_old_or_unverified_signup_does_not_enroll(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    for payload in [
        {},
        {"created_at": 0},
        {"created_at": 999000},
        {"created_at": "1000000"},
    ]:
        user.get_extra = lambda _, p=payload: p
        assert "已过期" in await service.command(user, "5", "参加抽奖", "")
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT COUNT(*) FROM lottery_entries").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [1, 360, 899])
async def test_mobile_signup_uses_transport_time_throughout_fifteen_minutes(
    setup, elapsed
):
    from astrbot.core.platform.sources.wangshangliao.adapter import message_timestamp

    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "抽奖倒计时", "15")
    await service.command(caller, "5", "开启抽奖", "")
    now[0] += elapsed
    user = event(adapter, "2", private=False)
    stamp = message_timestamp(
        SimpleNamespace(created_at=0), {7: str(int(now[0] * 1000))}
    )
    user.get_extra = lambda _: {"created_at": stamp}
    assert "参加抽奖成功。" in await service.command(user, "5", "参加抽奖", "")
    assert (
        await service.command(user, "5", "参加抽奖", "")
        == "你已参加本次抽奖，请勿重复报名。"
    )


@pytest.mark.asyncio
async def test_mobile_historical_signup_cannot_use_receive_time(setup):
    from astrbot.core.platform.sources.wangshangliao.adapter import message_timestamp

    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "抽奖倒计时", "15")
    await service.command(caller, "5", "开启抽奖", "")
    now[0] += 600
    user = event(adapter, "2", private=False)
    for server_time in ["999000", "1001000", "1606000"]:
        stamp = message_timestamp(SimpleNamespace(created_at=0), {7: server_time})
        user.get_extra = lambda _, value=stamp: {"created_at": value}
        assert "已过期" in await service.command(user, "5", "参加抽奖", "")
    now[0] = 1900
    assert "没有开放报名" in await service.command(user, "5", "参加抽奖", "")


@pytest.mark.asyncio
async def test_lottery_cancellation_notice_is_kept(setup):
    service, adapter, _, _, _, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    assert "已取消" in await service.command(caller, "5", "取消抽奖", "")
    assert adapter.send_reply_text.await_args.kwargs["auto_recall"] is False


@pytest.mark.asyncio
async def test_lottery_status_closes_registration_before_worker_draw(setup):
    service, adapter, _, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    user = event(adapter, "2", private=False)
    assert "报名中" in await service.command(user, "5", "抽奖状态", "")
    now[0] += 60
    reply = await service.command(user, "5", "抽奖状态", "")
    assert "报名已截止，等待开奖" in reply and "剩余：0 秒" in reply
    assert "报名中" not in reply
    assert "没有开放报名" in await service.command(user, "5", "参加抽奖", "")
    assert latest(adapter)["status"] == "open"
    await service.tick(adapter)
    assert "已开奖" in await service.command(user, "5", "抽奖状态", "")


@pytest.mark.asyncio
async def test_signup_rechecks_deadline_after_slow_member_lookup(setup):
    service, adapter, roster, _, now, _ = setup
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    now[0] += 59
    user = event(adapter, "2", private=False)
    user.get_extra = lambda _: {"created_at": 1059000}

    async def slow_roster(_group):
        now[0] += 2
        return {"complete": True, "groupMemberInfo": list(roster.values())}

    adapter.get_moderation_members.side_effect = slow_roster
    assert await service.command(user, "5", "参加抽奖", "") == "报名已截止。"
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT COUNT(*) FROM lottery_entries").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_new_account_and_group_never_see_old_rewards_or_lotteries(setup):
    service, adapter, _, _, _, config = setup
    await enable_rewards(setup)
    caller = await configure(setup)
    await service.command(caller, "5", "开启抽奖", "")
    assert "尚未开启" in await service.command(event(adapter), "6", "抽奖状态", "")
    adapter.account = "11"
    result = await service.command(event(adapter), "5", "抽奖状态", "")
    assert result == "尚未开启抽奖。"
    assert "尚未开启邀请统计" in await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )


@pytest.mark.asyncio
async def test_tracking_without_rewards_records_verified_invites_and_presence(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = event(adapter)
    started = await service.command(caller, "5", "开启邀请统计", "")
    assert "统计已开启" in started and "统计起点：" in started
    with closing(activity_store.database(adapter)) as db:
        assert (
            db.execute("SELECT tracking_started_at FROM invite_rules").fetchone()[0]
            == now[0]
        )
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert [
        (row["member"], row["inviter"], row["amount"]) for row in credits(adapter)
    ] == [("6", "2", 0)]
    own = await service.command(event(adapter, "2", private=False), "5", "我的邀请", "")
    assert "累计有效邀请：1 人" in own
    assert "累计奖励：0.00 积分" in own
    assert "每人奖励：管理员未设置奖励" in own
    assert "奖励状态：" not in own
    assert "统计起点：" not in own
    assert "为什么没统计" not in own


@pytest.mark.asyncio
async def test_public_invitation_summary_is_concise_for_zero_and_paused_rewards(setup):
    service, adapter, _, _, _, _ = setup
    caller = event(adapter)
    await service.command(caller, "5", "开启邀请统计", "")
    user = event(adapter, "2", private=False)
    for action in ("我的邀请", "邀请奖励"):
        text = await service.command(user, "5", action, "")
        assert "累计有效邀请：0 人" in text
        assert "每人奖励：管理员未设置奖励" in text
        for removed in ("统计起点", "奖励状态", "为什么没统计", "未统计到邀请"):
            assert removed not in text
    assert await service.command(user, "5", "我的邀请明细", "") == "🎟️ 暂无已确认邀请。"
    await service.command(caller, "5", "设置邀请奖励", "5")
    await service.command(caller, "5", "开启邀请奖励", "")
    text = await service.command(user, "5", "我的邀请", "")
    assert "每人奖励：5.00 积分" in text
    assert "奖励状态" not in text
    await service.command(caller, "5", "暂停邀请奖励", "")
    text = await service.command(user, "5", "我的邀请", "")
    assert "每人奖励：管理员未设置奖励" in text


@pytest.mark.asyncio
async def test_cashback_queries_use_live_group_rate_and_sender_only(setup, tmp_path):
    from astrbot.builtin_stars.wangshangliao_moderation.cashback import CashbackService
    from astrbot.builtin_stars.wangshangliao_moderation.cashback_runtime import (
        CashbackRuntime,
    )

    service, adapter, _, _, _, _ = setup
    context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[adapter])
    )
    adapter.config["type"] = "wangshangliao"
    cash = CashbackService(context, tmp_path / "cash", adapter.config["id"])
    runtime = CashbackRuntime(context)
    runtime.service = cash
    service.cashback = runtime
    owner = "owner@example.com"
    cash.store.bootstrap([{"email": owner, "name": "Cash Admin"}])
    cash.store.save_cashier(owner, "9", "testfork", True, 0)
    members = {
        uid: {
            "name": f"Cash Member {uid}",
            "peer": str(900 + int(uid)),
            "eligible": True,
        }
        for uid in ("2", "3")
    }
    cash.store.configure(
        owner,
        {
            "id": "5",
            "name": "Cash Group",
            "bot_id": adapter.config["id"],
            "account": adapter.account,
            "contact": "微信：cashier_test",
            "enabled": True,
            "rate": 500,
            "version": 0,
        },
        members,
        set(),
    )
    user = event(adapter, "2", private=False)
    # Cash queries work without enabling or writing the old points rules.
    for action in ("我的邀请", "邀请奖励"):
        text = await service.command(user, "5", action, "")
        assert "普通成员单价：5.00 元" in text
        assert "待结账：0.00 元" in text
        assert "如核算有问题，请联系本群结账员：微信：cashier_test。" in text
        assert "UID" not in text
        assert "管理员未设置奖励" not in text and "积分" not in text
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT COUNT(*) FROM invite_rules").fetchone()[0] == 0
    members.update(
        {
            uid: {
                "name": f"Cash Member {uid}",
                "peer": str(900 + int(uid)),
                "eligible": True,
            }
            for uid in ("6", "7")
        }
    )
    evidence = [
        {
            "member": "6",
            "inviter": "2",
            "source": "business_apply_log",
            "event_id": "cash6",
        },
        {
            "member": "7",
            "inviter": "3",
            "source": "business_apply_log",
            "event_id": "cash7",
        },
    ]
    cash.store.snapshot("5", adapter.config["id"], adapter.account, members, evidence)
    text = await service.command(user, "5", "我的邀请", "")
    assert "返现邀请记录：1 人" in text and "待结账：5.00 元" in text
    detail = await service.command(user, "5", "我的邀请明细", "")
    assert "Cash Member 6（在群，待结账）" in detail
    assert "Cash Member 7" not in detail and owner not in text
    with cash.store.connect() as db:
        row = db.execute("SELECT id,version FROM entries WHERE member='6'").fetchone()
    cash.store.mutate(owner, "5", "pay", [dict(row)], "fixture-cash-pay-001")
    text = await service.command(user, "5", "我的邀请", "")
    assert "待结账：0.00 元" in text and "已结账：5.00 元" in text
    config = {**cash.store.get_group("5"), "enabled": False}
    cash.store.configure(owner, config, None, set())
    text = await service.command(user, "5", "我的邀请", "")
    assert "返现已暂停" in text and "已结账：5.00 元" in text
    assert "管理员未设置奖励" not in text
    await service.command(event(adapter), "5", "设置邀请奖励", "3")
    await service.command(event(adapter), "5", "开启邀请奖励", "")
    text = await service.command(user, "5", "我的邀请", "")
    assert "每人积分奖励：3.00 积分" in text and "已结账：5.00 元" in text
    from astrbot.builtin_stars.wangshangliao_moderation.cashback_store import (
        CashbackError,
    )

    with pytest.raises(CashbackError, match="query_scope"):
        await cash.invitation_reply(user, "6", "我的邀请")
    with pytest.raises(CashbackError, match="query_scope"):
        await cash.invitation_reply(event(adapter, "2", private=True), "5", "我的邀请")
    # Removing collector scope must not leak its cash records through another bot.
    adapter.config["enabled_groups"] = ["6"]
    other_group_event = event(adapter, "2", private=False)
    other_group_event.get_group_id = lambda: "6"
    assert await cash.invitation_reply(other_group_event, "6", "我的邀请") is None


@pytest.mark.asyncio
async def test_cashback_failure_does_not_claim_rewards_unconfigured(setup):
    from astrbot.builtin_stars.wangshangliao_moderation.cashback_runtime import (
        CashbackRuntime,
    )

    service, adapter, *_ = setup
    runtime = CashbackRuntime(None)
    runtime.service = SimpleNamespace(
        invitation_reply=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    service.cashback = runtime
    text = await service.command(
        event(adapter, "2", private=False), "5", "我的邀请", ""
    )
    assert "暂时查询不了" in text
    assert "管理员未设置奖励" not in text


@pytest.mark.asyncio
async def test_enabling_rewards_does_not_reprice_tracked_invites(setup):
    service, adapter, roster, mapping, now, _ = setup
    caller = event(adapter)
    await service.command(caller, "5", "开启邀请统计", "")
    roster["6"] = member("6")
    mapping["6"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert [(row["member"], row["amount"]) for row in credits(adapter)] == [("6", 0)]
    await service.command(caller, "5", "设置邀请奖励", "5")
    assert "已开启" in await service.command(caller, "5", "开启邀请奖励", "")
    roster["7"] = member("7")
    mapping["7"] = "2"
    now[0] += 36
    await service.tick(adapter)
    assert {row["member"]: row["amount"] for row in credits(adapter)} == {
        "6": 0,
        "7": 500,
    }


@pytest.mark.asyncio
async def test_revoked_reward_owner_pauses_without_awarding(setup):
    service, adapter, roster, mapping, now, config = setup
    await enable_rewards(setup)
    roster["6"] = member("6")
    mapping["6"] = "2"
    config["admins_id"] = []
    now[0] += 36
    await service.tick(adapter)
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT enabled FROM invite_rules").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM invite_credits").fetchone()[0] == 0
    adapter.get_group_inviters.assert_not_awaited()


@pytest.mark.asyncio
async def test_identity_change_after_invitation_read_never_credits(setup):
    service, adapter, roster, mapping, now, _ = setup
    await enable_rewards(setup)
    roster["6"] = member("6")
    mapping["6"] = "2"
    original = adapter.get_group_inviters.side_effect

    async def changed(group, *, members):
        result = await original(group, members=members)
        adapter.account = "11"
        return result

    adapter.get_group_inviters.side_effect = changed
    now[0] += 36
    await service.tick(adapter)
    with closing(activity_store.database(adapter)) as db:
        assert db.execute("SELECT COUNT(*) FROM invite_credits").fetchone()[0] == 0


@pytest.mark.parametrize(
    "text",
    [
        "参加抽奖",
        "抽奖状态",
        "我的邀请",
        "邀请奖励",
        "我的邀请明细",
        "我拉了谁",
        "我邀请了谁",
        "为什么没统计",
        "邀请统计说明",
        "开启抽奖",
        "立即开奖",
        "取消抽奖",
        "中奖名单",
        "抽奖奖励 18元猪脚饭",
        "中奖人数 3",
        "抽奖倒计时 10",
        "参与上限 15",
        "抽奖邀请门槛 3",
        "领奖联系人 秦铭",
        "设置邀请奖励 5.25",
        "开启邀请统计",
        "暂停邀请统计",
        "开启邀请奖励",
        "邀请奖励状态",
        "邀请记录",
        "邀请统计",
        "暂停邀请奖励",
    ],
)
def test_activity_commands_are_exact_bare_commands(text):
    expected = {
        "我拉了谁": "我的邀请明细",
        "我邀请了谁": "我的邀请明细",
        "为什么没统计": "邀请统计说明",
    }.get(text, text)
    assert recognize_command(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "有人说参加抽奖",
        "参加抽奖吗",
        "不开启抽奖",
        "参加抽奖 2",
        "我的邀请 别人",
        "邀请统计 有谁",
        "中奖名单\n开启抽奖",
        "抽奖奖励",
        "设置邀请奖励",
    ],
)
def test_activity_keywords_in_chat_do_not_execute(text):
    assert recognize_command(text) == ""
