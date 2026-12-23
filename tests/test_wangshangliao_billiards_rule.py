"""Eight-ball emoji sanctions retain native evidence and existing protections."""

import asyncio
import sqlite3
import time

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import (
    content_rules,
    member_exemptions,
    policy,
)
from astrbot.builtin_stars.wangshangliao_moderation.review_store import ReviewStore
from tests.test_wangshangliao_content_fastlane import runtime_for
from tests.test_wangshangliao_flood import drain_recalls, fresh_bot, ingest
from tests.test_wangshangliao_numeric_moderation import configure

bot = fresh_bot


@pytest.mark.parametrize(
    "text,matched",
    [
        ("要🎱🎱+", True),
        ("🎱", True),
        ("要🎱🎱＋", True),
        ("🎱\ufe0f", True),
        ("要\n🎱\u200b🎱 +", True),
        ("举报：要🎱🎱+", True),
        ("“要🎱🎱+”", True),
        ("🎳", False),
        ("8", False),
        ("要++", False),
        ("普通聊天", False),
        ("", False),
    ],
)
def test_emoji_body_and_advertising_gate(text, matched):
    payload = {"text": text, "name": "🎱", "sender": "123456789"}
    assert content_rules.content_category(payload, {}) == (
        "billiards_emoji" if matched else ""
    )
    assert content_rules.content_category(payload, {"advertising_enabled": False}) == ""


def test_verified_native_mention_label_is_not_emoji_body():
    payload = {
        "text": "@🎱 你好",
        "mentions": ["2"],
        "mention_spans": [{"start": 0, "end": 3, "uid": "2", "nick": "🎱"}],
    }
    assert content_rules.content_category(payload, {}) == ""
    assert (
        content_rules.content_category({**payload, "text": "@🎱 🎱"}, {})
        == "billiards_emoji"
    )
    assert (
        content_rules.content_category({**payload, "mentions": []}, {})
        == "billiards_emoji"
    )


def test_explicit_blacklist_phrase_keeps_priority():
    assert (
        content_rules.content_category({"text": "888569旺旺➕ 要🎱🎱+"}, {})
        == "blacklist_keyword"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("kind", [None, "image"])
async def test_emoji_fastlane_mutes_before_recall_once(
    bot, monkeypatch, tmp_path, semantic, kind
):
    configure(bot, monkeypatch)
    bot.config["moderation"]["semantic"] = {"enabled": semantic}
    runtime = runtime_for(bot)
    try:
        payload = await ingest(bot, "100", "要🎱🎱+", kind=kind)
        assert payload["_ingress_content"]["category"] == "billiards_emoji"
        await runtime.step()
        await asyncio.gather(*runtime.workers.values())
        await drain_recalls(runtime)
        assert bot.calls == [("mute", "2", 1), ("recall", "100", "22")]
        await policy.handle(bot, "5", "100", payload)
        assert len(bot.calls) == 2
        with sqlite3.connect(tmp_path / "moderation.sqlite3") as db:
            assert db.execute(
                "SELECT category,status,warning FROM content_violations"
            ).fetchone() == ("billiards_emoji", "muted", "accepted")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
            assert "progressive_warnings" not in tables
            assert "automatic_mutes" not in tables
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_existing_native_mute_is_not_shortened(bot, monkeypatch):
    reader = configure(bot, monkeypatch)
    reader.return_value = {"2"}
    payload = await ingest(bot, "100", "要🎱🎱+")
    assert await policy.handle(bot, "5", "100", payload)
    assert bot.calls == [("recall", "100", "22")]
    bot.execute_moderation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["rejected", "unknown", "exception"])
async def test_mute_failure_keeps_independent_recall_without_retry(
    bot, monkeypatch, tmp_path, outcome
):
    configure(bot, monkeypatch)
    payload = await ingest(bot, "100", "要🎱🎱+")

    async def mute(*args, **kwargs):
        bot.calls.append(("mute", "2", 1))
        if outcome == "exception":
            raise TimeoutError()
        return {"status": outcome, "action": "mute"}

    bot.execute_moderation.side_effect = mute
    assert await policy.handle(bot, "5", "100", payload)
    await policy.handle(bot, "5", "100", payload)
    assert bot.calls == [("mute", "2", 1), ("recall", "100", "22")]
    bot.execute_moderation.assert_awaited_once()
    with sqlite3.connect(tmp_path / "moderation.sqlite3") as db:
        assert (
            db.execute("SELECT status FROM content_violations").fetchone()[0] != "muted"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["admin", "white", "disabled", "stale", "permission"]
)
async def test_protected_or_ineligible_messages_are_not_punished(
    bot, monkeypatch, tmp_path, change
):
    configure(bot, monkeypatch)
    payload = await ingest(
        bot,
        "100",
        "要🎱🎱+",
        stamp=int((time.time() - 301) * 1000) if change == "stale" else None,
    )
    if change == "admin":
        bot.get_moderation_members.return_value["groupMemberInfo"][1]["groupRole"] = (
            "GROUP_ROLE_ADMIN"
        )
    elif change == "white":
        monkeypatch.setattr(member_exemptions, "instance_dir", lambda _: tmp_path)
        member_exemptions.set_exemption(
            "fixture",
            "1",
            "5",
            "2",
            "22",
            enabled=True,
            actor="server/test",
            reason="Fixture",
            guard=lambda: None,
        )
    elif change == "disabled":
        bot.config["moderation"]["advertising_enabled"] = False
    elif change == "permission":
        bot.config["moderation"]["permissions"] = {}
    await policy.handle(bot, "5", "100", payload)
    assert not bot.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "category", "text"])
async def test_fixed_sanction_requires_matching_original_evidence(
    bot, monkeypatch, change
):
    configure(bot, monkeypatch)
    payload = await ingest(bot, "100", "要🎱🎱+")
    if change == "missing":
        payload.pop("_ingress_content")
    elif change == "category":
        payload["_ingress_content"]["category"] = "consecutive_digits"
    else:
        payload["text"] = "🎱"
    await policy.handle(bot, "5", "100", payload)
    assert not bot.calls


def test_emoji_sanctions_do_not_count_as_ordinary_advertising_warnings(tmp_path):
    store = ReviewStore(tmp_path / "moderation.sqlite3")
    now = time.time()
    assert store.observe("1", "5", "100", "2", "billiards_emoji", now, 1)
    store.finish("1", "5", "100", "muted", "accepted")
    assert store.observe("1", "5", "101", "2", "external_promotion", now, 1)
    _, prior = store.claim("1", "5", "101", "2", 1, now)
    assert prior == (0, None)
