"""Offline compression contracts using synthetic media and bounded tool doubles."""

import asyncio
import hashlib
import io
import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from astrbot.builtin_stars.wangshangliao_moderation import native_video as video
from astrbot.core.platform.sources.wangshangliao import wire

CAP = 512 * 1024
MP4_HEADER = b"\x00\x00\x00\x18ftypisom"


def _mp4_bytes(size):
    """Build bounded fake MP4 bytes for tests that replace all media tools.

    Args:
        size: Exact fixture byte count.

    Returns:
        Bytes with the input validator's MP4 marker when size permits.
    """
    return (MP4_HEADER + b"\x00" * max(0, size - len(MP4_HEADER)))[:size]


@pytest.fixture
def media_tools(monkeypatch):
    """Replace local tools while retaining real file-size checks and async flow.

    Args:
        monkeypatch: Test-scoped replacement of tool discovery and execution.

    Returns:
        Mutable tool results, commands and compression synchronization events.
    """
    source_metadata = {
        "format": {"duration": "12.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv420p",
                "width": 1280,
                "height": 720,
                "avg_frame_rate": "60/1",
                "r_frame_rate": "60/1",
            },
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }
    output_metadata = json.loads(json.dumps(source_metadata))
    output_metadata["streams"][0].update(
        width=640, height=360, avg_frame_rate="30/1", r_frame_rate="30/1"
    )
    thumbnail = io.BytesIO()
    Image.new("RGB", (320, 180), "#298868").save(thumbnail, "JPEG")
    state = SimpleNamespace(
        source_metadata=source_metadata,
        output_metadata=output_metadata,
        remux_size=CAP // 2,
        compressed_size=CAP // 2,
        compressions=[],
        remuxes=[],
        probes=[],
        compressed_paths=set(),
        block=False,
        started=asyncio.Event(),
        release=asyncio.Event(),
        compression_failure=None,
    )

    async def run(*arguments, timeout=30):
        arguments = tuple(map(str, arguments))
        target = Path(arguments[-1])
        if Path(arguments[0]).name == "ffprobe":
            state.probes.append(target)
            metadata = (
                state.output_metadata
                if target in state.compressed_paths
                else state.source_metadata
            )
            return json.dumps(metadata).encode()
        if target.suffix in {".jpg", ".jpeg"}:
            target.write_bytes(thumbnail.getvalue())
            return b""
        if "libx264" in arguments:
            state.compressions.append((arguments, timeout))
            state.started.set()
            if state.block:
                target.write_bytes(MP4_HEADER)
                await state.release.wait()
            if state.compression_failure is not None:
                target.write_bytes(MP4_HEADER)
                raise state.compression_failure
            state.compressed_paths.add(target)
            target.write_bytes(_mp4_bytes(state.compressed_size))
        else:
            state.remuxes.append(arguments)
            with target.open("wb") as stream:
                stream.write(MP4_HEADER[: state.remux_size])
                stream.truncate(state.remux_size)
        return b""

    state.process = AsyncMock(side_effect=run)
    monkeypatch.setattr(video.shutil, "which", lambda tool: f"/offline/{tool}")
    monkeypatch.setattr(video, "_media_process", state.process)
    return state


def _probe_media(path):
    """Read actual local media metadata without resolving network protocols.

    Args:
        path: Synthetic media file to inspect.

    Returns:
        FFprobe's decoded stream and format metadata.
    """
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return json.loads(result.stdout)


