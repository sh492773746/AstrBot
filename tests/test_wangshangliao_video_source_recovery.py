"""Pre-submission source failures must not stop unrelated future publications."""

import json
import sqlite3
import time
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import video_relay
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_delivery as delivery,
)
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_runtime as runtime,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from astrbot.dashboard.responses import ApiError
from tests.test_wangshangliao_native_guide_upload import Response, Session
from tests.test_wangshangliao_native_video import prepared as prepared
from tests.test_wangshangliao_video_delivery import flow as flow
from tests.test_wangshangliao_video_runtime import run_claimed_delivery
from tests.test_wangshangliao_video_runtime import worker as worker


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 403, 404, 429, 500, 503])
async def test_rejected_media_is_skipped_without_following_redirects(
    monkeypatch, prepared, status
):
    records = [
        {
            "vod_id": value,
            "vod_name": "neutral fixture",
            "vod_play_url": f"media$https://cdn.example.com/{value}.mp4",
        }
        for value in (11, 12)
    ]
    session = Session(
        [
            Response(json.dumps({"code": 1, "list": records}).encode()),
            Response(json.dumps({"code": 1, "list": [records[0]]}).encode()),
            Response(status=status),
            Response(json.dumps({"code": 1, "list": [records[1]]}).encode()),
            Response(prepared.data),
        ]
    )
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    validate, rejected = AsyncMock(), AsyncMock()
    item, data = await delivery.fetch_cms_video(
        video_relay.RelayConfig(cms_url="https://cms.example.com/api"),
        set(),
        Mock(),
        validate_candidate=validate,
        reject_candidate=rejected,
    )
    assert item.vod_id == 12 and data == prepared.data
    rejected.assert_awaited_once_with(11, "video_source_rejected")
    validate.assert_awaited_once_with(prepared.data)
    assert len(session.calls) == 5
    assert all(call[2]["allow_redirects"] is False for call in session.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "video_source_rejected",
        "tmzyz_gateway_response_invalid",
        "video_player_unsupported",
    ],
)
async def test_rejected_source_round_waits_interval_without_upload_or_publication(
    worker, reason
):
    service, flow, _ = worker
    flow.fetch.side_effect = ProtocolError(reason)
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        schedule = db.execute("SELECT * FROM relay_schedules").fetchone()
        assert schedule["state"] == "scheduled"
        assert schedule["error"] == reason
        assert schedule["next_at"] >= time.time() + 1190
        assert tuple(
            db.execute(
                "SELECT state,error,cleanup_state FROM relay_video_jobs"
            ).fetchone()
        ) == ("failed", reason, "deleted")
        assert db.execute("SELECT count(*) FROM relay_publications").fetchone()[0] == 0
    await service.tick()
    flow.fetch.assert_awaited_once()
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "video_duration_limit",
        "video_source_size_limit",
        "video_size_limit",
        "video_format_unsupported",
        "video_manifest_invalid",
        "video_compression_size_limit",
        "video_compression_timeout",
        "video_prepare_timeout",
    ],
)
async def test_recorded_selection_backoff_does_not_resume_retired_schedule(
    worker, monkeypatch, reason
):
    service, flow, _ = worker
    flow.fetch.side_effect = ProtocolError(reason)
    clock = time.time()
    monkeypatch.setattr(runtime.time, "time", lambda: clock)

    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        schedule = dict(db.execute("SELECT * FROM relay_schedules").fetchone())
        assert (schedule["state"], schedule["error"]) == ("scheduled", reason)
        assert schedule["next_at"] == clock + 60
        assert tuple(
            db.execute(
                "SELECT state,error,cleanup_state FROM relay_video_jobs"
            ).fetchone()
        ) == ("failed", reason, "deleted")
        assert db.execute("SELECT count(*) FROM relay_publications").fetchone()[0] == 0

    clock += 59
    await service.tick()
    flow.fetch.assert_awaited_once()
    clock += 1
    flow.fetch.side_effect = None
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_awaited_once()
    flow.send.assert_not_awaited()
    with video_relay.database(flow.path) as db:
        schedule = dict(db.execute("SELECT * FROM relay_schedules").fetchone())
        assert (schedule["state"], schedule["error"]) == ("stopped", "")
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [False, True])
async def test_short_selection_retry_requires_current_cleaned_unsubmitted_job(
    worker, monkeypatch, recorded
):
    service, flow, _ = worker
    if recorded:
        with video_relay.database(flow.path) as db:
            db.execute(
                "INSERT INTO relay_video_jobs "
                "(id,account,group_id,actor,revision,version,token_digest,expires,"
                "state,error,created,updated,cleanup_state) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "old",
                    "43506527",
                    "1459282",
                    "cms-schedule:fixture",
                    "old",
                    1,
                    "",
                    0,
                    "failed",
                    "video_duration_limit",
                    time.time() - 10,
                    time.time() - 10,
                    "deleted",
                ),
            )
    control = AsyncMock(
        side_effect=ApiError("fixture", data={"code": "video_duration_limit"})
    )
    monkeypatch.setattr(runtime, "delivery_control", control)
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        schedule = db.execute("SELECT * FROM relay_schedules").fetchone()
        assert schedule["state"] == "scheduled"
        assert schedule["next_at"] >= time.time() + 1190
    flow.fetch.assert_not_awaited()
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["current", "stale", "missing"])
async def test_empty_scan_retries_early_only_after_current_durable_progress(
    worker, monkeypatch, progress
):
    service, flow, _ = worker
    clock = time.time()
    monkeypatch.setattr(runtime.time, "time", lambda: clock)

    async def no_eligible_candidate(*args, **kwargs):
        if progress != "missing":
            with video_relay.database(flow.path) as db:
                db.execute(
                    "INSERT INTO relay_scan_cursors VALUES(?,?,?,?,?,?,?,?)",
                    (
                        "43506527",
                        "1459282",
                        args[0].cms_url,
                        1,
                        0,
                        6,
                        0,
                        clock if progress == "current" else clock - 10,
                    ),
                )
        raise ProtocolError("video_cms_unavailable")

    flow.fetch.side_effect = no_eligible_candidate
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        schedule = db.execute("SELECT * FROM relay_schedules").fetchone()
        assert (schedule["state"], schedule["error"]) == (
            "scheduled",
            "video_cms_unavailable",
        )
        assert schedule["next_at"] == clock + (60 if progress == "current" else 1200)
        assert db.execute("SELECT count(*) FROM relay_publications").fetchone()[0] == 0
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
async def test_unclassified_preparation_logs_only_class_and_submission_phase(
    worker, monkeypatch
):
    service, flow, _ = worker
    warning = Mock()
    monkeypatch.setattr(delivery.logger, "warning", warning)
    flow.fetch.side_effect = RuntimeError(
        "https://media.invalid/file?signature=do-not-log"
    )
    await run_claimed_delivery(worker)

    warning.assert_called_once()
    assert warning.call_args.args[2:] == ("RuntimeError", False, False)
    assert "do-not-log" not in str(warning.call_args)
    assert "https://" not in str(warning.call_args)
    with video_relay.database(flow.path) as db:
        schedule = db.execute("SELECT * FROM relay_schedules").fetchone()
        assert (schedule["state"], schedule["error"]) == (
            "scheduled",
            "video_operation_failed",
        )
        assert schedule["next_at"] >= time.time() + 1190
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "reason", "delay"),
    [
        (sqlite3.SQLITE_BUSY_SNAPSHOT, delivery.VIDEO_DATABASE_BUSY, 60),
        (sqlite3.SQLITE_LOCKED, delivery.VIDEO_DATABASE_BUSY, 60),
        (sqlite3.SQLITE_IOERR, "video_operation_failed", 1200),
    ],
)
async def test_only_unsubmitted_sqlite_contention_gets_early_retry(
    worker, monkeypatch, code, reason, delay
):
    service, flow, _ = worker
    clock = time.time()
    monkeypatch.setattr(runtime.time, "time", lambda: clock)
    warning = Mock()
    monkeypatch.setattr(delivery.logger, "warning", warning)
    failure = sqlite3.OperationalError("private SQLite diagnostic")
    failure.sqlite_errorcode = code
    flow.fetch.side_effect = failure
    await run_claimed_delivery(worker)
    warning.assert_called_once()
    assert warning.call_args.args[2:] == (code, False, False)
    assert "private SQLite diagnostic" not in str(warning.call_args)
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error,next_at FROM relay_schedules").fetchone()
        ) == ("scheduled", reason, clock + delay)
        assert db.execute("SELECT count(*) FROM relay_publications").fetchone()[0] == 0
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
async def test_sqlite_contention_after_send_starts_keeps_unknown_fence(worker):
    service, flow, _ = worker
    failure = sqlite3.OperationalError("database is locked")
    failure.sqlite_errorcode = sqlite3.SQLITE_BUSY
    flow.send.side_effect = failure
    await run_claimed_delivery(worker)
    await service.tick()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", delivery.VIDEO_DATABASE_BUSY)
        assert db.execute("SELECT state FROM relay_publications").fetchone()[0] == (
            "unknown"
        )
    assert not service.tasks
    flow.send.assert_awaited_once()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "not_sent", "rejected"])
