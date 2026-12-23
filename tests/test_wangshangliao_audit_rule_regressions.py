"""Bounded regressions for observation routing and authenticated mention text."""

import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import content_rules
from astrbot.builtin_stars.wangshangliao_moderation.raid_defense import RaidDefense
from astrbot.core.platform.sources.wangshangliao.runtime_policy import runtime
from tests.test_wangshangliao_content_fastlane import runtime_for
from tests.test_wangshangliao_flood import (
    bot as bot,
)
from tests.test_wangshangliao_flood import (
    drain_recalls,
    ingest,
)
from tests.test_wangshangliao_flood import (
    fresh_bot as fresh_bot,
)
from tests.test_wangshangliao_rule_handoff import bind_roster


def mention_payload(*, prefix="", nick="Member123456", body="hello"):
    """Build native UTF-16 mention evidence for a detached rule test.

    Args:
        prefix: Ordinary text before the structured mention.
        nick: Native display nickname.
        body: Ordinary text after the structured mention.

    Returns:
        Authenticated-envelope-shaped mention fields.
    """
    label = "@" + nick + " "
    return {
        "text": prefix + label + body,
        "mentions": ["22"],
        "mention_spans": [
            {
                "uid": "22",
                "nick": nick,
                "start": len(prefix.encode("utf-16-le")) // 2,
                "end": len((prefix + label).encode("utf-16-le")) // 2,
            }
        ],
    }


@pytest.mark.parametrize("prefix", ["", "\U0001f642 ", "before \U0001f642 "])
@pytest.mark.parametrize("nick", ["Member123456", "\U0001f600123456"])
def test_native_mention_digits_are_not_sender_body_digits(prefix, nick):
    payload = mention_payload(prefix=prefix, nick=nick)
    assert content_rules.content_category(payload, {}) == ""
    assert payload["text"] == prefix + "@" + nick + " hello"


@pytest.mark.parametrize(
    "body", ["123456", "abc123456def", "\uff11\uff12\uff13\uff14\uff15\uff16"]
)
def test_native_mention_does_not_hide_body_digits(body):
    payload = mention_payload(prefix="\U0001f642 ", body=body)
    assert content_rules.content_category(payload, {}) == "consecutive_digits"


@pytest.mark.parametrize("prefix", ["123456 ", "\uff11\uff12\uff13\uff14\uff15\uff16 "])
def test_native_mention_does_not_hide_preceding_body_digits(prefix):
    assert (
        content_rules.content_category(mention_payload(prefix=prefix), {})
        == "consecutive_digits"
    )


def test_removing_mentions_does_not_join_separate_body_digit_runs():
    payload = mention_payload(prefix="123", nick="Member", body="456")
    assert content_rules.content_category(payload, {}) == ""


@pytest.mark.parametrize(
    "change",
    [
        "no_mentions",
        "no_spans",
        "wrong_peer",
        "empty_peer",
        "wrong_nick",
        "missing_nick",
        "start_inside_label",
        "end_inside_label",
        "negative_start",
        "end_past_text",
        "boolean_start",
        "string_end",
        "non_dict_span",
        "non_list_spans",
        "non_list_mentions",
        "overlapping_spans",
        "reversed_spans",
        "body_inside_span",
        "split_surrogate",
    ],
)
def test_invalid_or_spoofed_mentions_do_not_exempt_numeric_text(change):
    payload = mention_payload(prefix="\U0001f642 ")
    span = payload["mention_spans"][0]
    if change == "no_mentions":
        payload["mentions"] = []
    elif change == "no_spans":
        payload["mention_spans"] = []
    elif change == "wrong_peer":
        span["uid"] = "33"
    elif change == "empty_peer":
        payload["mentions"] = [""]
        span["uid"] = ""
    elif change == "wrong_nick":
        span["nick"] = "Other123456"
    elif change == "missing_nick":
        span.pop("nick")
    elif change == "start_inside_label":
        span["start"] += 1
    elif change == "end_inside_label":
        span["end"] -= 2
    elif change == "negative_start":
        span["start"] = -1
    elif change == "end_past_text":
        span["end"] = 1000
    elif change == "boolean_start":
        span["start"] = True
    elif change == "string_end":
        span["end"] = str(span["end"])
    elif change == "non_dict_span":
        payload["mention_spans"] = ["not-a-span"]
    elif change == "non_list_spans":
        payload["mention_spans"] = span
    elif change == "non_list_mentions":
        payload["mentions"] = "22"
    elif change == "overlapping_spans":
        payload["mention_spans"].append(copy.deepcopy(span))
    elif change == "reversed_spans":
        extra = mention_payload(prefix=payload["text"] + " ", nick="Other654321")
        payload["text"] = extra["text"]
        payload["mention_spans"] = extra["mention_spans"] + [span]
    elif change == "body_inside_span":
        span["end"] = len(payload["text"].encode("utf-16-le")) // 2
    else:
        span["start"] = 1
    assert content_rules.content_category(payload, {}) == "consecutive_digits"