@pytest.fixture(
    scope="module",
    params=[(960, 540, 60), (540, 960, 60), (960, 540, 15)],
    ids=["landscape", "portrait", "low-frame-rate"],
)
def neutral_mp4(request, tmp_path_factory):
    """Generate moving technical test patterns with synthetic AAC audio.

    Args:
        request: Landscape or portrait source dimensions.
        tmp_path_factory: Isolated module-owned temporary storage.

    Returns:
        Synthetic MP4 bytes and their independently probed metadata.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Optional FFmpeg executables are not installed")
    width, height, frame_rate = request.param
    source = tmp_path_factory.mktemp("neutral-compression") / "pattern.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={frame_rate}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "3",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return source.read_bytes(), _probe_media(source)


def test_compression_has_bounded_source_and_timeout_constants():
    assert video.VIDEO_SOURCE_LIMIT == 256 * 1024 * 1024
    assert video.COMPRESSION_TIMEOUT == 300


@pytest.mark.asyncio
@pytest.mark.parametrize("b_frames", [0, 2])
async def test_copy_split_fills_first_part_and_preserves_every_packet(
    tmp_path, monkeypatch, b_frames
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Optional FFmpeg executables are not installed")
    original = tmp_path / "original.mp4"
    await video._media_process(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=160x90:rate=20",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000",
        "-t",
        "10",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-threads",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "20",
        "-bf",
        str(b_frames),
        "-sc_threshold",
        "0",
        "-b:v",
        "400k",
        "-minrate",
        "400k",
        "-maxrate",
        "400k",
        "-bufsize",
        "400k",
        "-x264-params",
        "nal-hrd=cbr",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        str(original),
    )

    async def packet_hashes(path, stream):
        raw = await video._media_process(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            stream,
            "-show_packets",
            "-show_data_hash",
            "SHA256",
            "-show_entries",
            "packet=data_hash",
            "-of",
            "json",
            str(path),
            output_limit=131072,
        )
        return [packet["data_hash"] for packet in json.loads(raw)["packets"]]

    data = original.read_bytes()
    cap = int(len(data) * 0.56)
    (tmp_path / "source.mp4").write_bytes(data)
    encode = AsyncMock(side_effect=AssertionError("original-quality copy must fit"))
    monkeypatch.setattr(video, "_transcode_video", encode)
    parts = await video.prepare_video_segments(tmp_path, max_bytes=cap, min_free=0)
    assert len(parts) == 2
    assert all(0 < part["size"] <= cap for part in parts)
    assert parts[0]["size"] >= cap * 0.83
    assert parts[0]["duration"] >= parts[1]["duration"]
    for stream in ("v:0", "a:0"):
        hashes = []
        for index in range(len(parts)):
            hashes.extend(
                await packet_hashes(tmp_path / f"part-{index}" / "video.mp4", stream)
            )
        assert hashes == await packet_hashes(original, stream)
    encode.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversize_relay_skips_whole_video_compression(tmp_path, media_tools):
    with pytest.raises(wire.ProtocolError, match="^video_size_limit$"):
        await video.prepare_video(
            _mp4_bytes(CAP + 1),
            tmp_path,
            max_bytes=CAP,
            allow_compression=True,
            split_oversize=True,
        )
    assert not media_tools.compressions
    assert (tmp_path / "source.mp4").stat().st_size == CAP + 1


@pytest.mark.asyncio
async def test_real_split_preserves_the_whole_synthetic_video(neutral_mp4, tmp_path):
    data, original = neutral_mp4
    cap = 40 * 1024
    (tmp_path / "source.mp4").write_bytes(data)
    parts = await video.prepare_video_segments(tmp_path, max_bytes=cap, min_free=0)
    assert len(parts) == 2
    durations = []
    for index, part in enumerate(parts):
        directory = tmp_path / f"part-{index}"
        path = directory / "video.mp4"
        assert path.stat().st_size == part["size"] <= cap
        assert (directory / "cover.jpg").stat().st_size > 0
        metadata = _probe_media(path)
        assert [stream["codec_name"] for stream in metadata["streams"]] == [
            "h264",
            "aac",
        ]
        durations.append(float(metadata["format"]["duration"]))
        await video._media_process(
            "ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"
        )
    assert sum(durations) == pytest.approx(
        float(original["format"]["duration"]), abs=0.20
    )
    assert sorted(p.name for p in tmp_path.iterdir()) == ["part-0", "part-1"]


@pytest.mark.asyncio
async def test_real_compression_fits_cap_without_truncating_or_stale_dimensions(
    tmp_path, neutral_mp4
):
    data, source_metadata = neutral_mp4
    cap = 192 * 1024
    assert len(data) > cap
    prepared = await video.prepare_video(
        data, tmp_path, max_bytes=cap, allow_compression=True
    )
    output = tmp_path / "independent-check.mp4"
    output.write_bytes(prepared.data)
    metadata = await asyncio.to_thread(_probe_media, output)
    picture = next(row for row in metadata["streams"] if row["codec_type"] == "video")
    audio = next(row for row in metadata["streams"] if row["codec_type"] == "audio")
    source_duration = float(source_metadata["format"]["duration"])
    output_duration = float(metadata["format"]["duration"])
    source_picture = next(
        row for row in source_metadata["streams"] if row["codec_type"] == "video"
    )
    assert 0 < len(prepared.data) <= cap
    assert prepared.data[4:8] == b"ftyp"
    assert picture["codec_name"] == "h264" and audio["codec_name"] == "aac"
    assert max(picture["width"], picture["height"]) <= 640
    assert float(Fraction(picture["avg_frame_rate"])) <= min(
        30, float(Fraction(source_picture["avg_frame_rate"]))
    )
    assert (prepared.width, prepared.height) == (
        picture["width"],
        picture["height"],
    )
    assert prepared.width % 2 == 0 and prepared.height % 2 == 0
    assert abs(output_duration - source_duration) <= max(1, source_duration * 0.005)
    assert output_duration == pytest.approx(source_duration, abs=0.1)
    assert prepared.duration == int(output_duration)
    assert prepared.digest == hashlib.sha256(prepared.data).hexdigest()
    with Image.open(io.BytesIO(prepared.thumbnail)) as image:
        assert image.format == "JPEG" and max(image.size) <= 320
        image.verify()
    assert not (tmp_path / "source.mp4").exists()


@pytest.mark.asyncio
async def test_real_already_small_source_is_not_transcoded(
    tmp_path, neutral_mp4, monkeypatch
):
    data, metadata = neutral_mp4
    process = AsyncMock(wraps=video._media_process)
    monkeypatch.setattr(video, "_media_process", process)
    prepared = await video.prepare_video(
        data, tmp_path, max_bytes=len(data) + 65536, allow_compression=True
    )
    source_picture = next(
        row for row in metadata["streams"] if row["codec_type"] == "video"
    )
    assert (prepared.width, prepared.height) == (
        source_picture["width"],
        source_picture["height"],
    )
    assert max(prepared.width, prepared.height) > 640
    assert all("libx264" not in call.args for call in process.await_args_list)
    assert any(
        "-c" in call.args and "copy" in call.args for call in process.await_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_false", [False, True], ids=["default", "opt-out"])
async def test_compression_is_opt_in_and_old_input_cap_is_preserved(
    tmp_path, media_tools, explicit_false
):
    options = {"allow_compression": False} if explicit_false else {}
    with pytest.raises(wire.ProtocolError):
        await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, **options
        )
    media_tools.process.assert_not_awaited()
    assert not tuple(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_opt_in_still_rejects_source_above_source_limit_before_tools(
    tmp_path, media_tools, monkeypatch
):
    monkeypatch.setattr(video, "VIDEO_SOURCE_LIMIT", 2 * CAP)
    with pytest.raises(wire.ProtocolError):
        await video.prepare_video(
            _mp4_bytes(2 * CAP + 1),
            tmp_path,
            max_bytes=CAP,
            allow_compression=True,
        )
    media_tools.process.assert_not_awaited()
    assert not tuple(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_exact_source_bound_is_accepted_and_compressed(
    tmp_path, media_tools, monkeypatch
):
    monkeypatch.setattr(video, "VIDEO_SOURCE_LIMIT", 2 * CAP)
    prepared = await video.prepare_video(
        _mp4_bytes(2 * CAP), tmp_path, max_bytes=CAP, allow_compression=True
    )
    assert 0 < len(prepared.data) <= CAP
    assert len(media_tools.compressions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remux_size", [CAP, CAP + 1], ids=["fits", "oversize"])
async def test_small_source_only_compresses_if_remux_exceeds_cap(
    tmp_path, media_tools, remux_size
):
    media_tools.remux_size = remux_size
    prepared = await video.prepare_video(
        _mp4_bytes(CAP - 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    assert len(media_tools.remuxes) == 1
    assert len(media_tools.compressions) == int(remux_size > CAP)
    assert len(prepared.data) <= CAP


@pytest.mark.asyncio
async def test_oversize_remux_without_opt_in_is_rejected(tmp_path, media_tools):
    media_tools.remux_size = CAP + 1
    with pytest.raises(wire.ProtocolError):
        await video.prepare_video(_mp4_bytes(CAP - 1), tmp_path, max_bytes=CAP)
    assert not media_tools.compressions


@pytest.mark.asyncio
async def test_compression_command_has_budget_thread_and_no_truncation(
    tmp_path, media_tools
):
    await video.prepare_video(
        _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    assert len(media_tools.compressions) == 1
    arguments, timeout = media_tools.compressions[0]
    assert timeout == video.COMPRESSION_TIMEOUT
    assert arguments[arguments.index("-c:v") + 1] == "libx264"
    assert arguments[arguments.index("-c:a") + 1] == "aac"
    assert arguments[arguments.index("-preset") + 1] == "ultrafast"
    filters = arguments[arguments.index("-vf") + 1]
    assert filters.startswith("fps=fps='min(source_fps,30)',scale=")
    assert (
        arguments[arguments.index("-bufsize") + 1]
        == arguments[arguments.index("-maxrate") + 1]
    )
    assert arguments[arguments.index("-x264-params") + 1] == "vbv-init=0.5"
    thread_values = [
        arguments[index + 1]
        for index, value in enumerate(arguments)
        if value in {"-threads", "-threads:v", "-filter_threads"}
    ]
    assert thread_values and set(thread_values) == {"1"}
    assert not {"-t", "-to", "-fs", "-shortest"}.intersection(arguments)
    bitrates = []
    for option in ("-b:v", "-b:a"):
        value = arguments[arguments.index(option) + 1].lower()
        multiplier = 1000 if value.endswith("k") else 1
        bitrates.append(float(value.removesuffix("k")) * multiplier)
    duration = float(media_tools.source_metadata["format"]["duration"])
    assert 0.80 <= sum(bitrates) * duration / (8 * CAP) <= 0.95
    assert arguments[arguments.index("-protocol_whitelist") + 1] == "file"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size", [0, CAP, CAP + 1], ids=["empty", "exact-cap", "over-cap"]
)
async def test_compressed_output_size_is_measured_not_assumed(
    tmp_path, media_tools, size
):
    media_tools.compressed_size = size
    if size == CAP:
        prepared = await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
        )
        assert len(prepared.data) == CAP
    else:
        with pytest.raises(wire.ProtocolError):
            await video.prepare_video(
                _mp4_bytes(CAP + 1),
                tmp_path,
                max_bytes=CAP,
                allow_compression=True,
            )


@pytest.mark.asyncio
async def test_compressed_output_is_probed_and_supplies_returned_dimensions(
    tmp_path, media_tools
):
    media_tools.output_metadata["streams"][0].update(width=360, height=640)
    prepared = await video.prepare_video(
        _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    assert (prepared.width, prepared.height) == (360, 640)
    assert media_tools.compressed_paths.intersection(media_tools.probes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_duration,output_duration,accepted",
    [
        (12, 11.1, True),
        (12, 10.9, False),
        (1200, 1194.1, True),
        (1200, 1193.9, False),
    ],
    ids=["within-one-second", "truncated", "within-half-percent", "duration-drift"],
)
async def test_output_duration_tolerance_is_checked_after_compression(
    tmp_path, media_tools, source_duration, output_duration, accepted
):
    media_tools.source_metadata["format"]["duration"] = str(source_duration)
    media_tools.output_metadata["format"]["duration"] = str(output_duration)
    cap = 32 * 1024 * 1024 if source_duration > 200 else CAP
    media_tools.remux_size = cap + 1
    if accepted:
        prepared = await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=cap, allow_compression=True
        )
        assert 0 < len(prepared.data) <= cap
    else:
        with pytest.raises(wire.ProtocolError):
            await video.prepare_video(
                _mp4_bytes(CAP + 1),
                tmp_path,
                max_bytes=cap,
                allow_compression=True,
            )
    assert len(media_tools.compressions) == 1
    assert media_tools.compressed_paths.intersection(media_tools.probes)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream,codec", [(0, "hevc"), (0, "vp9"), (1, "opus")])
async def test_opt_in_does_not_accept_previously_unsupported_source_codecs(
    tmp_path, media_tools, stream, codec
):
    media_tools.source_metadata["streams"][stream]["codec_name"] = codec
    with pytest.raises(wire.ProtocolError, match="video_format_unsupported"):
        await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
        )
    assert not media_tools.compressions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"codec_name": "hevc"},
        {"width": 1280, "height": 720},
    ],
    ids=["wrong-codec", "not-downscaled"],
)
async def test_invalid_actual_compressed_stream_is_rejected(
    tmp_path, media_tools, change
):
    media_tools.output_metadata["streams"][0].update(change)
    with pytest.raises(wire.ProtocolError):
        await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
        )
    assert media_tools.compressed_paths.intersection(media_tools.probes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_audio,output_audio,accepted",
    [(False, False, True), (True, False, False), (False, True, False)],
    ids=["silent-source", "audio-dropped", "audio-invented"],
)
async def test_compression_preserves_audio_presence(
    tmp_path, media_tools, source_audio, output_audio, accepted
):
    if not source_audio:
        media_tools.source_metadata["streams"].pop()
    if not output_audio:
        media_tools.output_metadata["streams"].pop()
    if accepted:
        prepared = await video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
        )
        assert 0 < len(prepared.data) <= CAP
    else:
        with pytest.raises(wire.ProtocolError):
            await video.prepare_video(
                _mp4_bytes(CAP + 1),
                tmp_path,
                max_bytes=CAP,
                allow_compression=True,
            )
    assert media_tools.compressed_paths.intersection(media_tools.probes)


@pytest.mark.asyncio
async def test_one_process_gate_rejects_overlap_and_is_released_on_cancellation(
    tmp_path, media_tools
):
    directories = [
        tmp_path / name for name in ("first", "overlap", "after-cancel", "small")
    ]
    for directory in directories:
        directory.mkdir()
    media_tools.block = True
    task = asyncio.create_task(
        video.prepare_video(
            _mp4_bytes(CAP + 1),
            directories[0],
            max_bytes=CAP,
            allow_compression=True,
        )
    )
    try:
        await asyncio.wait_for(media_tools.started.wait(), timeout=2)
        with pytest.raises(wire.ProtocolError, match="video_compression_busy"):
            await asyncio.wait_for(
                video.prepare_video(
                    _mp4_bytes(CAP + 1),
                    directories[1],
                    max_bytes=CAP,
                    allow_compression=True,
                ),
                timeout=2,
            )
        assert len(media_tools.compressions) == 1
        small = await video.prepare_video(
            _mp4_bytes(CAP - 1),
            directories[3],
            max_bytes=CAP,
            allow_compression=True,
        )
        assert len(small.data) <= CAP
        assert len(media_tools.compressions) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not Path(media_tools.compressions[0][0][-1]).exists()
        media_tools.block = False
        prepared = await video.prepare_video(
            _mp4_bytes(CAP + 1),
            directories[2],
            max_bytes=CAP,
            allow_compression=True,
        )
        assert len(prepared.data) <= CAP
        assert len(media_tools.compressions) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,expected",
    [
        ("video_tool_unavailable_or_timeout", "video_compression_timeout"),
        ("video_media_invalid", "video_media_invalid"),
    ],
    ids=["timeout", "tool-failure"],
)
async def test_compression_failure_has_stable_error_and_releases_gate(
    tmp_path, media_tools, reason, expected
):
    failed, retry = tmp_path / "failed", tmp_path / "retry"
    failed.mkdir()
    retry.mkdir()
    media_tools.compression_failure = wire.ProtocolError(reason)
    with pytest.raises(wire.ProtocolError, match=expected):
        await video.prepare_video(
            _mp4_bytes(CAP + 1), failed, max_bytes=CAP, allow_compression=True
        )
    assert not Path(media_tools.compressions[0][0][-1]).exists()
    media_tools.compression_failure = None
    prepared = await video.prepare_video(
        _mp4_bytes(CAP + 1), retry, max_bytes=CAP, allow_compression=True
    )
    assert len(prepared.data) <= CAP
    assert len(media_tools.compressions) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
async def test_media_process_timeout_or_cancellation_kills_and_waits_for_child(
    monkeypatch, cancel
):
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def read(_size):
        started.set()
        await blocked.wait()
        return b""

    child = SimpleNamespace(
        stdout=SimpleNamespace(read=AsyncMock(side_effect=read)),
        returncode=None,
        kill=Mock(),
        wait=AsyncMock(return_value=-9),
    )
    monkeypatch.setattr(
        video.asyncio, "create_subprocess_exec", AsyncMock(return_value=child)
    )
    task = asyncio.create_task(
        video._media_process("offline-ffmpeg", timeout=180 if cancel else 0.01)
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(
                wire.ProtocolError, match="video_tool_unavailable_or_timeout"
            ):
                await asyncio.wait_for(task, timeout=2)
        child.kill.assert_called_once()
        child.wait.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
