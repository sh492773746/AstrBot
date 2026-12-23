"""Compression source allowances must not widen delivery or retry authority."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import video_relay
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_delivery as delivery,
)
from astrbot.core.platform.sources.wangshangliao.wire import ProtocolError
from tests.test_wangshangliao_native_guide_upload import Response, Session
from tests.test_wangshangliao_native_video import prepared as prepared
from tests.test_wangshangliao_video_delivery import call
from tests.test_wangshangliao_video_delivery import flow as flow
from tests.test_wangshangliao_video_manifest_limits import MANIFEST, RECORDS, _playlist
from tests.test_wangshangliao_video_runtime import run_claimed_delivery
from tests.test_wangshangliao_video_runtime import worker as worker


@pytest.mark.asyncio
async def test_compression_downloads_above_final_limit_but_keeps_exact_ranges(
    monkeypatch,
):
    data = b"\x00\x00\x00\x0cftyp" + b"n" * (1024 * 1024)
    first, second = Response(data[:12], status=206), Response(data[12:], status=206)
    first.headers = {"Content-Range": f"bytes 0-11/{len(data)}"}
    second.headers = {"Content-Range": f"bytes 12-{len(data) - 1}/{len(data)}"}
    session = Session(
        [
            Response(json.dumps({"code": 1, "list": RECORDS[:1]}).encode()),
            first,
            second,
        ]
    )
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery,
        "_tmzyz_playlist",
        AsyncMock(return_value=(_playlist(len(data)), MANIFEST)),
    )
    validate = AsyncMock()
    item, result = await delivery.fetch_cms_video(
        video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL, max_video_mb=1),
        set(),
        Mock(),
        vod_id=11,
        allow_compression=True,
        validate_candidate=validate,
    )
    assert item.vod_id == 11 and result == data
    validate.assert_awaited_once_with(data)
    assert len(session.calls) == 3


@pytest.mark.asyncio
async def test_compression_still_rejects_source_cap_before_downloading(monkeypatch):
    session = Session([Response(json.dumps({"code": 1, "list": RECORDS[:1]}).encode())])
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(
        delivery,
        "_tmzyz_playlist",
        AsyncMock(return_value=(_playlist(delivery.VIDEO_SOURCE_LIMIT + 1), MANIFEST)),
    )
    rejected = AsyncMock()
    with pytest.raises(ProtocolError, match="^video_source_size_limit$"):
        await delivery.fetch_cms_video(
            video_relay.RelayConfig(cms_url=video_relay.TMZYZ_CMS_URL),
            set(),
            Mock(),
            vod_id=11,
            allow_compression=True,
            reject_candidate=rejected,
        )
    rejected.assert_awaited_once_with(11, "video_source_size_limit")
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_only_obsolete_size_cooldown_is_revisited_not_publications(flow):
    now = time.time()
    with video_relay.database(flow.path) as db:
        source = video_relay.saved_config(
            db.execute("SELECT config FROM relay_configs").fetchone()[0]
        ).cms_url
        for source_id, error in (
            (11, "video_size_limit"),
            (12, "video_source_size_limit"),
            (13, "video_compression_size_limit"),
            (14, "video_duration_limit"),
        ):
            db.execute(
                "INSERT INTO relay_candidate_failures VALUES(?,?,?,?,?,?,?,?)",
                ("43506527", "1459282", source, 1, source_id, error, now + 3600, now),
            )
        for source_id, state in ((15, "unknown"), (16, "accepted"), (11, "unknown")):
            db.execute(
                "INSERT INTO relay_publications VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "43506527",
                    "1459282",
                    source,
                    source_id,
                    str(source_id) * 32,
                    "old",
                    state,
                    now,
                    now,
                ),
            )
        before = list(db.execute("SELECT * FROM relay_publications"))
    await call(flow)
    skipped = flow.fetch.await_args.args[1]
    assert {11, 12, 13, 14, 15, 16} <= skipped
    assert flow.fetch.await_args.kwargs["allow_compression"] is True
    with video_relay.database(flow.path) as db:
        assert [
            tuple(row) for row in db.execute("SELECT * FROM relay_publications")
        ] == [tuple(row) for row in before]
        assert (
            db.execute("SELECT count(*) FROM relay_candidate_failures").fetchone()[0]
            == 4
        )


@pytest.mark.asyncio
async def test_old_size_failure_without_publication_is_eligible(flow):
    now = time.time()
    with video_relay.database(flow.path) as db:
        source = video_relay.saved_config(
            db.execute("SELECT config FROM relay_configs").fetchone()[0]
        ).cms_url
        db.execute(
            "INSERT INTO relay_candidate_failures VALUES(?,?,?,?,?,?,?,?)",
            (
                "43506527",
                "1459282",
                source,
                1,
                11,
                "video_size_limit",
                now + 3600,
                now,
            ),
        )
    await call(flow)
    assert 11 not in flow.fetch.await_args.args[1]


@pytest.mark.asyncio
async def test_compression_completion_rechecks_authority_before_upload(
    flow, prepared, monkeypatch
):
    original = delivery.prepare_video

    async def prepare(*args, **kwargs):
        result = await original(*args, **kwargs)
        with video_relay.database(flow.path) as db:
            db.execute("UPDATE relay_configs SET version=2")
        return result

    async def fetch(*args, **kwargs):
        await kwargs["validate_candidate"](prepared.data)
        return SimpleNamespace(vod_id=123, title="neutral"), prepared.data

    monkeypatch.setattr(delivery, "prepare_video", prepare)
    flow.fetch.side_effect = fetch
    from astrbot.dashboard.responses import ApiError

    with pytest.raises(ApiError) as caught:
        await call(flow)
    assert caught.value.data["code"] == "video_configuration_changed"
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    assert not list((flow.path.parent / "video-relay-cache").iterdir())


@pytest.mark.asyncio
async def test_compression_timeout_cools_only_failed_candidate_and_keeps_dedup(
    flow, prepared
):
    async def candidates(*args, **kwargs):
        if 99 not in args[1]:
            await kwargs["reject_candidate"](99, "video_compression_timeout")
        await kwargs["validate_candidate"](prepared.data)
        return SimpleNamespace(vod_id=123, title="neutral"), prepared.data

    flow.fetch.side_effect = candidates
    preview = await call(flow)
    with video_relay.database(flow.path) as db:
        row = db.execute("SELECT * FROM relay_candidate_failures").fetchone()
        assert row["source_id"] == 99
        assert row["error"] == "video_compression_timeout"
        assert time.time() + 890 < row["retry_at"] < time.time() + 910
        assert not db.execute("SELECT 1 FROM relay_publications").fetchone()
    await call(flow, "cancel_video", token=preview["token"])
    await call(flow)
    assert 99 in flow.fetch.await_args.args[1]
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "video_compression_busy",
        "video_compression_timeout",
        "video_source_size_limit",
        "video_compression_size_limit",
        "video_compression_invalid",
    ],
)
async def test_preupload_compression_failure_waits_without_publication(worker, reason):
    service, flow, _ = worker
    flow.fetch.side_effect = ProtocolError(reason)
    await run_claimed_delivery(worker)
    with video_relay.database(flow.path) as db:
        row = db.execute("SELECT state,error,next_at FROM relay_schedules").fetchone()
        assert row["state"] == "scheduled" and row["error"] == reason
        delay = (
            1200
            if reason in {"video_compression_busy", "video_compression_invalid"}
            else 60
        )
        assert time.time() + delay - 10 < row["next_at"] <= time.time() + delay
        assert not db.execute("SELECT 1 FROM relay_publications").fetchone()
        assert (
            db.execute("SELECT cleanup_state FROM relay_video_jobs").fetchone()[0]
            == "deleted"
        )
    flow.upload.assert_not_awaited()
    flow.send.assert_not_awaited()
    await service.close()