def test_multiple_native_mentions_exempt_only_their_display_labels():
    payload = mention_payload(prefix="\U0001f642 ", body="")
    second = mention_payload(prefix=payload["text"], nick="Other654321")
    payload["text"] = second["text"]
    payload["mention_spans"].extend(second["mention_spans"])
    assert content_rules.content_category(payload, {}) == ""
    payload["text"] += " 987654"
    assert content_rules.content_category(payload, {}) == "consecutive_digits"


def test_native_mentions_keep_other_rule_gates_and_priority():
    payload = mention_payload(body="888569\u65fa\u65fa\u2795")
    assert content_rules.content_category(payload, {}) == "blacklist_keyword"
    payload["kind"] = "video"
    assert (
        content_rules.content_category(payload, {"video_whitelist_only": True})
        == "restricted_video"
    )
    assert content_rules.content_category(payload, {"advertising_enabled": False}) == ""
    payload = mention_payload(body="blocked-phrase")
    assert (
        content_rules.content_category(payload, {"mute_keywords": ["blocked-phrase"]})
        == "mute_keyword"
    )


@pytest.fixture
def newcomer(bot, monkeypatch):
    """Bind a verified observation round to the real ingress observer.

    Args:
        bot: Isolated native bot with three prior warnings.
        monkeypatch: Reversible runtime and clock replacements.

    Returns:
        Mutable receive clock and raid worker.
    """
    clock = {"now": time.time()}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    bot.config["moderation"]["raid_defense_enabled"] = True
    service = SimpleNamespace(
        active=True,
        settings={"paused": False},
        capacity_paused=False,
        suspended_groups=set(),
        membership_receiving={},
        reconciling_groups={},
        tenants={
            ("1", "5"): {
                "active": True,
                "present": True,
                "native_role": "GROUP_ROLE_ADMIN",
                "rules": {"raid_defense_enabled": True},
            }
        },
        adapters=lambda: [bot],
    )
    raid = RaidDefense(service)
    raid.states[("1", "5")] = {
        "enabled": True,
        "generation": "fixture-generation",
        "enabled_at": clock["now"] - 120,
    }
    raid.members[("1", "5")] = {
        "2": {
            "peer": "22",
            "join_id": "fixture-join",
            "joined_at": clock["now"] - 60,
            "observed_until": clock["now"] + 600,
        }
    }
    service.raid_defense = raid
    monkeypatch.setattr(runtime, "open_service", service)
    return clock, raid


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True])
async def test_observing_newcomer_repeated_text_uses_normal_flood_lane(
    bot, newcomer, handoff
):
    clock, _raid = newcomer
    worker = runtime_for(bot)
    bind_roster(bot)
    try:
        for index in range(5):
            if index:
                clock["now"] += 4
            mid = str(100 + index)
            payload = await ingest(bot, mid, "same ordinary text")
            assert payload["_ingress_raid"]["observing"] is True
            assert payload["_ingress_raid"]["category"] == ""
        assert payload["_ingress_flood"]["rapid"] == 1
        assert payload["_ingress_flood"]["count"] == 3
        assert payload["_ingress_flood"]["repeated"] == 5
        assert content_rules.flood_category(bot, "5", mid, payload) == "message_flood"
        assert worker.owns(bot, "5", mid, payload)
        if handoff:
            assert await worker.handoff(bot, "5", mid, payload)
        await worker.step()
        await asyncio.gather(*worker.workers.values())
        await drain_recalls(worker)
        assert bot.calls[0] == ("mute", "2", 1)
        assert {call[1] for call in bot.calls if call[0] == "recall"} == {
            str(100 + index) for index in range(5)
        }
        bot.execute_moderation.assert_awaited_once()
        await worker.step()
        await asyncio.gather(*worker.workers.values())
        bot.execute_moderation.assert_awaited_once()
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_actual_raid_flood_keeps_priority_over_normal_flood(bot, newcomer):
    clock, raid = newcomer
    worker = runtime_for(bot)
    raid.enforce = AsyncMock(return_value=True)
    try:
        for index in range(5):
            mid = str(100 + index)
            payload = await ingest(bot, mid, "same ordinary text")
        assert payload["_ingress_raid"]["category"] == "raid_flood"
        assert payload["_ingress_flood"]["category"] == "message_flood"
        assert content_rules.flood_category(bot, "5", mid, payload) == ""
        assert worker.owns(bot, "5", mid, payload)
        await worker.execute(("fixture", "1", "5", "2"), bot, mid, payload, None)
        raid.enforce.assert_awaited_once_with(
            bot, "5", mid, payload, recall_queue=worker
        )
        assert not bot.calls
    finally:
        await worker.close()
