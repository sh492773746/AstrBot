"""Overlapping bursts reserve only new recalls and detach envelope decoding."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import flood
from astrbot.builtin_stars.wangshangliao_moderation.review_store import ReviewStore
from tests import test_wangshangliao_flood as fixtures
from tests.test_wangshangliao_content_fastlane import runtime_for
from tests.test_wangshangliao_flood import drain_recalls, ingest

bot = fixtures.bot
fresh_bot = fixtures.fresh_bot


class TracedStore(ReviewStore):
    """Record statement counts, never production messages or database payloads."""

    def __init__(self, path):
        super().__init__(path)
        self.statements = []

    @contextmanager
    def connect(self, **kwargs):
        with super().connect(**kwargs) as db:
            db.set_trace_callback(self.statements.append)
            yield db


def test_overlapping_windows_insert_each_recall_only_once(tmp_path):
    store = TracedStore(tmp_path / "moderation.sqlite3")
    identity = ("1", "5", "2", "22", "revision")
    for n in range(5, 101):
        messages = [str(mid) for mid in range(1000, 1000 + n)]
        operation, prior, pending = store.reserve_flood(
            str(n), *identity, messages[-1], 1000 + n / 100, messages
        )
        assert pending == (messages if n == 5 else [messages[-1]])
        assert operation == "5"
        assert prior == (None if n == 5 else "unknown")
    inserts = [
        sql
        for sql in store.statements
        if sql.startswith("INSERT INTO flood_recalls")
        or sql.startswith("INSERT OR IGNORE INTO flood_recalls")
    ]
    assert len(inserts) == 100
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM flood_recalls").fetchone() == (100,)
        assert db.execute("SELECT count(*) FROM flood_batches").fetchone() == (1,)


@pytest.mark.parametrize("state", ["accepted", "verified", "rejected", "unknown"])
def test_bulk_reservation_preserves_old_receipts_and_order(tmp_path, state):
    store = ReviewStore(tmp_path / "moderation.sqlite3")
    identity = ("1", "5", "2", "22", "revision")
    store.reserve_flood("first", *identity, "100", 1000, ["100"])
    store.finish_flood("first", "unknown")
    store.finish_flood("first", state, message="100")
    assert store.reserve_flood(
        "next", *identity, "102", 1001, ["101", "100", "102", "101"]
    ) == ("first", "unknown", ["101", "102"])
    with store.connect() as db:
        assert db.execute(
            "SELECT status FROM flood_recalls WHERE message='100'"
        ).fetchone() == (state,)


def test_concurrent_overlapping_reservations_do_not_double_own_recalls(tmp_path):
    store = ReviewStore(tmp_path / "moderation.sqlite3")
    store.initialize()
    identity = ("1", "5", "2", "22", "revision")
    barrier = threading.Barrier(2)

    def reserve(operation):
        """Start two local writers together against the same exact burst.

        Args:
            operation: Distinct proposed operation identifier.

        Returns:
            Original batch result and its newly reserved message identifiers.
        """
        barrier.wait(timeout=2)
        return store.reserve_flood(
            operation, *identity, "104", 1000, ["100", "101", "102", "103", "104"]
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, ("a", "b")))
    assert sorted(len(result[2]) for result in results) == [0, 5]
    assert len({result[0] for result in results}) == 1


@pytest.mark.asyncio
async def test_flood_envelope_decode_does_not_run_on_message_loop(bot, monkeypatch):
    runtime = runtime_for(bot)
    thread = threading.get_ident()
    decoders = []
    original = flood.json.loads
    try:
        for number in range(5):
            payload = await ingest(bot, str(100 + number), "", kind="image")

        def decode(encoded, *args, **kwargs):
            """Track only decoding of isolated original message envelopes.

            Args:
                encoded: JSON value supplied by the fixture.
                *args: Unchanged JSON decoder arguments.
                **kwargs: Unchanged JSON decoder options.

            Returns:
                Original decoded JSON value.
            """
            if isinstance(encoded, str) and '"_ingress_flood"' in encoded:
                decoders.append(threading.get_ident())
            return original(encoded, *args, **kwargs)

        monkeypatch.setattr(flood.json, "loads", decode)
        await runtime.execute(("fixture", "1", "5", "2"), bot, "104", payload, None)
        assert decoders and all(worker != thread for worker in decoders)
        await drain_recalls(runtime)
        assert len([call for call in bot.calls if call[0] == "mute"]) == 1
        assert len([call for call in bot.calls if call[0] == "recall"]) == 5
    finally:
        await runtime.close()
