"""Retired schedule recovery and in-flight delivery with no network access."""

import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay,
)
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_runtime as runtime,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from tests.test_wangshangliao_native_video import prepared as prepared
from tests.test_wangshangliao_video_delivery import flow as flow


@pytest.fixture
def worker(flow, monkeypatch):
    config = video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL, enabled=True)
    with video_relay.database(flow.path) as db:
        db.execute("UPDATE relay_configs SET config=?", (config.model_dump_json(),))
        db.execute(
            "INSERT INTO relay_schedules VALUES(?,?,?,?,?,?)",
            ("43506527", "1459282", 1, time.time() - 1, "scheduled", ""),
        )
        row = dict(
            db.execute(
                "SELECT s.*,c.config FROM relay_schedules s JOIN relay_configs c "
                "ON s.account=c.account AND s.group_id=c.group_id"
            ).fetchone()
        )
    adapter = flow.adapter
    adapter.meta = lambda: SimpleNamespace(id="fixture", name="wangshangliao")
    adapter.connection_state = "online"
    adapter.config = {
        "id": "fixture",
        "type": "wangshangliao",
        "account_id": adapter.account,
        "enable": True,
        "enabled_groups": ["1459282"],
    }
    plugin = SimpleNamespace(
        dashboard_page=SimpleNamespace(active=True),
        context=SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[adapter])
        ),
        open_service=SimpleNamespace(
            active=True,
            rule_replies=SimpleNamespace(
                read=Mock(return_value={"version": 1}),
                send_guard=Mock(),
            ),
        ),
    )
    monkeypatch.setattr(runtime, "account_guard", lambda _: Mock())
    path = flow.path
    monkeypatch.setattr(runtime, "instance_dir", lambda _: path.parent)
    worker = runtime.VideoRelayRuntime(plugin)
    worker.active = True
    return worker, flow, row


async def run_claimed_delivery(worker):
    """Exercise an already claimed job without enabling a scheduling loop."""
    service, flow, row = worker
    with video_relay.database(flow.path) as db:
        assert (
            db.execute(
                "UPDATE relay_schedules SET state='running' WHERE account=? AND group_id=? "
                "AND version=? AND state='scheduled' AND next_at<=?",
                (row["account"], row["group_id"], row["version"], time.time()),
            ).rowcount
            == 1
        )
    await service.deliver(flow.adapter, flow.path, row)


@pytest.mark.asyncio
async def test_claimed_job_sends_once_then_stops_on_recovery(worker):
    service, flow, row = worker
    await run_claimed_delivery(worker)
    flow.send.assert_awaited_once()
    with video_relay.database(flow.path) as db:
        schedule = dict(db.execute("SELECT * FROM relay_schedules").fetchone())
        assert schedule["state"] == "scheduled"
        assert schedule["next_at"] >= time.time() + 1190
        assert (
            db.execute("SELECT cleanup_state FROM relay_video_jobs").fetchone()[0]
            == "deleted"
        )
    await service.tick()
    flow.send.assert_awaited_once()
    await service.close()


@pytest.mark.asyncio
async def test_database_busy_during_schedule_completion_does_not_resend(
    worker, monkeypatch
):
    service, flow, _ = worker
    writes = 0

    class BusyOnce(runtime.AsyncDatabase):
        async def execute(self, sql, parameters=()):
            nonlocal writes
            if sql.startswith("UPDATE relay_schedules SET state=?,error=?,next_at=?"):
                writes += 1
                if writes == 1:
                    error = sqlite3.OperationalError("database is locked")
                    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                    raise error
            return await super().execute(sql, parameters)

    monkeypatch.setattr(runtime, "AsyncDatabase", BusyOnce)
    await run_claimed_delivery(worker)
    assert writes == 2
    flow.send.assert_awaited_once()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("scheduled", "")
        assert (
            db.execute("SELECT state FROM relay_publications").fetchone()[0]
            == "accepted"
        )
    await service.close()


