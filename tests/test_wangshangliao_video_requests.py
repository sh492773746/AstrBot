"""Offline group request and native media tests."""

import asyncio
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import (
    native_video,
    video_relay,
)
from astrbot.builtin_stars.wangshangliao_moderation import (
    video_relay_runtime as runtime,
)
from tests.test_wangshangliao_video_runtime import (
    flow as flow,
)
from tests.test_wangshangliao_video_runtime import (
    prepared as prepared,
)
from tests.test_wangshangliao_video_runtime import (
    worker as worker,
)


def test_legacy_source_and_scope():
    for enabled in (False, True):
        config = video_relay.saved_config(
            json.dumps(
                {
                    "cms_url": video_relay.TMZYZ_CMS_URL,
                    "category_id": 71,
                    "enabled": enabled,
                    "follow_group_id": "123",
                }
            )
        )
        assert config.trigger_enabled is enabled
        assert (
            not config.enabled and not config.follow_group_id and not config.category_id
        )
        assert video_relay.configured_sources(config) == [
            video_relay.SEX8ZY_CMS_URL,
            video_relay.XINGBAZY_CMS_URL,
        ]


@pytest.mark.asyncio
async def test_request_only(worker, monkeypatch):
    relay, flow, _ = worker
    relay._deliver_trigger = AsyncMock()
    monkeypatch.setattr(runtime, "is_managed_account", lambda _: False)
    group = "1459282"
    account = str(flow.adapter.account)
    service = relay.plugin.open_service
    service.tenants = {(account, group): {"active": True, "present": True}}
    service.retired_groups = service.suspended_groups = set()
    service.settings = service.membership_receiving = service.reconciling_groups = {}
    service.capacity_paused = False
    with video_relay.database(flow.path) as db:
        db.execute(
            "UPDATE relay_configs SET config=?",
            (
                video_relay.RelayConfig(
                    cms_url=video_relay.SEX8ZY_CMS_URL, trigger_enabled=True
                ).model_dump_json(),
            ),
        )
    monkeypatch.setattr(relay, "_room", lambda _: False)
    await relay.tick()
    await asyncio.gather(*relay.tasks.values())
    with video_relay.database(flow.path) as db:
        assert (
            db.execute("SELECT state FROM relay_schedules").fetchone()[0] == "stopped"
        )
    event = SimpleNamespace(
        platform=flow.adapter,
        is_private_chat=lambda: False,
        get_extra=lambda _: {},
        get_group_id=lambda: group,
        get_sender_id=lambda: "5",
        actor_identity=SimpleNamespace(account=account, claimed_uid="5"),
        message_str="今天不看片",
    )
    assert not await relay.trigger(event)
    event.message_str = " 看片 "
    assert await relay.trigger(event)
    event.message_str = "发片"
    assert await relay.trigger(event)
    await asyncio.sleep(0)
    relay._deliver_trigger.assert_awaited_once()
    await relay.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
