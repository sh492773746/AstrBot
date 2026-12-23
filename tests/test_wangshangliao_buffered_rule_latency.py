"""Buffered numeric offences and recall-only media must not delay new sanctions."""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import (
    numeric_moderation,
    policy,
)
from tests import test_wangshangliao_flood as fixtures
from tests.test_wangshangliao_content_fastlane import runtime_for
from tests.test_wangshangliao_flood import drain_recalls, ingest
from tests.test_wangshangliao_numeric_moderation import configure

bot = fixtures.bot
fresh_bot = fixtures.fresh_bot


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["accepted", "rejected", "unknown", "promoted"])
async def test_mixed_burst_reuses_only_submitted_progressive_mute(
    bot, monkeypatch, status
):
    configure(bot, monkeypatch)
    bot.config["moderation"]["mute_keywords"] = ["example"]
    bot.business = numeric_moderation.BusinessClient.__new__(
        numeric_moderation.BusinessClient
    )
    bot.business._authorization_task = None
    bot.execute_moderation.side_effect = None
    bot.execute_moderation.return_value = {
        "status": "accepted" if status == "promoted" else status,
        "action": "mute",
        "submitted": True,
    }
    runtime = runtime_for(bot)
    messages = [
        (str(mid), await ingest(bot, str(mid), "example" if mid == 100 else "123456"))
        for mid in range(100, 132)
    ]
    try:
        for mid, payload in messages:
            assert await policy.handle(bot, "5", mid, payload, recall_queue=runtime)
        expected = 1 if status in {"accepted", "promoted"} else 32
        assert bot.execute_moderation.await_count == expected
        assert bot.get_moderation_members.await_count == expected
        if status == "promoted":
            bot.get_moderation_members.return_value["groupMemberInfo"][1][
                "groupRole"
            ] = "GROUP_ROLE_ADMIN"
        await drain_recalls(runtime)
        assert bot.get_moderation_members.await_count == expected + 32
        if status == "promoted":
            bot.nim.request.assert_not_awaited()
            return
        assert sorted(c[1] for c in bot.calls if c[0] == "recall") == [
            mid for mid, _ in messages
        ]
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["accepted", "verified", "rejected", "unknown"])
async def test_only_accepted_numeric_mute_covers_already_received_messages(
    bot, monkeypatch, result
):
    reader = configure(bot, monkeypatch)
    bot.business = numeric_moderation.BusinessClient.__new__(
        numeric_moderation.BusinessClient
    )
    bot.business._authorization_task = None
    reader.return_value = set()

    async def submit(*args, action_check=None, **kwargs):
        bot.business._authorization_task = asyncio.current_task()
        try:
            await action_check()
        finally:
            bot.business._authorization_task = None
        return {"status": result, "action": "mute", "submitted": True}

    bot.execute_moderation.side_effect = submit
    payloads = [
        (mid, await ingest(bot, mid, "123456")) for mid in ("100", "101", "102")
    ]
    runtime = runtime_for(bot)
    try:
        for mid, payload in payloads:
            assert await policy.handle(bot, "5", mid, payload, recall_queue=runtime)
        assert bot.execute_moderation.await_count == (
            1 if result in {"accepted", "verified"} else 3
        )
        # No live mute read is reused as permission or as a successful receipt.
        assert reader.await_count == bot.execute_moderation.await_count
        await drain_recalls(runtime)
        assert [call[1] for call in bot.calls if call[0] == "recall"] == [
            "100",
            "101",
            "102",
        ]
        with sqlite3.connect(bot.ledger.path.parent / "moderation.sqlite3") as db:
            rows = db.execute(
                "SELECT status,warning FROM content_violations ORDER BY message"
            ).fetchall()
        if result in {"accepted", "verified"}:
            assert rows == [
                ("muted", "accepted"),
                ("recalled", "accepted"),
                ("recalled", "accepted"),
            ]
        else:
            assert all(row[0] != "muted" for row in rows)
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["revision", "epoch", "nim", "business", "group", "expired"]
)
async def test_buffered_coverage_never_crosses_transport_or_policy_generation(
    bot, monkeypatch, change
):
    reader = configure(bot, monkeypatch)
    bot.business = numeric_moderation.BusinessClient.__new__(
        numeric_moderation.BusinessClient
    )
    bot.business._authorization_task = None
    payload = await ingest(bot, "100", "123456")
    buffered = await ingest(bot, "101", "123456")
    member = {"userId": "2", "nimId": "22"}
    first = await numeric_moderation.enforce(
        bot, "5", "100", payload, member, lambda: None
    )
    assert first["status"] == "accepted"
    if change == "revision":
        bot.config["_business_revision"] = "new"
    elif change == "epoch":
        bot.config["_business_epoch"] = 2
    elif change == "nim":
        bot.nim = SimpleNamespace(request=bot.nim.request)
    elif change == "business":
        bot.business = numeric_moderation.BusinessClient.__new__(
            numeric_moderation.BusinessClient
        )
        bot.business._authorization_task = None
    elif change == "group":
        bot.groups["5"] = "changed"
    else:
        for key in bot._numeric_mute_hints:
            bot._numeric_mute_hints[key] = (0, float("inf"))
    second = await numeric_moderation.enforce(
        bot, "5", "101", buffered, member, lambda: None
    )
    assert not second.get("covered_by_accepted_mute")
    assert bot.execute_moderation.await_count == 2
    reader.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["video", "forward"])