@pytest.mark.asyncio
async def test_unknown_receipt_blocks_schedule_without_retry(worker):
    service, flow, row = worker
    flow.send.return_value = "unknown"
    await run_claimed_delivery(worker)
    await service.tick()
    await service.tick()
    flow.send.assert_awaited_once()
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "blocked"
        )
        assert (
            db.execute("SELECT state FROM relay_publications").fetchone()[0]
            == "unknown"
        )
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("transient_state", ["reconnecting", "rate_limited"])
async def test_transport_recovery_does_not_resurrect_legacy_job(
    worker, transient_state
):
    service, flow, _ = worker

    async def disconnect(*args, **kwargs):
        flow.adapter.connection_state = transient_state
        return flow.fetch.return_value

    flow.fetch.side_effect = disconnect
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        schedule = db.execute(
            "SELECT state,error,next_at FROM relay_schedules"
        ).fetchone()
        assert tuple(schedule)[:2] == ("scheduled", runtime.RECONNECT_ERROR)
        assert time.time() < schedule["next_at"] <= time.time() + 30
        assert tuple(
            db.execute("SELECT state,cleanup_state FROM relay_video_jobs").fetchone()
        ) == ("failed", "deleted")
        assert db.execute("SELECT COUNT(*) FROM relay_publications").fetchone()[0] == 0
        db.execute("UPDATE relay_schedules SET next_at=?", (time.time() - 1,))

    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_awaited_once()

    flow.adapter.connection_state = "online"
    flow.fetch.side_effect = None
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_awaited_once()
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "stopped"
        )
        assert db.execute("SELECT count(*) FROM relay_publications").fetchone()[0] == 0
    await service.close()


@pytest.mark.asyncio
async def test_group_revocation_during_reconnect_stays_blocked(worker):
    service, flow, _ = worker

    async def disconnect(*args, **kwargs):
        flow.adapter.connection_state = "reconnecting"
        flow.adapter.config["enabled_groups"] = []
        return flow.fetch.return_value

    flow.fetch.side_effect = disconnect
    await run_claimed_delivery(worker)
    flow.adapter.connection_state = "online"
    await service.tick()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", "video_schedule_revoked")
    assert not service.tasks
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "job_state", "schedule_state"),
    [
        ("known_upload", "not_sent", "scheduled"),
        ("unknown_upload", "unknown", "blocked"),
        ("native_send", "unknown", "blocked"),
    ],
)
async def test_reconnect_preserves_submission_fences(
    worker, phase, job_state, schedule_state
):
    service, flow, _ = worker

    async def disconnect(*args, **kwargs):
        flow.adapter.connection_state = "reconnecting"
        if phase == "known_upload":
            return flow.upload.return_value
        failure = ProtocolError(runtime.RECONNECT_ERROR)
        failure.submitted = True
        raise failure

    target = flow.send if phase == "native_send" else flow.upload
    target.side_effect = disconnect
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == (schedule_state, runtime.RECONNECT_ERROR)
        assert tuple(
            db.execute(
                "SELECT state,error,cleanup_state FROM relay_video_jobs"
            ).fetchone()
        ) == (job_state, runtime.RECONNECT_ERROR, "deleted")
        original = tuple(
            db.execute("SELECT job,state FROM relay_publications").fetchone()
        )
        assert original[1] == job_state
        db.execute("UPDATE relay_schedules SET next_at=?", (time.time() - 1,))

    flow.adapter.connection_state = "online"
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_awaited_once()
    flow.upload.assert_awaited_once()
    assert flow.send.await_count == (1 if phase == "native_send" else 0)
    with video_relay.database(flow.path) as db:
        assert [
            tuple(row) for row in db.execute("SELECT job,state FROM relay_publications")
        ] == [original]
    await service.close()


@pytest.mark.asyncio
async def test_restart_never_restarts_claimed_schedule(worker):
    service, flow, _ = worker
    with video_relay.database(flow.path) as db:
        db.execute("UPDATE relay_schedules SET state='running'")
    await service.tick()
    flow.fetch.assert_not_awaited()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == (
            "blocked",
            "process_interrupted",
        )
    await service.close()


@pytest.mark.asyncio
async def test_interrupted_schedule_remains_blocked_after_recovery_tick(worker):
    service, flow, _ = worker
    with video_relay.database(flow.path) as db:
        db.execute("UPDATE relay_schedules SET state='running'")
    await service.tick()
    flow.fetch.assert_not_awaited()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", "process_interrupted")
    await service.tick()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", "process_interrupted")
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
async def test_disable_before_upload_invalidates_inflight_preview(worker):
    service, flow, _ = worker

    async def disable(*args):
        with video_relay.database(flow.path) as db:
            db.execute("UPDATE relay_configs SET version=2")
            db.execute("UPDATE relay_schedules SET state='stopped',version=2")
        return flow.fetch.return_value

    flow.fetch.side_effect = disable
    await run_claimed_delivery(worker)
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    assert not list((flow.path.parent / "video-relay-cache").iterdir())
    await service.close()


@pytest.mark.asyncio
async def test_offline_or_disabled_config_does_not_claim_schedule(worker):
    service, flow, _ = worker
    flow.adapter.connection_state = "offline"
    await service.tick()
    assert not service.tasks
    flow.adapter.connection_state = "online"
    with video_relay.database(flow.path) as db:
        row = json.loads(db.execute("SELECT config FROM relay_configs").fetchone()[0])
        row["enabled"] = False
        db.execute("UPDATE relay_configs SET config=?", (json.dumps(row),))
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_not_awaited()
    await service.close()
