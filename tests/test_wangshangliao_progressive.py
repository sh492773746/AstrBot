"""Progressive paired sanctions, deduplication and independent failure evidence."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import content_rules, policy
from astrbot.core.platform.sources.wangshangliao import automatic, progressive
from astrbot.core.platform.sources.wangshangliao.policy import validate_policy
from astrbot.core.platform.sources.wangshangliao.progression_store import (
    ProgressionStore,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from tests.fixtures.wsl_actions import bind_action_port


@pytest.fixture
def bot(tmp_path, monkeypatch):
    for module in (automatic, content_rules):
        monkeypatch.setattr(module, "instance_dir", lambda _: tmp_path)
    adapter = SimpleNamespace(
        account="1",
        config={
            "id": "fixture",
            "enabled_groups": ["5"],
            "moderation": {
                "enabled": True,
                "automation_enabled": True,
                "progressive_mute": True,
                "recall_enabled": True,
                "content_rules_since": time.time() - 60,
                "permissions": {"5": ["mute", "recall", "kick"]},
                "auto_kick": {"5": True},
                "mute_keywords": ["badword"],
                "kick_keywords": ["severeword"],
            },
        },
        members={"5": {"2": "22"}},
        get_moderation_members=AsyncMock(
            return_value={
                "complete": True,
                "groupMemberInfo": [
                    {"userId": "2", "nimId": "22", "groupRole": "GROUP_ROLE_MEMBER"},
                ],
            }
        ),
        diagnostics=SimpleNamespace(emit=Mock()),
        recall_violation=AsyncMock(return_value="accepted"),
        send_text=AsyncMock(),
    )

    async def execute(
        operation, action, group, member, text="", *, minutes=1, action_check=None
    ):
        if action_check:
            await action_check()
        if action == "kick":
            automatic.authorize_kick(adapter, operation, str(group), str(member))
        receipt = {
            "action": action,
            "group": group,
            "member": member,
            "minutes": minutes,
            "status": "accepted",
            "operation": operation,
        }
        with closing(automatic.database(adapter)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,digest TEXT,result TEXT)"
            )
            db.execute(
                "INSERT INTO operations VALUES(?,'fixture',?)",
                (operation, json.dumps(receipt)),
            )
        return receipt

    adapter.execute_moderation = AsyncMock(side_effect=execute)
    bind_action_port(adapter)
    # Existing escalation tests start after the three recall-only warnings.
    with closing(automatic.database(adapter)) as db, db:
        db.execute(
            "CREATE TABLE progressive_warnings(account TEXT,group_id TEXT,member TEXT,message TEXT,status TEXT,PRIMARY KEY(account,group_id,member,message))"
        )
        db.executemany(
            "INSERT INTO progressive_warnings VALUES('1','5','2',?,'accepted')",
            [(f"warning-{n}",) for n in range(3)],
        )
    return adapter


def payload(text="badword"):
    return {
        "sender": "2",
        "text": text,
        "recall_route": {"time": str(int(time.time() * 1000))},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "进来观看每人送18🧧",
        "开会了 进来观看每人送18🧧",
        "三个8，569大海团队正在开会 进来看的送18🧧",
    ],
)
async def test_meeting_reward_ad_uses_existing_mute_after_warnings(bot, tmp_path, text):
    assert await content_rules.enforce(bot, "5", "meeting-ad", payload(text))
    call = bot.execute_moderation.await_args
    assert call.args[1] == "mute"
    assert call.kwargs["minutes"] == 1
    bot.recall_violation.assert_awaited_once()
    with sqlite3.connect(tmp_path / "moderation.sqlite3") as db:
        assert db.execute(
            "SELECT category,status FROM content_violations WHERE message='meeting-ad'"
        ).fetchone() == ("external_promotion", "muted")


@pytest.mark.asyncio
async def test_busy_progression_ledger_does_not_block_loop_or_bypass_revocation(
    bot, tmp_path
):
    store = bot._progression_store = ProgressionStore(tmp_path / "moderation.sqlite3")
    await asyncio.to_thread(store.initialize)
    blocker = sqlite3.connect(store.path)
    blocker.execute("BEGIN IMMEDIATE")
    work = asyncio.create_task(progressive.enforce(bot, "5", "2", "blocked"))
    try:
        before = time.monotonic()
        await asyncio.sleep(0.05)
        assert time.monotonic() - before < 0.5
        assert not work.done()
        bot.config["moderation"]["permissions"] = {}
        blocker.rollback()
        with pytest.raises(ProtocolError):
            await work
        bot.recall_violation.assert_not_awaited()
        bot.execute_moderation.assert_not_awaited()
    finally:
        blocker.close()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.asyncio
async def test_progression_duplicate_reservation_is_atomic(tmp_path):
    store = ProgressionStore(tmp_path / "moderation.sqlite3")
    results = await asyncio.gather(
        *[
            asyncio.to_thread(store.reserve, "same", "1", "5", "2", "m")
            for _ in range(8)
        ]
    )
    assert sum(previous is None for _, previous in results) == 1
    assert all(warnings == 0 for warnings, _ in results)


@pytest.mark.asyncio
async def test_three_recalls_then_progressive_mutes_without_kick(bot):
    bot.config["moderation"]["auto_kick"] = {}
    with closing(automatic.database(bot)) as db, db:
        db.execute("DELETE FROM progressive_warnings")
    for mid in range(7):
        await policy.handle(bot, "5", str(mid), payload())
        if mid < 3:
            bot.execute_moderation.assert_not_awaited()
    assert [c.kwargs["minutes"] for c in bot.execute_moderation.await_args_list] == [
        1,
        3,
        10,
    ]
    assert bot.recall_violation.await_count == 7
    await policy.handle(bot, "5", "0", payload())
    assert bot.recall_violation.await_count == 7


@pytest.mark.asyncio
async def test_failed_warning_recall_does_not_advance_grace(bot):
    with closing(automatic.database(bot)) as db, db:
        db.execute("DELETE FROM progressive_warnings")
    bot.recall_violation.return_value = "unknown"
    for n in range(5):
        await progressive.enforce(bot, "5", "2", str(n))
    bot.execute_moderation.assert_not_awaited()
    with closing(automatic.database(bot)) as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM progressive_warnings WHERE status='accepted'"
            ).fetchone()[0]
            == 0
        )


def test_flood_thresholds_dedup_identity_and_freshness(bot):
    from astrbot.builtin_stars.wangshangliao_moderation.flood import FloodWindows

    windows = FloodWindows()

    def observe(mid, envelope):
        evidence = windows.observe(bot.account, "5", mid, envelope, time.time())
        envelope["_ingress_flood"] = {
            **evidence,
            "revision": bot.config.get("_business_revision"),
        }
        return content_rules.flood_category(bot, "5", mid, envelope)

    for n in range(4):
        assert not observe(str(n), payload("重复"))
    trigger = payload("重复")
    assert observe("4", trigger) == "message_flood"
    # A redelivery is not a new burst. Reading the original evidence stays pure.
    assert not observe("4", payload("重复"))
    assert content_rules.flood_category(bot, "5", "4", trigger) == "message_flood"
    assert trigger["_ingress_flood"]["rapid"] == 5
    assert not observe("other", {**payload("重复"), "sender": "3"})
    assert not observe("old", {**payload("重复"), "recall_route": {"time": 0}})
    for n in (5, 6):
        assert observe(str(n), payload(str(n))) == "message_flood"
    assert observe("7", payload("不同")) == "message_flood"


@pytest.mark.asyncio
async def test_logs_keep_recall_and_mute_receipts_separate(bot):
    bot.recall_violation.return_value = "unknown"
    result = await progressive.enforce(bot, "5", "2", "receipt-log")
    assert result["status"] == "accepted"
    logs = [
        call
        for call in bot.diagnostics.emit.call_args_list
        if call.args[0] == "progressive_result"
    ]
    assert [(call.kwargs["action"], call.args[1]) for call in logs] == [
        ("mute", "accepted"),
        ("recall", "unknown"),
    ]
    assert all(call.args[2] == "receipt-log" for call in logs)
    assert logs[0].kwargs["failed"] is False
    assert logs[1].kwargs["failed"] is True


@pytest.mark.asyncio
async def test_slow_recall_never_delays_an_earned_mute(bot):
    entered, release = asyncio.Event(), asyncio.Event()

    async def recall(*args, **kwargs):
        entered.set()
        await release.wait()
        return "accepted"

    bot.recall_violation.side_effect = recall
    work = asyncio.create_task(progressive.enforce(bot, "5", "2", "slow-recall"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        bot.execute_moderation.assert_awaited_once()
        assert bot.execute_moderation.await_args.args[1] == "mute"
        assert not work.done()
    finally:
        release.set()
        result = await asyncio.wait_for(work, 2)
    assert result["status"] == result["recall_status"] == "accepted"


@pytest.mark.asyncio
async def test_mute_first_is_also_used_by_the_content_pipeline(bot):
    calls = Mock()
    calls.attach_mock(bot.execute_moderation, "mute")
    calls.attach_mock(bot.recall_violation, "recall")
    assert await policy.handle(bot, "5", "content-order", payload())
    assert [call[0] for call in calls.mock_calls] == ["mute", "recall"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["badword", "severeword", "加我vx:abcwechat"])
async def test_after_warnings_mutes_and_recalls_cap_without_legacy_kick(bot, text):
    category = content_rules.content_category(payload(text), bot.config["moderation"])
    assert category and category != "consecutive_digits"
    for mid in ("1", "1", "2", "3"):
        assert await policy.handle(bot, "5", mid, payload(text))
    calls = bot.execute_moderation.await_args_list
    assert [c.args[1] for c in calls] == ["mute", "mute", "mute"]
    assert [c.kwargs["minutes"] for c in calls[:3]] == [1, 3, 10]
    assert bot.recall_violation.await_count == 3
    assert await policy.handle(bot, "5", "3", payload(text))
    assert bot.execute_moderation.await_count == 3
    assert await policy.handle(bot, "5", "4", payload(text))
    assert [c.args[1] for c in bot.execute_moderation.await_args_list] == [
        "mute",
        "mute",
        "mute",
    ]
    assert [c.kwargs["minutes"] for c in bot.execute_moderation.await_args_list] == [
        1,
        3,
        10,
    ]
    assert bot.recall_violation.await_count == 4
    bot.send_text.assert_not_awaited()
    with closing(automatic.database(bot)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM progressive_actions WHERE recall_status='accepted'"
            ).fetchone()[0]
            == 4
        )


def test_numeric_contact_takes_priority_over_ordinary_ad_progression(bot):
    text = "加我vx:abc123456"
    assert content_rules.classify(text)
    assert (
        content_rules.content_category(payload(text), bot.config["moderation"])
        == "consecutive_digits"
    )


@pytest.mark.asyncio
async def test_semantic_violation_without_keyword_uses_same_progression(bot):
    for mid in ("1", "2"):
        assert await policy.handle(
            bot,
            "5",
            mid,
            payload("当前消息的语境证据"),
            assessment={
                "decision": "violation",
                "category": "external_promotion",
                "message_id": mid,
            },
        )
    assert [c.kwargs["minutes"] for c in bot.execute_moderation.await_args_list] == [
        1,
        3,
    ]
    assert bot.recall_violation.await_count == 2


@pytest.mark.asyncio
async def test_no_kick_opt_in_caps_at_ten_minutes_and_restart_preserves_count(bot):
    bot.config["moderation"]["auto_kick"] = {}
    for mid in ("1", "2", "3", "4"):
        await progressive.enforce(bot, "5", "2", mid)
        bot = SimpleNamespace(**vars(bot))
    assert [c.kwargs["minutes"] for c in bot.execute_moderation.await_args_list] == [
        1,
        3,
        10,
    ]
    assert all(c.args[1] == "mute" for c in bot.execute_moderation.await_args_list)


@pytest.mark.asyncio
async def test_manual_only_caps_mutes_even_with_stale_auto_kick_enabled(bot):
    bot.config["moderation"]["manual_kick_only"] = True
    for mid in ("1", "2", "3", "4", "5"):
        await progressive.enforce(bot, "5", "2", mid)
    calls = bot.execute_moderation.await_args_list
    assert [c.args[1] for c in calls] == ["mute"] * 3
    assert [c.kwargs["minutes"] for c in calls] == [1, 3, 10]
    assert bot.recall_violation.await_count == 5
    with pytest.raises(ProtocolError, match="automatic_kick_not_authorized"):
        automatic.authorize_kick(bot, "automatic-kick/old", "5", "2")


@pytest.mark.asyncio
async def test_duplicate_parallel_submissions_are_once_only(bot):
    results = await asyncio.gather(
        *[progressive.enforce(bot, "5", "2", "1") for _ in range(8)]
    )
    assert all(r["status"] == "accepted" for r in results)
    assert bot.recall_violation.await_count == bot.execute_moderation.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recall", ["rejected", "unknown", "exception"])
async def test_recall_failure_does_not_skip_mute_or_claim_full_success(bot, recall):
    if recall == "exception":
        bot.recall_violation.side_effect = TimeoutError
    else:
        bot.recall_violation.return_value = recall
    result = await progressive.enforce(bot, "5", "2", "1")
    assert result["status"] == "accepted"
    assert result["recall_status"] == ("unknown" if recall == "exception" else recall)
    assert bot.execute_moderation.await_args.kwargs["minutes"] == 1
    with closing(automatic.database(bot)) as db:
        row = db.execute(
            "SELECT recall_status,result FROM progressive_actions"
        ).fetchone()
    assert row[0] == result["recall_status"]
    assert json.loads(row[1])["recall_status"] == row[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejected", "unknown", "exception"])
async def test_failed_mutes_never_increment_or_skip_recall(bot, failure):
    original = bot.execute_moderation.side_effect

    async def submitted_timeout(operation, action, group, member, *args, **kwargs):
        # Native mutation transport always reserves evidence before submission.
        with closing(automatic.database(bot)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,digest TEXT,result TEXT)"
            )
            db.execute(
                "INSERT INTO operations VALUES(?,'fixture',?)",
                (
                    operation,
                    json.dumps(
                        {
                            "action": action,
                            "group": group,
                            "member": member,
                            "status": "unknown",
                        }
                    ),
                ),
            )
        raise TimeoutError

    bot.execute_moderation.side_effect = (
        submitted_timeout if failure == "exception" else None
    )
    bot.execute_moderation.return_value = {"status": failure}
    result = await progressive.enforce(bot, "5", "2", "1")
    assert result["recall_status"] == "accepted"
    bot.execute_moderation.side_effect = original
    result = await progressive.enforce(bot, "5", "2", "2")
    assert bot.recall_violation.await_count == 2
    if failure == "rejected":
        assert result["mute_count"] == 1
        assert bot.execute_moderation.await_args.kwargs["minutes"] == 1
    else:
        assert result["status"] == "unknown"
        assert bot.execute_moderation.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["automation", "recall", "grants", "peer", "account"]
)
async def test_revoke_during_mute_stops_later_recalls(bot, change):
    original = bot.execute_moderation.side_effect

    async def mute(*args, **kwargs):
        receipt = await original(*args, **kwargs)
        if change == "automation":
            bot.config["moderation"]["automation_enabled"] = False
        elif change == "recall":
            bot.config["moderation"]["recall_enabled"] = False
        elif change == "grants":
            bot.config["moderation"]["permissions"] = {}
        elif change == "peer":
            bot.members["5"]["2"] = "other"
        else:
            bot.account = "another"
        return receipt

    bot.execute_moderation.side_effect = mute
    with pytest.raises(ProtocolError):
        await progressive.enforce(bot, "5", "2", "1")
    bot.execute_moderation.assert_awaited_once()
    bot.recall_violation.assert_not_awaited()
    with closing(automatic.database(bot)) as db:
        row = db.execute("SELECT result FROM progressive_actions").fetchone()
    assert json.loads(row[0])["status"] == "accepted"


@pytest.mark.asyncio
async def test_revocation_before_submission_stops_mute_and_recall(bot):
    def revoke():
        bot.config["moderation"]["permissions"] = {}

    with pytest.raises(ProtocolError):
        await progressive.enforce(bot, "5", "2", "1", execution_check=revoke)
    bot.execute_moderation.assert_not_awaited()
    bot.recall_violation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["admin", "incomplete", "stale", "unknown"])
async def test_protected_or_unverified_message_never_sanctioned(bot, case):
    data = payload()
    if case == "admin":
        bot.get_moderation_members.return_value["groupMemberInfo"][0]["groupRole"] = (
            "GROUP_ROLE_ADMIN"
        )
    elif case == "incomplete":
        bot.get_moderation_members.return_value["complete"] = False
    elif case == "stale":
        data["recall_route"]["time"] = str(int((time.time() - 600) * 1000))
    else:
        data["recall_route"]["time"] = "0"
    await policy.handle(bot, "5", "1", data)
    bot.execute_moderation.assert_not_awaited()
    bot.recall_violation.assert_not_awaited()


@pytest.mark.parametrize(
    "text,category",
    [
        ("BADWORD", "mute_keyword"),
        ("ｂａｄｗｏｒｄ", "mute_keyword"),
        ("severeword", "kick_keyword"),
        ("badword severeword", "mute_keyword"),
        ("举报 badword", ""),
        ("引用 severeword", ""),
        ("“badword”", ""),
        ("你好", ""),
    ],
)
def test_keyword_literal_normalization_and_reporting_exemptions(bot, text, category):
    assert content_rules.keyword_category(text, bot.config["moderation"]) == category


def test_progressive_mode_requires_recall_and_preserves_separate_kick_grant():
    validate_policy({"progressive_mute": True, "recall_enabled": True})
    for config in [
        {"progressive_mute": True},
        {"progressive_mute": "yes", "recall_enabled": True},
    ]:
        with pytest.raises(ValueError):
            validate_policy(config)
