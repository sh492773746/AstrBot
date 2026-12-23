"""Metadata-first ranking refresh budgets and immutable-payload invalidation."""

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from datetime import datetime
from math import ceil
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import rankings
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError


@pytest.fixture
def budget(tmp_path, monkeypatch):
    """Build a temporary WAL inbox and a live, explicitly enabled scope."""
    now = datetime(2026, 11, 16, 12, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    monkeypatch.setattr(rankings.time, "time", lambda: now)
    monkeypatch.setattr(rankings, "instance_dir", lambda _: tmp_path)
    monkeypatch.setattr(rankings, "is_managed_account", lambda _: False)
    monkeypatch.setattr(rankings, "flood_fixture", lambda *_: None)
    path = tmp_path / "messages.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(
            "CREATE TABLE inbox(account,team,message,payload,state,received_at,pruned_at);"
            "CREATE INDEX ranking_window ON inbox(account,team,received_at);"
            "CREATE TABLE observed_recalls(account,group_id,message_id,received_at);"
            "CREATE TABLE outbox(key,state);"
        )
    adapter = SimpleNamespace(
        account="1",
        nim_account="901",
        ledger=SimpleNamespace(path=path, db=object()),
        config={
            "id": "refresh-budget",
            "enable": True,
            "enabled_groups": ["5"],
            "_business_epoch": 1,
            "moderation": {"enabled": True, "automation_enabled": True},
        },
    )
    return SimpleNamespace(
        path=path,
        now=now,
        adapter=adapter,
        runtime=rankings.DailyRankings(),
    )


def seed(budget, count=96, *, previous_day=False, interval=31):
    """Insert distinct, eligible fixture messages entirely within one source day.

    Args:
        budget: Isolated inbox and clock.
        count: Number of source rows.
        previous_day: Whether to place the rows in yesterday's window.
        interval: Source timestamp spacing in seconds.
    """
    lower = budget.now - 36000 - 86400 * previous_day
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.executemany(
            "INSERT INTO inbox VALUES('1','5',?,?,'processed',?,NULL)",
            [
                (
                    str(index),
                    json.dumps(
                        {
                            "sender": "10",
                            "name": "Member",
                            "text": f"Private fixture body {index}",
                            "created_at": lower + index * interval,
                        }
                    ),
                    lower + index * interval,
                )
                for index in range(count)
            ],
        )


@pytest.fixture
def reads(monkeypatch):
    """Count payload SELECTs and decoded rows without inspecting live storage."""
    recorded = SimpleNamespace(payload=[], decoded=[])
    connect = rankings.aiosqlite.connect
    decode = rankings._decode_batch

    def trace(sql):
        if sql.startswith("SELECT") and "payload" in sql:
            recorded.payload.append(sql)

    @asynccontextmanager
    async def traced_connect(*args, **kwargs):
        async with connect(*args, **kwargs) as db:
            await db.set_trace_callback(trace)
            yield db

    def traced_decode(rows, account):
        recorded.decoded.extend(row[0] for row in rows)
        return decode(rows, account)

    monkeypatch.setattr(rankings.aiosqlite, "connect", traced_connect)
    monkeypatch.setattr(rankings, "_decode_batch", traced_decode)
    return recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_day", [False, True])