async def test_recall_only_media_cannot_hold_the_flood_sanction_lane(bot, kind):
    bot.config["moderation"].update(video_whitelist_only=True, recall_forward=True)
    runtime = runtime_for(bot)
    entered, release = asyncio.Event(), asyncio.Event()
    original = bot.nim.request.side_effect

    async def slow(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    bot.nim.request.side_effect = slow
    try:
        await ingest(bot, "100", "", kind=kind)
        await runtime.step()
        await asyncio.wait_for(asyncio.gather(*runtime.workers.values()), 1)
        assert bot.calls == []
        await runtime.step()
        await asyncio.wait_for(entered.wait(), 1)
        for mid in ("101", "102", "103", "104"):
            await ingest(bot, mid, "", kind=kind)
        for _ in range(4):
            await runtime.step()
            await asyncio.wait_for(asyncio.gather(*runtime.workers.values()), 1)
        assert bot.calls == [("mute", "2", 1)]
        release.set()
        await drain_recalls(runtime)
        assert len([call for call in bot.calls if call[0] == "recall"]) == 5
    finally:
        release.set()
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "submitted", "full"])
async def test_recall_only_cleanup_keeps_cancellation_and_queue_bounds(bot, phase):
    bot.config["moderation"].update(video_whitelist_only=True)
    runtime = runtime_for(bot, backlog=1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        entered.set()
        await release.wait()
        return 200, b""

    bot.nim.request.side_effect = slow
    if phase == "full":
        assert runtime.defer_recalls(bot, 1, AsyncMock(return_value=None))
        release.set()
    payload = await ingest(bot, "100", "", kind="video")
    try:
        await policy.handle(bot, "5", "100", payload, recall_queue=runtime)
        if phase == "submitted":
            await runtime.step()
            await asyncio.wait_for(entered.wait(), 1)
        await runtime.close()
        with sqlite3.connect(bot.ledger.path.parent / "moderation.sqlite3") as db:
            row = db.execute("SELECT status,warning FROM content_violations").fetchone()
        assert (
            row
            == {
                "queued": ("execution_rejected", "rejected"),
                "submitted": ("unknown", "unknown"),
                "full": ("recalled", "accepted"),
            }[phase]
        )
        before = bot.nim.request.await_count
        await policy.handle(bot, "5", "100", payload)
        assert bot.nim.request.await_count == before
    finally:
        release.set()
        await runtime.close()
