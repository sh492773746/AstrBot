"""Deterministic moderation stays independent of chat throttles and reloads."""

import asyncio
import copy
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import content_rules, policy
from astrbot.builtin_stars.wangshangliao_moderation.flood import FloodRuntime
from astrbot.core.pipeline.rate_limit_check.stage import RateLimitStage
from tests.test_wangshangliao_flood import drain_recalls, fresh_bot, ingest

bot = fresh_bot


def runtime_for(bot, **kwargs):
    """Build an isolated worker with the production per-session admin lookup.

    Args:
        bot: Temporary native adapter with real inbox and action ledgers.
        **kwargs: Bounded worker settings.

    Returns:
        The plugin's native rule worker.
    """
    return FloodRuntime(
        SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[bot]),
            get_config=lambda _: {"admins_id": []},
        ),
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "processing", "processed"])
async def test_keyword_review_is_independent_of_chat_rate_limit(bot, state):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot)
    limiter = RateLimitStage()
    limiter.rate_limit_count = 1
    limiter.rate_limit_time = timedelta(seconds=60)
    limiter.rl_strategy = "stall"
    limiter.event_timestamps["fixture-session"].append(datetime.now())
    waiting = asyncio.create_task(
        limiter.process(SimpleNamespace(unified_msg_origin="fixture-session"))
    )
    try:
        await asyncio.sleep(0)
        assert not waiting.done()
        payload = await ingest(bot, "100", "fixture-ad")
        assert "_ingress_flood" not in payload
        assert payload["_ingress_content"]["category"] == "mute_keyword"
        await bot.ledger.mark("1", "5", "100", state)
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert not waiting.done()
        assert bot.calls == [("recall", "100", "22")]
        await policy.handle(bot, "5", "100", payload)
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.calls == [("recall", "100", "22")]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [None, "image", "video", "forward"])
@pytest.mark.parametrize(
    "text",
    [
        "加我vx:abc123456",
        "☜☜☜几十款 祝㊗️兄弟们一路长洪",
        "拿扶＋22406063",
        "五四三三三每天不定时爆料网红视频",
        "first\nsecond\nthird\nfourth\nfifth\nsixth\nseventh\neighth",
        "进来观看每人送18🧧",
        "三个8，569大海团队正在开会 进来看的送18🧧",
    ],
)
async def test_high_confidence_ads_use_the_fastlane_without_custom_keywords(
    bot, kind, text
):
    text = text.replace("abc123456", "abc12345").replace("22406063", "22406")
    bot.config["moderation"]["flood_enabled"] = False
    runtime = runtime_for(bot)
    try:
        payload = await ingest(bot, "100", text, kind=kind)
        assert payload["_ingress_content"]["category"] == "external_promotion"
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.calls == [("recall", "100", "22")]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_group_combinations_keep_all_terms_and_group_isolation(bot):
    rule = {"name": "fixture", "terms": ["fixture-a", "fixture-b"], "enabled": True}
    bot.config.update(
        _open_groups={
            "5": {
                "advertising": True,
                "flood": False,
                "keywords": [],
                "custom_rules": [rule],
            },
            "6": {"advertising": True, "flood": False, "keywords": []},
        },
        _open_native_roles={"5": "GROUP_ROLE_ADMIN", "6": "GROUP_ROLE_ADMIN"},
        _open_revisions={"5": "group-5", "6": "group-6"},
    )
    runtime = runtime_for(bot)
    bot.config["enabled_groups"].append("6")
    try:
        partial = await ingest(bot, "100", "fixture-a")
        other = await ingest(bot, "101", "fixture-a fixture-b", group="6")
        match = await ingest(bot, "102", "fixture-a fixture-b")
        assert "_ingress_content" not in partial
        assert "_ingress_content" not in other
        assert match["_ingress_content"]["category"] == "external_promotion"
        # The synthetic native port has no text transport for public warnings.
        from unittest.mock import AsyncMock

        bot.send_reply_text = AsyncMock(return_value={"status": "accepted"})
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert [call for call in bot.calls if call[0] == "recall"] == [
            ("recall", "102", "22")
        ]
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "revision",
        "epoch",
        "account",
        "permission",
        "advertising_off",
        "native_admin",
        "managed",
        "stopped",
        "closed",
        "forged_group",
        "forged_category",
        "stale",
    ],
)
@pytest.mark.parametrize(
    "text",
    ["fixture-ad", "first\nsecond\nthird\nfourth\nfifth\nsixth\nseventh\neighth"],
)
async def test_fastlane_never_weakens_sanction_authorization(
    bot, monkeypatch, change, text
):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot)
    payload = await ingest(bot, "100", text)
    if change == "revision":
        bot.config["_business_revision"] = "new"
    elif change == "epoch":
        bot.config["_business_epoch"] = 2
    elif change == "account":
        bot.account = "9"
    elif change == "permission":
        bot.config["moderation"]["permissions"] = {}
    elif change == "advertising_off":
        bot.config["moderation"]["advertising_enabled"] = False
    elif change == "native_admin":
        bot.get_moderation_members.return_value["groupMemberInfo"][1]["groupRole"] = (
            "GROUP_ROLE_ADMIN"
        )
    elif change == "managed":
        from astrbot.core.platform.sources.wangshangliao import event

        monkeypatch.setattr(event, "is_managed_account", lambda _: True)
    elif change == "stopped":
        bot.stopping.set()
    elif change == "closed":
        runtime.active = False
    elif change == "forged_group":
        payload["_ingress_content"]["group"] = "6"
    elif change == "forged_category":
        payload["_ingress_content"]["category"] = (
            "mute_keyword" if "\n" in text else "external_promotion"
        )
    else:
        payload["recall_route"]["time"] = str(int((time.time() - 301) * 1000))
    try:
        await runtime.execute(("fixture", "1", "5", "2"), bot, "100", payload, None)
        assert not bot.calls
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("advertising", [False, True])
@pytest.mark.parametrize("lines", [4, 5, 7, 8])
async def test_multiline_ingress_respects_advertising_gate(bot, advertising, lines):
    bot.config["moderation"].update(
        advertising_enabled=advertising, flood_enabled=False, mute_keywords=[]
    )
    runtime = runtime_for(bot)
    try:
        payload = await ingest(bot, "100", "\n".join(["ordinary text"] * lines))
        assert ("_ingress_content" in payload) is (advertising and lines > 7)
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.calls == (
            [("recall", "100", "22")] if advertising and lines > 7 else []
        )
        bot.execute_moderation.assert_not_awaited()
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_reload_does_not_replay_pre_activation_ads(bot):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    await ingest(bot, "100", "fixture-ad")
    runtime = runtime_for(bot)
    try:
        await ingest(bot, "101", "fixture-ad")
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.calls == [("recall", "101", "22")]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_unknown_recall_is_not_retried_by_pipeline_or_replacement_worker(bot):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot)
    bot.nim.request.side_effect = TimeoutError()
    try:
        payload = await ingest(bot, "100", "fixture-ad")
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.nim.request.await_count == 1
        await policy.handle(bot, "5", "100", payload)
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.nim.request.await_count == 1
    finally:
        await runtime.close()
    replacement = runtime_for(bot)
    try:
        await replacement.step()
        await asyncio.gather(*replacement.workers.values())
        assert bot.nim.request.await_count == 1
    finally:
        await replacement.close()