@pytest.mark.parametrize("settled", [False, True])
async def test_unchanged_refresh_neither_reads_nor_decodes_payloads(
    budget, reads, monkeypatch, previous_day, settled
):
    seed(budget, previous_day=previous_day)
    before = await budget.runtime.snapshot(
        budget.adapter,
        "5",
        previous_day=previous_day,
        settled=settled,
        include_activity=True,
    )
    assert before[2][0][2] == 96
    assert len(reads.payload) == 3
    assert len(reads.decoded) == 96
    reads.payload.clear()
    reads.decoded.clear()
    budget.runtime.cache.clear()
    monkeypatch.setattr(
        rankings,
        "_message_batch",
        lambda *_: pytest.fail("Unchanged payloads must not be normalized again"),
    )
    after = await budget.runtime.snapshot(
        budget.adapter,
        "5",
        previous_day=previous_day,
        settled=settled,
        include_activity=True,
    )
    assert after == before
    assert not reads.payload and not reads.decoded


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_day", [False, True])
@pytest.mark.parametrize(
    "change", ["state", "prune", "delete", "recall", "outbox", "violation"]
)
async def test_late_invalidation_rereads_only_changed_payload_batches(
    budget, reads, previous_day, change
):
    seed(budget, previous_day=previous_day)
    await budget.runtime.snapshot(budget.adapter, "5", previous_day=previous_day)
    reads.payload.clear()
    reads.decoded.clear()
    with closing(sqlite3.connect(budget.path)) as db, db:
        if change == "state":
            db.execute("UPDATE inbox SET state='needs_review' WHERE message='95'")
        elif change == "prune":
            db.execute("UPDATE inbox SET payload='{}',pruned_at=1 WHERE message='95'")
        elif change == "delete":
            db.execute("DELETE FROM inbox WHERE message='95'")
        elif change == "recall":
            db.execute(
                "INSERT INTO observed_recalls VALUES('1','5','95',?)",
                (budget.now,),
            )
        elif change == "outbox":
            db.execute("INSERT INTO outbox VALUES('recall/1/5/95','unknown')")
    if change == "violation":
        with (
            closing(sqlite3.connect(budget.path.parent / "moderation.sqlite3")) as db,
            db,
        ):
            db.execute(
                "CREATE TABLE content_violations(account,group_id,message,observed,status)"
            )
            db.execute(
                "INSERT INTO content_violations VALUES('1','5','95',?,'review_only')",
                (budget.now,),
            )
    budget.runtime.cache.clear()
    result = await budget.runtime.snapshot(
        budget.adapter, "5", previous_day=previous_day, include_activity=True
    )
    assert result[2][0][2] == 95
    if change in {"state", "prune", "delete"}:
        assert len(reads.payload) == 1
        assert set(reads.decoded) == {
            str(index) for index in range(64, 95 if change == "delete" else 96)
        }
    else:
        assert not reads.payload and not reads.decoded
    if change == "state":
        with closing(sqlite3.connect(budget.path)) as db, db:
            db.execute("UPDATE inbox SET state='processed' WHERE message='95'")
        budget.runtime.cache.clear()
        restored = await budget.runtime.snapshot(
            budget.adapter, "5", previous_day=previous_day
        )
        assert restored[2][0][2] == 96


@pytest.mark.asyncio
async def test_settled_cache_only_invalidated_by_recalls_of_source_messages(
    budget, reads
):
    seed(budget, previous_day=True)

    async def refresh():
        budget.runtime.cache.clear()
        budget.runtime.normalized_cache.clear()
        return await budget.runtime.snapshot(
            budget.adapter, "5", previous_day=True, settled=True, include_activity=True
        )

    before = await refresh()
    assert before[2][0][2] == 96
    reads.payload.clear()
    reads.decoded.clear()
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute(
            "INSERT INTO inbox VALUES('1','5','today','{}','processed',?,NULL)",
            (budget.now - 60,),
        )
        db.execute("INSERT INTO outbox VALUES('recall/1/5/today','accepted')")
        db.execute(
            "INSERT INTO observed_recalls VALUES('1','5','today',?)", (budget.now,)
        )
    assert await refresh() == before
    assert not reads.payload and not reads.decoded

    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute(
            "INSERT INTO observed_recalls VALUES('1','5','95',?)", (budget.now,)
        )
    assert (await refresh())[2][0][2] == 95


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_day", [False, True])
async def test_late_backdated_row_reads_only_the_new_batch(budget, reads, previous_day):
    seed(budget, previous_day=previous_day)
    await budget.runtime.snapshot(budget.adapter, "5", previous_day=previous_day)
    reads.payload.clear()
    reads.decoded.clear()
    stamp = budget.now - 35985 - 86400 * previous_day
    payload = json.dumps(
        {"sender": "11", "name": "Late", "text": "Late text", "created_at": stamp}
    )
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute(
            "INSERT INTO inbox VALUES('1','5','late',?,'processed',?,NULL)",
            (payload, stamp),
        )
    budget.runtime.cache.clear()
    result = await budget.runtime.snapshot(
        budget.adapter, "5", previous_day=previous_day
    )
    assert result[2] == [("10", "Member", 96), ("11", "Late", 1)]
    assert len(reads.payload) == 1 and reads.decoded == ["late"]


@pytest.mark.asyncio
async def test_cache_bound_keeps_hits_useful_without_storing_bodies(
    budget, reads, monkeypatch
):
    monkeypatch.setattr(rankings, "NORMALIZED_CACHE_BATCHES", 2)
    seed(budget)
    before = await budget.runtime.snapshot(budget.adapter, "5")
    assert len(budget.runtime.normalized_cache) == 2
    reads.payload.clear()
    reads.decoded.clear()
    budget.runtime.cache.clear()
    assert await budget.runtime.snapshot(budget.adapter, "5") == before
    assert len(budget.runtime.normalized_cache) == 2
    assert len(reads.payload) == 1
    assert reads.decoded == [str(index) for index in range(32)]
    assert "Private fixture body" not in repr(budget.runtime.normalized_cache)
    for normalized in budget.runtime.normalized_cache.values():
        assert len(normalized) <= rankings.CPU_BATCH_SIZE
        assert all(
            isinstance(entry[-1], bytes) and len(entry[-1]) == 32
            for entry in normalized
        )