async def test_trim_one_clip(tmp_path):
    mp4 = tmp_path / "fixture.mp4"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=green:s=160x120:d=5",
        "-c:v",
        "libx264",
        str(mp4),
    )
    assert await proc.wait() == 0
    output = await native_video.prepare_video(
        mp4.read_bytes(),
        tmp_path,
        max_bytes=1024 * 1024,
        allow_compression=True,
        split_oversize=True,
        skip_intro=2,
    )
    assert output.duration == 3


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
async def test_trim_and_split(tmp_path):
    mp4 = tmp_path / "fixture.mp4"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=s=640x360:r=24:d=18",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-preset",
        "ultrafast",
        str(mp4),
    )
    assert await proc.wait() == 0
    limit = 1024 * 1024
    with pytest.raises(native_video.wire.ProtocolError, match="video_size_limit"):
        await native_video.prepare_video(
            mp4.read_bytes(),
            tmp_path,
            max_bytes=limit,
            allow_compression=True,
            split_oversize=True,
            skip_intro=2,
        )
    parts = await native_video.prepare_video_segments(
        tmp_path, max_bytes=limit, min_free=1, skip_intro=2
    )
    assert len(parts) >= 2
    assert all(0 < part["size"] <= limit for part in parts)


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
async def test_wrapped_transport_segments(tmp_path, monkeypatch):
    from astrbot.builtin_stars.wangshangliao_moderation import (
        video_relay_delivery as delivery,
    )

    src = tmp_path / "neutral.ts"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=160x120:d=5",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=5",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        "-f",
        "mpegts",
        str(src),
    )
    assert await proc.wait() == 0
    raw = src.read_bytes()
    cut = len(raw) // 376 * 188
    playlist = b"#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXTINF:2.5,\na.ts\n#EXTINF:2.5,\nb.ts\n#EXT-X-ENDLIST\n"
    fetch = AsyncMock(
        side_effect=[playlist, b"x" * 848 + raw[:cut], b"y" * 848 + raw[cut:]]
    )
    monkeypatch.setattr(delivery, "_fetch", fetch)
    media = await delivery._hls_media(
        None, "https://media.example.com/playlist.m3u8", 1024**2, lambda: None
    )
    assert media == raw
    result = await native_video.prepare_video(
        media,
        tmp_path,
        max_bytes=1024**2,
        allow_compression=True,
        split_oversize=True,
        skip_intro=1,
    )
    assert result.data[4:8] == b"ftyp" and 3 <= result.duration <= 4
    assert not (tmp_path / "transport.ts").exists()
    with pytest.raises(native_video.wire.ProtocolError):
        native_video.transport_payload(raw[:-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_segment_order_and_cleanup(monkeypatch, fail):
    from astrbot.builtin_stars.wangshangliao_moderation import (
        video_relay_delivery as delivery,
    )

    active = peak = 0
    released = asyncio.Event()
    playlist = (
        "#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
        + "".join(f"#EXTINF:2,\n{i}.ts\n" for i in range(7))
        + "#EXT-X-ENDLIST\n"
    )
    blocks = [(b"G" + bytes([i]) * 187) * 4 for i in range(7)]

    async def fetch(http, url, limit, guard):
        nonlocal active, peak
        if url.endswith(".m3u8"):
            return playlist.encode()
        i = int(url.split("/")[-1].split(".")[0])
        active += 1
        peak = max(active, peak)
        try:
            if i in (1, 2):
                await asyncio.wait_for(released.wait(), 1)
            if i == 3:
                if fail:
                    raise delivery.ProtocolError("video_media_invalid")
                released.set()
            return blocks[i]
        finally:
            active -= 1

    monkeypatch.setattr(delivery, "_fetch", fetch)
    result = delivery._hls_media(
        None, "https://media.example.com/a.m3u8", 64 << 20, lambda: None
    )
    if fail:
        with pytest.raises(delivery.ProtocolError, match="video_media_invalid"):
            await result
    else:
        assert await result == b"".join(blocks)
    assert peak == 3 and active == 0


@pytest.mark.asyncio
async def test_prefetch_fifo_no_spontaneous_send(worker, monkeypatch):
    relay, flow, row = worker
    monkeypatch.setattr(runtime, "refresh_native_evidence", AsyncMock())
    calls = []

    async def deliver(*args, **kwargs):
        body = args[5]
        calls.append((body["operation"], body.get("token")))
        return {"token": str(len(calls)), "expires_at": runtime.time.time() + 300}

    monkeypatch.setattr(runtime, "delivery_control", deliver)
    for _ in range(6):
        await relay._deliver_trigger(flow.adapter, flow.path, row, prefetch=True)
    assert calls == [("preview_video", None)] * 5
    for _ in range(2):
        await relay._deliver_trigger(flow.adapter, flow.path, row)
    assert calls[5:] == [("send_video", "1"), ("send_video", "2")]
    await relay.close()


def test_cache_shared_limit(tmp_path, monkeypatch):
    root = tmp_path / "bots"
    path = root / "bot1" / "relay.sqlite3"
    path.parent.mkdir(parents=True)
    other = root / "bot2" / "video-relay-cache" / "job" / "movie.mp4"
    other.parent.mkdir(parents=True)
    monkeypatch.setattr(
        runtime.shutil, "disk_usage", lambda p: SimpleNamespace(free=40 * 1024**3)
    )
    monkeypatch.setattr(runtime, "CACHE_LIMIT", 4 * 1024**3 + 10)
    other.write_bytes(b"x" * 11)
    assert not runtime.VideoRelayRuntime._room(path)
    other.unlink()
    assert runtime.VideoRelayRuntime._room(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["hls", "mp4"])
async def test_slow_candidate_releases_download(monkeypatch, kind):
    from astrbot.builtin_stars.wangshangliao_moderation import (
        video_relay_delivery as delivery,
    )

    released = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    monkeypatch.setattr(delivery, "CANDIDATE_DOWNLOAD_SECONDS", 0.01)
    monkeypatch.setattr(delivery, "_hls_media" if kind == "hls" else "_fetch", slow)
    item = SimpleNamespace(media_kind=kind, media_url="https://example.org/a.mp4")
    with pytest.raises(delivery.ProtocolError, match="video_download_timeout"):
        await delivery._download_candidate(None, item, 100, lambda: None, True)
    assert released.is_set()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0):
            await delivery._download_candidate(None, item, 100, lambda: None, True)


def test_refill_order_prioritizes_empty_then_recent_requests():
    priority = runtime.VideoRelayRuntime._refill_priority
    assert priority(0, 990, 999, 1000) < priority(0, None, 0, 1000)
    assert priority(0, None, 0, 1000) < priority(1, 990, 999, 1000)
    assert priority(1, 990, 999, 1000) < priority(1, None, 0, 1000)
    assert priority(1, 500, 999, 1000) > priority(1, None, 0, 1000)


@pytest.mark.asyncio
async def test_refill_failure_backoff_resets_on_success(worker, monkeypatch):
    relay, flow, row = worker
    monkeypatch.setattr(relay, "_room", lambda _: True)
    monkeypatch.setattr(
        relay, "_deliver_trigger", AsyncMock(side_effect=[False, False, True])
    )
    await relay._refill(flow.adapter, flow.path, row)
    first = max(relay.retry_after.values())
    await relay._refill(flow.adapter, flow.path, row)
    assert max(relay.retry_after.values()) >= first + 14
    await relay._refill(flow.adapter, flow.path, row)
    assert not relay.refill_failures
    await relay.close()


@pytest.mark.asyncio
async def test_refill_skips_bad_sibling_and_schedules_healthy_group(
    worker, monkeypatch
):
    relay, flow, _ = worker
    adapter = flow.adapter
    account = str(adapter.account)
    monkeypatch.setitem(adapter.config, "enabled_groups", ["1000000", "1459282"])
    monkeypatch.setattr(adapter, "connection_state", "online", raising=False)
    relay.active = True
    good = video_relay.RelayConfig(
        cms_url=video_relay.SEX8ZY_CMS_URL, trigger_enabled=True
    ).model_dump_json()
    with video_relay.database(flow.path) as db:
        for group, config in [("1000000", "{}"), ("1459282", good)]:
            db.execute(
                "INSERT OR REPLACE INTO relay_configs VALUES(?,?,?,?,?,?)",
                (account, group, 1, config, 0, "admin"),
            )
    original = runtime.saved_config

    def parse(raw):
        if raw == "{}":
            raise ValueError("invalid")
        return original(raw)

    monkeypatch.setattr(runtime, "saved_config", parse)
    refill = AsyncMock()
    monkeypatch.setattr(relay, "_refill", refill)
    await relay._schedule_refill(adapter, flow.path)
    await asyncio.gather(*relay.tasks.values())
    assert refill.await_args.args[2]["group_id"] == "1459282"
    await relay.close()


@pytest.mark.asyncio
async def test_refill_exception_releases_slot(worker, monkeypatch):
    relay, flow, row = worker
    relay.active = True
    monkeypatch.setattr(relay, "_room", lambda _: True)
    deliver = AsyncMock(side_effect=[ValueError("fixture"), True])
    monkeypatch.setattr(relay, "_deliver_trigger", deliver)
    await relay._refill(flow.adapter, flow.path, row)
    assert list(relay.refill_failures.values()) == [1]
    assert not relay.prepare_lock.locked()
    await relay._refill(flow.adapter, flow.path, {**dict(row), "group_id": "1000000"})
    assert deliver.await_count == 2
    assert len(relay.refill_failures) == 1
    await relay.close()
