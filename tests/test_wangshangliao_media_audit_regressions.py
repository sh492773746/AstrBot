"""Bounded animation inspection and exact unchecked coverage, entirely offline."""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import GifImagePlugin, Image, ImageDraw, ImageFont, features

from astrbot.builtin_stars.wangshangliao_moderation import (
    media_moderation,
    media_worker,
)
from astrbot.core.platform.sources.wangshangliao.group_scope import scoped
from tests.test_wangshangliao_flood import fresh_bot, ingest
from tests.test_wangshangliao_media_moderation import WORKER, configure, worker_env

bot = fresh_bot


def animation(frames, format="GIF"):
    """Encode synthetic frames without any files or network.

    Args:
        frames: Owned test frames to serialize.
        format: Supported Pillow animation format.

    Returns:
        Encoded test image bytes.
    """
    with io.BytesIO() as buffer:
        frames[0].save(
            buffer,
            format,
            save_all=True,
            append_images=frames[1:],
            duration=100,
            loop=0,
            lossless=True,
        )
        return buffer.getvalue()


def run_worker(data, *, dimensions=("0", "0"), qr=False, digits=False):
    """Run the real killable recognizer against in-memory test bytes.

    Args:
        data: Generated image bytes, never a remote image.
        dimensions: Native metadata, including zero placeholders.
        qr: Enable local QR decoding.
        digits: Enable local numeric OCR.

    Returns:
        Process exit code and decoded boolean or error-only result.
    """
    pytest.importorskip("cv2")
    result = subprocess.run(
        [
            sys.executable,
            str(WORKER),
            *dimensions,
            str(int(qr)),
            str(int(digits)),
        ],
        env=worker_env(),
        input=data,
        capture_output=True,
        timeout=12,
    )
    assert not result.stderr
    return result.returncode, json.loads(result.stdout)