@pytest.mark.asyncio
async def test_pruning_between_metadata_and_payload_reads_is_consistent(
    budget, monkeypatch
):
    seed(budget)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    decode = rankings._decode_batch

    def blocked_decode(*args):
        if not entered.is_set():
            entered.set()
            try:
                if not release.wait(5):
                    raise TimeoutError("Fixture did not release the worker")
            finally:
                finished.set()
        return decode(*args)

    monkeypatch.setattr(rankings, "_decode_batch", blocked_decode)
    task = asyncio.create_task(budget.runtime.snapshot(budget.adapter, "5"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        with closing(sqlite3.connect(budget.path)) as db, db:
            db.execute("UPDATE inbox SET payload='{}',pruned_at=1 WHERE message='95'")
        release.set()
        assert (await task)[2][0][2] == 96
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        await asyncio.gather(task, return_exceptions=True)
    budget.runtime.cache.clear()
    assert (await budget.runtime.snapshot(budget.adapter, "5"))[2][0][2] == 95


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_day", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_warm_metadata_read_cannot_publish(
    budget, monkeypatch, previous_day, cancel
):
    seed(budget, previous_day=previous_day)
    await budget.runtime.snapshot(budget.adapter, "5", previous_day=previous_day)
    budget.runtime.cache.clear()
    normalized = dict(budget.runtime.normalized_cache)
    settled = dict(budget.runtime.settled_cache)
    entered, release = asyncio.Event(), asyncio.Event()
    fetchmany = rankings.aiosqlite.Cursor.fetchmany

    async def blocked_fetchmany(cursor, *args, **kwargs):
        rows = await fetchmany(cursor, *args, **kwargs)
        entered.set()
        await release.wait()
        return rows

    monkeypatch.setattr(rankings.aiosqlite.Cursor, "fetchmany", blocked_fetchmany)
    task = asyncio.create_task(
        budget.runtime.snapshot(budget.adapter, "5", previous_day=previous_day)
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            budget.adapter.config["_business_epoch"] += 1
            release.set()
            with pytest.raises(ProtocolError, match="ranking_scope"):
                await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert not budget.runtime.cache
    assert budget.runtime.normalized_cache == normalized
    assert budget.runtime.settled_cache == settled


@pytest.mark.asyncio
async def test_large_warm_group_has_bounded_io_and_reduction_work(
    budget, reads, monkeypatch
):
    count = 8704
    seed(budget, count, interval=1)
    before = await budget.runtime.snapshot(budget.adapter, "5", settled=True)
    budget.runtime.cache.clear()
    reads.payload.clear()
    reads.decoded.clear()
    calls = {"metadata": 0, "reduce": 0}
    fetchmany = rankings.aiosqlite.Cursor.fetchmany
    reduce = rankings._reduce_batch

    async def counted_fetchmany(cursor, size=None):
        calls["metadata"] += 1
        assert size == rankings.READ_BATCH_SIZE
        return await fetchmany(cursor, size)

    def counted_reduce(*args):
        calls["reduce"] += 1
        return reduce(*args)

    monkeypatch.setattr(rankings.aiosqlite.Cursor, "fetchmany", counted_fetchmany)
    monkeypatch.setattr(rankings, "_reduce_batch", counted_reduce)
    assert await budget.runtime.snapshot(budget.adapter, "5", settled=True) == before
    assert not reads.payload and not reads.decoded
    assert calls["metadata"] == ceil(count / rankings.READ_BATCH_SIZE) + 1
    assert calls["reduce"] == ceil(count / rankings.REDUCE_BATCH_SIZE) + 1
    assert len(budget.runtime.normalized_cache) <= rankings.NORMALIZED_CACHE_BATCHES


@pytest.mark.asyncio
async def test_metadata_scan_limit_fails_before_any_payload_reads(budget, reads):
    with closing(sqlite3.connect(budget.path)) as db, db:
        db.execute(
            "WITH RECURSIVE rows(n) AS (SELECT 1 UNION ALL "
            "SELECT n+1 FROM rows WHERE n<100001) "
            "INSERT INTO inbox SELECT '1','5',CAST(n AS TEXT),'{}',"
            "'needs_review',?,NULL FROM rows",
            (budget.now - 100,),
        )
    with pytest.raises(ProtocolError, match="ranking_limit"):
        await budget.runtime.snapshot(budget.adapter, "5")
    assert not reads.payload and not reads.decoded
    assert not budget.runtime.cache
    assert not budget.runtime.normalized_cache and not budget.runtime.settled_cache