@pytest.mark.asyncio
async def test_fastlane_backlog_is_bounded_and_scans_past_benign_messages(bot):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot, slots=1, backlog=2)
    bot.diagnostics.gauges = {}
    try:
        for n in range(12):
            await ingest(bot, str(100 + n), "fixture-ad" if n % 2 else "hello")
        for _ in range(32):
            await runtime.step()
            assert sum(len(lane) for lane in runtime.pending.values()) <= 2
            assert len(runtime.workers) <= 1
            await asyncio.gather(*runtime.workers.values())
            if len([call for call in bot.calls if call[0] == "recall"]) == 6:
                break
        await drain_recalls(runtime)
        assert sorted(call for call in bot.calls if call[0] == "recall") == [
            ("recall", str(mid), "22") for mid in (101, 103, 105, 107, 109, 111)
        ]
        assert [call for call in bot.calls if call[0] == "mute"] == [
            ("mute", "2", minutes) for minutes in (1, 3, 10)
        ]
        assert bot.diagnostics.gauges["rule_queue_full"] > 0
        assert bot.diagnostics.gauges["rule_pending"] == 0
        assert not runtime.recalls
        assert not any(runtime.recall_counts.values())
        with bot._review_store.connect() as db:
            assert db.execute(
                "SELECT message,status,warning FROM content_violations ORDER BY message"
            ).fetchall() == [
                (str(mid), "recalled" if mid < 107 else "muted", "accepted")
                for mid in (101, 103, 105, 107, 109, 111)
            ]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_fastlane_drain_waits_for_independent_recall_receipt(bot):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot, slots=1, backlog=2)
    entered, release = asyncio.Event(), asyncio.Event()
    draining = None
    try:
        for mid in (101, 103, 105):
            await ingest(bot, str(mid), "fixture-ad")
            await runtime.step()
            await asyncio.gather(*runtime.workers.values())
        original = bot.nim.request.side_effect

        async def delayed_recall(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        bot.nim.request.side_effect = delayed_recall
        await ingest(bot, "107", "fixture-ad")
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        assert bot.calls[-1] == ("mute", "2", 1)
        draining = asyncio.create_task(drain_recalls(runtime))
        await asyncio.wait_for(entered.wait(), 5)
        assert all(task.done() for task in runtime.workers.values())
        assert len(runtime.recall_workers) == 1
        assert not next(iter(runtime.recall_workers.values())).done()
        assert not draining.done()
        assert sum(runtime.recall_counts.values()) == 1
        with bot._review_store.connect() as db:
            assert db.execute(
                "SELECT status,warning FROM content_violations WHERE message='107'"
            ).fetchone() == ("muted", "pending")
        release.set()
        await asyncio.wait_for(draining, 5)
        assert [call for call in bot.calls if call[0] == "recall"] == [
            ("recall", str(mid), "22") for mid in (101, 103, 105, 107)
        ]
        assert not runtime.recalls
        assert not any(runtime.recall_counts.values())
        with bot._review_store.connect() as db:
            assert db.execute(
                "SELECT status,warning FROM content_violations WHERE message='107'"
            ).fetchone() == ("muted", "accepted")
    finally:
        release.set()
        if draining is not None:
            if not draining.done():
                draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during_directory"])
@pytest.mark.parametrize("text", ["fixture-ad", "first\nsecond\nthird\nfourth\nfifth"])
async def test_new_fastlane_retains_exact_speech_exemption_checks(
    bot, tmp_path, monkeypatch, when, text
):
    from astrbot.builtin_stars.wangshangliao_moderation import member_exemptions

    monkeypatch.setattr(member_exemptions, "instance_dir", lambda _: tmp_path)
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot)
    payload = await ingest(bot, "100", text)

    def grant():
        member_exemptions.set_exemption(
            "fixture",
            "1",
            "5",
            "2",
            "22",
            enabled=True,
            actor="server/test",
            reason="Isolated fastlane regression",
            guard=lambda: None,
        )

    if when == "before":
        grant()
    else:
        roster = bot.get_moderation_members.return_value

        async def grant_during_directory(_):
            grant()
            return roster

        bot.get_moderation_members.side_effect = grant_during_directory
    try:
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        await policy.handle(bot, "5", "100", payload)
        assert not bot.calls
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_busy_benign_traffic_does_not_hide_a_later_ad(bot):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    runtime = runtime_for(bot)
    try:
        for n in range(300):
            await ingest(bot, str(1000 + n), "hello")
        await ingest(bot, "2000", "fixture-ad")
        for _ in range(2):
            await runtime.step()
            await asyncio.gather(*runtime.workers.values())
        assert bot.calls == [("recall", "2000", "22")]
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["advertising", "semantic", "command", "history"])
async def test_ingress_ignores_retired_ai_flags_but_respects_rule_boundaries(bot, switch):
    bot.config["moderation"].update(mute_keywords=["fixture-ad"], flood_enabled=False)
    if switch == "advertising":
        bot.config["moderation"]["advertising_enabled"] = False
    elif switch == "semantic":
        bot.config["moderation"]["semantic"] = {"enabled": True}
    payload = await ingest(
        bot,
        "100",
        "添加关键词 fixture-ad" if switch == "command" else "fixture-ad",
        stamp=int((time.time() - 301) * 1000) if switch == "history" else None,
    )
    assert ("_ingress_content" in payload) is (switch == "semantic")


@pytest.mark.parametrize(
    "text,name,expected",
    [
        ("名字就是导航", "fixture-example.top", "external_promotion"),
        ("名紫就是导航", "Example.CC", "external_promotion"),
        ("看名字里的导航", "站点example.top", "external_promotion"),
        ("名字就是导航", "普通成员", ""),
        ("看看我的名字", "example.top", ""),
        ("我的名字就是导航吗？", "example.top", ""),
        ("举报：名字就是导航", "example.top", ""),
        ("不要点名字里的导航", "example.top", ""),
        ("名字就是导航", "", ""),
    ],
)
def test_name_navigation_requires_explicit_solicitation_and_real_domain(
    text, name, expected
):
    assert content_rules.classify(text, name=name) == expected


def test_combination_names_are_labels_not_implicit_or_keywords():
    rule = {"name": "名字就是", "terms": ["名紫", "看名字"], "enabled": True}
    assert not content_rules.keyword_category(
        "名字就是导航", {"custom_rules": [copy.deepcopy(rule)]}
    )