@pytest.mark.parametrize(
    "reason",
    [
        "video_operation_failed",
        "video_source_rejected",
        "video_size_limit",
        "video_duration_limit",
        "video_source_size_limit",
        "video_manifest_invalid",
        "video_compression_timeout",
    ],
)
async def test_returned_failure_never_unblocks_a_submitted_round(
    worker, monkeypatch, state, reason
):
    service, flow, _ = worker
    control = AsyncMock(
        side_effect=[
            {"id": "fixture", "token": "fixture-token"},
            {"state": state, "error": reason},
        ]
    )
    monkeypatch.setattr(runtime, "delivery_control", control)
    await run_claimed_delivery(worker)
    await service.tick()
    await service.tick()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", reason)
    assert control.await_count == 2
    flow.fetch.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "video_schedule_revoked",
        "business_native_permission",
        "video_source_address_rejected",
        "video_range_invalid",
    ],
)
async def test_source_recovery_never_relaxes_authority_or_transport_fences(
    worker, reason
):
    service, flow, _ = worker
    flow.fetch.side_effect = ProtocolError(reason)
    await run_claimed_delivery(worker)
    transient = reason == "business_native_permission"
    with video_relay.database(flow.path) as db:
        row = db.execute("SELECT state,error,next_at FROM relay_schedules").fetchone()
        assert row["error"] == reason
        assert row["state"] == ("scheduled" if transient else "blocked")
        if transient:
            assert row["next_at"] >= time.time() + runtime.AUTHORITY_RETRY_SECONDS - 1
    await service.tick()
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == (("stopped", "") if transient else ("blocked", reason))
    flow.fetch.assert_awaited_once()
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["video_readback_failed", "video_readback_mismatch"])
async def test_upload_readback_failure_keeps_dedup_but_not_permanent_pause(
    worker, reason
):
    service, flow, _ = worker
    error = ProtocolError(reason)
    error.submitted, error.asset_id = True, "1234567890"
    flow.upload.side_effect = error
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("scheduled", reason)
        assert (
            db.execute("SELECT next_at FROM relay_schedules").fetchone()[0]
            >= time.time() + 1190
        )
        job = dict(db.execute("SELECT * FROM relay_video_jobs").fetchone())
        assert (job["state"], job["error"], job["cleanup_state"]) == (
            "unknown",
            reason,
            "deleted",
        )
        publication = tuple(db.execute("SELECT * FROM relay_publications").fetchone())
        assert publication[6] == "unknown"
    flow.send.assert_not_awaited()
    await service.tick()
    flow.upload.assert_awaited_once()
    flow.fetch.assert_awaited_once()
    with video_relay.database(flow.path) as db:
        assert publication == tuple(
            db.execute("SELECT * FROM relay_publications").fetchone()
        )
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, None, 0])
async def test_missing_or_uncertain_send_phase_still_blocks(
    worker, monkeypatch, started
):
    service, flow, _ = worker
    result = {
        "id": "fixture",
        "state": "unknown",
        "error": "video_readback_failed",
    }
    if started is not None:
        result["send_started"] = started
    control = AsyncMock(
        side_effect=[{"id": "fixture", "token": "fixture-token"}, result]
    )
    monkeypatch.setattr(runtime, "delivery_control", control)
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "blocked"
        )
    await service.close()