@pytest.mark.parametrize("format", ["GIF", "PNG", "WEBP"])
@pytest.mark.parametrize("kind", ["digits", "qr"])
def test_real_later_animation_frame_matches_without_disclosing_content(format, kind):
    cv2 = pytest.importorskip("cv2")
    if format == "WEBP" and not features.check("webp"):
        pytest.skip("Optional animated WebP codec is unavailable")
    if kind == "digits" and not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract runtime is unavailable")
    if kind == "qr":
        code = cv2.QRCodeEncoder_create().encode("neutral-animation-test")
        code = cv2.copyMakeBorder(code, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
        code = cv2.resize(code, (400, 400), interpolation=cv2.INTER_NEAREST)
        last = Image.fromarray(code).convert("RGB")
    else:
        last = Image.new("RGB", (600, 180), "white")
        ImageDraw.Draw(last).text(
            (30, 40),
            "123456",
            font=ImageFont.truetype("DejaVuSans.ttf", 56),
            fill="black",
        )
    with last, Image.new("RGB", last.size, "white") as first:
        data = animation([first, last], format)
    code, result = run_worker(data, qr=kind == "qr", digits=kind == "digits")
    assert code == 0
    assert result == {"qr": kind == "qr", "digits": kind == "digits"}
    assert "neutral" not in json.dumps(result) and "123456" not in json.dumps(result)


def test_animation_never_counts_or_decodes_unbounded_frames(monkeypatch):
    frames = [Image.new("RGB", (40, 40), (number, 20, 30)) for number in range(100)]
    try:
        data = animation(frames)
    finally:
        for frame in frames:
            frame.close()
    decoded = []
    transpose = media_worker.ImageOps.exif_transpose

    def sample(image):
        decoded.append(image.tell())
        return transpose(image)

    def forbidden(_):
        raise AssertionError("Frame counting scans the entire GIF")

    monkeypatch.setattr(media_worker.ImageOps, "exif_transpose", sample)
    monkeypatch.setattr(GifImagePlugin.GifImageFile, "n_frames", property(forbidden))
    sampled, complete = media_worker._sample_frames(data, 0, 0, time.monotonic() + 6)
    try:
        assert decoded == list(range(media_worker.MAX_DECODED_FRAMES))
        assert len(sampled) == media_worker.MAX_SAMPLED_FRAMES
        assert sampled[0].getpixel((0, 0))[0] == 0
        assert sampled[-1].getpixel((0, 0))[0] == 11
        assert complete is False
    finally:
        for frame in sampled:
            frame.close()


def test_decoded_pixel_budget_stops_before_loading_the_next_frame(monkeypatch):
    first = Image.new("RGB", (40, 40), "white")
    second = Image.new("RGB", first.size, "black")
    with first, second:
        data = animation([first, second])
    monkeypatch.setattr(media_worker, "MAX_DECODED_PIXELS", 40 * 40)
    decoded = []
    transpose = media_worker.ImageOps.exif_transpose

    def sample(image):
        decoded.append(image.tell())
        return transpose(image)

    monkeypatch.setattr(media_worker.ImageOps, "exif_transpose", sample)
    frames, complete = media_worker._sample_frames(data, 0, 0, time.monotonic() + 6)
    try:
        assert decoded == [0]
        assert len(frames) == 1
        assert complete is False
    finally:
        for frame in frames:
            frame.close()


def test_unsampled_changed_frames_are_explicitly_unchecked_not_clear():
    frames = [Image.new("RGB", (40, 40), (number, 20, 30)) for number in range(4)]
    try:
        data = animation(frames)
    finally:
        for frame in frames:
            frame.close()
    code, result = run_worker(data)
    assert code == 1
    assert result == {"error": "media_image_animation_partial"}


@pytest.mark.parametrize("dimensions", [("0", "0"), ("0", "80"), ("160", "0")])
def test_native_zero_dimensions_are_verified_from_actual_image_bytes(dimensions):
    with Image.new("RGB", (160, 80), "white") as frame:
        data = animation([frame], "PNG")
    code, result = run_worker(data, dimensions=dimensions)
    assert code == 0
    assert result == {"qr": False, "digits": False}


@pytest.mark.parametrize(
    "dimensions,error",
    [
        (("159", "80"), "media_image_dimensions_mismatch"),
        (("0", "81"), "media_image_dimensions_mismatch"),
        (("-1", "80"), "media_image_limit"),
        (("20000", "0"), "media_image_limit"),
        (("4096", "4096"), "media_image_limit"),
    ],
)
def test_nonzero_mismatch_and_invalid_metadata_are_not_silently_ignored(
    dimensions, error
):
    with Image.new("RGB", (160, 80), "white") as frame:
        data = animation([frame], "PNG")
    code, result = run_worker(data, dimensions=dimensions)
    assert code == 1
    assert result == {"error": error}


@pytest.mark.parametrize("corrupt", ["header", "gif_trailer", "gif_pixels", "png_crc"])
def test_corrupt_bitmaps_remain_unchecked(corrupt):
    with Image.new("RGB", (160, 80), "white") as frame:
        data = animation([frame], "PNG" if corrupt == "png_crc" else "GIF")
    data = (
        b"not-an-image"
        if corrupt == "header"
        else data[:-1]
        if corrupt == "gif_trailer"
        else data[:-13] + bytes([data[-13] ^ 1]) + data[-12:]
        if corrupt == "png_crc"
        else data[:40] + b";"
    )
    code, result = run_worker(data)
    assert code == 1
    assert result == {"error": "media_image_decode_failed"}


@pytest.mark.parametrize("limit", ["bytes", "edge", "pixels"])
def test_actual_image_resource_limits_remain_enforced_without_metadata(limit):
    if limit == "bytes":
        data = bytes(media_worker.MAX_IMAGE_BYTES + 1)
    else:
        with Image.new("1", (16385, 1) if limit == "edge" else (4001, 4000)) as frame:
            data = animation([frame], "PNG")
    code, result = run_worker(data)
    assert code == 1
    assert result == {
        "error": "media_image_limit" if limit == "bytes" else "media_image_invalid"
    }


def test_animation_ocr_keeps_one_shared_timeout_budget(monkeypatch, capsys):
    pytest.importorskip("cv2")
    with (
        Image.new("RGB", (160, 80), "white") as first,
        Image.new("RGB", (160, 80), "black") as last,
    ):
        data = animation([first, last])
    clock = [100.0]
    monkeypatch.setattr(
        media_worker, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
    monkeypatch.setattr(sys, "argv", [str(WORKER), "0", "0", "0", "1"])
    timeouts = []

    def timeout(command, **kwargs):
        timeouts.append(kwargs["timeout"])
        clock[0] += kwargs["timeout"]
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(media_worker.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="media_ocr_timeout"):
        media_worker.main()
    assert sum(timeouts) == pytest.approx(media_worker.RECOGNITION_SECONDS)
    assert all(0 < value <= 3 for value in timeouts)
    assert capsys.readouterr().out == ""


def test_frame_sampling_stops_at_deadline_before_decoding(monkeypatch):
    with Image.new("RGB", (160, 80), "white") as frame:
        data = animation([frame])
    decoder = Mock(side_effect=AssertionError("Expired frames must not be decoded"))
    monkeypatch.setattr(media_worker.ImageOps, "exif_transpose", decoder)
    with pytest.raises(RuntimeError, match="media_recognizer_timeout"):
        media_worker._sample_frames(data, 0, 0, time.monotonic() - 1)
    decoder.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,counter",
    [
        ("media_image_animation_partial", "animation_partial"),
        ("media_image_dimensions_mismatch", "dimensions_mismatch"),
        ("media_image_decode_failed", "decode_failed"),
        ("media_recognizer_timeout", "failed"),
    ],
)
async def test_failed_or_partial_results_never_enter_clear_cache_or_native_actions(
    bot, monkeypatch, error, counter
):
    configure(bot)
    runtime = media_moderation.MediaModeration()
    process = SimpleNamespace(
        returncode=1,
        communicate=AsyncMock(
            return_value=(json.dumps({"error": error}).encode(), b"")
        ),
        wait=AsyncMock(),
    )
    monkeypatch.setattr(runtime, "_download", AsyncMock(return_value=b"bitmap"))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    try:
        payload = await ingest(bot, "100", "", kind="image")
        payload["image"] = {"asset": "123456789", "width": 0, "height": 0, "size": 0}
        assert runtime.enqueue(scoped(bot, "5"), "5", "100", payload)
        await asyncio.wait_for(asyncio.gather(*runtime.tasks), 2)
        assert runtime.counts[counter] == 1
        assert runtime.counts["unchecked"] == 1
        assert runtime.counts["dimensions_invalid"] == 0
        assert runtime.counts["clear"] == 0
        assert not runtime.cache
        assert not bot.calls
        process.wait.assert_awaited_once()
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"width": None},
        {"height": False},
        {"size": "0"},
        {"width": -1},
        {"height": 20000},
        {"width": 4096, "height": 4096},
        {"asset": "https://unreviewed.invalid/image"},
    ],
)
async def test_malformed_metadata_never_downloads_or_reaches_a_decoder(
    bot, monkeypatch, metadata
):
    configure(bot)
    runtime = media_moderation.MediaModeration()
    download = AsyncMock(side_effect=AssertionError("Invalid metadata cannot download"))
    monkeypatch.setattr(runtime, "_download", download)
    try:
        payload = await ingest(bot, "100", "", kind="image")
        payload["image"] = {
            "asset": "123456789",
            "width": 0,
            "height": 0,
            "size": 0,
            **metadata,
        }
        assert not runtime.enqueue(scoped(bot, "5"), "5", "100", payload)
        assert runtime.counts["metadata_invalid"] == 1
        assert runtime.counts["unchecked"] == 1
        assert runtime.counts["clear"] == 0
        assert not runtime.tasks
        download.assert_not_awaited()
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup")
async def test_recognizer_timeout_kills_process_group_and_reaps_before_completion(
    bot, monkeypatch
):
    configure(bot)
    runtime = media_moderation.MediaModeration()
    process = SimpleNamespace(
        returncode=None,
        pid=12345,
        communicate=AsyncMock(side_effect=TimeoutError),
        wait=AsyncMock(),
    )
    kill = Mock()
    monkeypatch.setattr(runtime, "_download", AsyncMock(return_value=b"bitmap"))
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    monkeypatch.setattr(media_moderation.os, "killpg", kill)
    try:
        payload = await ingest(bot, "100", "", kind="image")
        payload["image"] = {"asset": "123456789", "width": 0, "height": 0, "size": 0}
        assert runtime.enqueue(scoped(bot, "5"), "5", "100", payload)
        await asyncio.wait_for(asyncio.gather(*runtime.tasks), 2)
        kill.assert_called_once_with(process.pid, media_moderation.signal.SIGKILL)
        process.wait.assert_awaited_once()
        assert runtime.counts["completed"] == 1
        assert runtime.counts["unchecked"] == 1
        assert runtime.counts["clear"] == 0
        assert not runtime.cache and not runtime.running
        assert not bot.calls
    finally:
        await runtime.close()