@pytest.mark.asyncio
async def test_returned_phase_without_matching_durable_job_cannot_resume(
    worker, monkeypatch
):
    service, flow, _ = worker
    control = AsyncMock(
        side_effect=[
            {"id": "fixture", "token": "fixture-token"},
            {
                "id": "fixture",
                "state": "unknown",
                "error": "video_readback_failed",
                "send_started": False,
            },
        ]
    )
    monkeypatch.setattr(runtime, "delivery_control", control)
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "blocked"
        )
    await service.close()


@pytest.mark.asyncio
async def test_route_discovery_does_not_restore_a_legacy_schedule(worker):
    service, flow, _ = worker
    flow.adapter.groups = {}
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_not_awaited()
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "stopped"
        )
    flow.adapter.groups["1459282"] = "9001"
    await service.tick()
    assert not service.tasks
    flow.fetch.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("logging_failure", [False, True])
@pytest.mark.parametrize("failure", [None, "timeout", "connection", "payload", "tls"])
async def test_readback_diagnostic_cannot_change_upload_phase(
    worker, monkeypatch, logging_failure, failure
):
    service, flow, _ = worker
    error = ProtocolError("video_readback_failed")
    error.submitted, error.asset_id = True, "1234567890"
    error.readback_part = "thumbnail"
    if failure is None:
        error.readback_status = 503
    else:
        error.readback_failure = failure
    flow.upload.side_effect = error
    record = Mock(side_effect=RuntimeError if logging_failure else None)
    monkeypatch.setattr(delivery, "record", record)
    await run_claimed_delivery(worker)
    record.assert_called_once_with(
        flow.adapter,
        "video_readback",
        "rejected",
        group="1459282",
        action="thumbnail",
        error="video_readback_failed",
        **({"provider_code": 503} if failure is None else {"route": failure}),
    )
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("scheduled", "video_readback_failed")
        assert tuple(
            db.execute(
                "SELECT state,error,cleanup_state FROM relay_video_jobs"
            ).fetchone()
        ) == ("unknown", "video_readback_failed", "deleted")
    flow.send.assert_not_awaited()
    await service.close()


@pytest.mark.asyncio
async def test_actual_native_send_exception_remains_blocked(worker):
    service, flow, _ = worker
    flow.send.side_effect = ProtocolError("video_readback_failed")
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        assert tuple(
            db.execute("SELECT state,error FROM relay_schedules").fetchone()
        ) == ("blocked", "video_readback_failed")
        assert (
            db.execute("SELECT state FROM relay_publications").fetchone()[0]
            == "unknown"
        )
    await service.tick()
    flow.send.assert_awaited_once()
    await service.close()
