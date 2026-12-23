"""Offline compression affinity, compatibility and subprocess cleanup contracts."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.wangshangliao_moderation import native_video as video
from astrbot.builtin_stars.wangshangliao_moderation.native_video import _media_process
from astrbot.core.platform.sources.wangshangliao import wire
from tests.test_wangshangliao_video_compression import CAP, MP4_HEADER, _mp4_bytes
from tests.test_wangshangliao_video_compression import media_tools as media_tools


@pytest.fixture
def linux_affinity(monkeypatch, media_tools):
    """Supply Linux affinity without changing the test process's actual CPU mask.

    Args:
        monkeypatch: Test-scoped replacement of platform and affinity discovery.
        media_tools: Existing synthetic compression tool fixture.

    Returns:
        Mock of the read-only affinity query.
    """
    monkeypatch.setattr(video.sys, "platform", "linux")
    affinity = Mock(return_value={3, 7})
    monkeypatch.setattr(video.os, "sched_getaffinity", affinity, raising=False)
    return affinity


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [{3, 7}, {7}, {0, 2}])
@pytest.mark.parametrize("have_nice", [True, False])
async def test_linux_compression_wraps_one_allowed_cpu(
    tmp_path, monkeypatch, media_tools, linux_affinity, allowed, have_nice
):
    linux_affinity.return_value = allowed
    monkeypatch.setattr(
        video.shutil,
        "which",
        lambda tool: None if tool == "nice" and not have_nice else f"/offline/{tool}",
    )
    await video.prepare_video(
        _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    arguments, timeout = media_tools.compressions[0]
    prefix = ("/offline/taskset", "--cpu-list", str(min(allowed)))
    if have_nice:
        prefix += ("/offline/nice", "-n", "10")
    prefix += ("/offline/ffmpeg",)
    assert arguments[: len(prefix)] == prefix
    linux_affinity.assert_called_once_with(0)
    assert len(media_tools.compressions) == 1
    assert timeout == video.COMPRESSION_TIMEOUT
    for option in ("-threads", "-threads:v", "-threads:a", "-filter_threads"):
        assert arguments[arguments.index(option) + 1] == "1"
    assert arguments[arguments.index("-protocol_whitelist") + 1] == "file"
    assert not {"-t", "-to", "-fs", "-shortest"}.intersection(arguments)
    assert all(
        "/offline/taskset" not in call.args
        for call in media_tools.process.await_args_list
        if "libx264" not in call.args
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unavailable",
    [
        "taskset",
        "taskset-and-nice",
        "affinity-api",
        OSError("unavailable affinity"),
        NotImplementedError("unavailable affinity"),
        set(),
        None,
        {-1},
        {True},
        {3.0},
        {"3"},
        {"3;unexpected"},
        {3, "7"},
    ],
    ids=[
        "no-taskset",
        "no-taskset-or-nice",
        "no-affinity-api",
        "affinity-os-error",
        "affinity-not-implemented",
        "empty-affinity",
        "invalid-affinity",
        "negative-cpu",
        "boolean-cpu",
        "float-cpu",
        "string-cpu",
        "non-numeric-cpu",
        "mixed-cpu-types",
    ],
)
async def test_linux_unavailable_or_invalid_affinity_keeps_fallback(
    tmp_path, monkeypatch, media_tools, linux_affinity, unavailable
):
    if isinstance(unavailable, str):
        if unavailable == "affinity-api":
            monkeypatch.delattr(video.os, "sched_getaffinity")
        else:
            missing = (
                {"taskset", "nice"}
                if unavailable == "taskset-and-nice"
                else {"taskset"}
            )
            monkeypatch.setattr(
                video.shutil,
                "which",
                lambda tool: None if tool in missing else f"/offline/{tool}",
            )
    elif isinstance(unavailable, Exception):
        linux_affinity.side_effect = unavailable
    else:
        linux_affinity.return_value = unavailable
    await video.prepare_video(
        _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    arguments, timeout = media_tools.compressions[0]
    prefix = (
        ("/offline/ffmpeg",)
        if unavailable == "taskset-and-nice"
        else ("/offline/nice", "-n", "10", "/offline/ffmpeg")
    )
    assert arguments[: len(prefix)] == prefix
    assert "/offline/taskset" not in arguments
    assert timeout == video.COMPRESSION_TIMEOUT
    if isinstance(unavailable, str):
        linux_affinity.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("have_nice", [True, False])
async def test_non_linux_compression_keeps_thread_and_nice_fallback(
    tmp_path, monkeypatch, media_tools, linux_affinity, platform, have_nice
):
    monkeypatch.setattr(video.sys, "platform", platform)
    discovery = Mock(
        side_effect=lambda tool: (
            None if tool == "nice" and not have_nice else f"/offline/{tool}"
        )
    )
    monkeypatch.setattr(video.shutil, "which", discovery)
    await video.prepare_video(
        _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    arguments, timeout = media_tools.compressions[0]
    prefix = (
        ("/offline/nice", "-n", "10", "/offline/ffmpeg")
        if have_nice
        else ("/offline/ffmpeg",)
    )
    assert arguments[: len(prefix)] == prefix
    for option in ("-threads", "-threads:v", "-threads:a", "-filter_threads"):
        assert arguments[arguments.index(option) + 1] == "1"
    assert timeout == video.COMPRESSION_TIMEOUT
    assert "taskset" not in [call.args[0] for call in discovery.call_args_list]
    linux_affinity.assert_not_called()


@pytest.mark.asyncio
async def test_remux_only_does_not_query_or_wrap_affinity(
    tmp_path, media_tools, linux_affinity
):
    await video.prepare_video(
        _mp4_bytes(CAP - 1), tmp_path, max_bytes=CAP, allow_compression=True
    )
    assert not media_tools.compressions
    linux_affinity.assert_not_called()
    assert all(
        call.args[0] in {"/offline/ffmpeg", "/offline/ffprobe"}
        for call in media_tools.process.await_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["tool-exit", "missing-tool", "timeout", "cancel"])
async def test_wrapped_process_failure_cleans_output_and_releases_gate(
    tmp_path, monkeypatch, media_tools, linux_affinity, failure
):
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def read(_size):
        if failure in {"timeout", "cancel"}:
            started.set()
            await blocked.wait()
        return b""

    child = SimpleNamespace(
        stdout=SimpleNamespace(read=AsyncMock(side_effect=read)),
        returncode=1 if failure == "tool-exit" else None,
        kill=Mock(),
        wait=AsyncMock(return_value=1 if failure == "tool-exit" else -9),
    )
    spawn = AsyncMock(
        side_effect=FileNotFoundError() if failure == "missing-tool" else None,
        return_value=child,
    )
    monkeypatch.setattr(video.asyncio, "create_subprocess_exec", spawn)

    async def run(*arguments, timeout=30):
        if "libx264" not in arguments:
            return await media_tools.process(*arguments, timeout=timeout)
        assert timeout == video.COMPRESSION_TIMEOUT
        Path(arguments[-1]).write_bytes(MP4_HEADER)
        return await _media_process(
            *arguments, timeout=0.01 if failure == "timeout" else timeout
        )

    monkeypatch.setattr(video, "_media_process", run)
    task = asyncio.create_task(
        video.prepare_video(
            _mp4_bytes(CAP + 1), tmp_path, max_bytes=CAP, allow_compression=True
        )
    )
    try:
        if failure == "cancel":
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            reason = (
                "video_media_invalid"
                if failure == "tool-exit"
                else "video_compression_timeout"
            )
            with pytest.raises(wire.ProtocolError, match=f"^{reason}$"):
                await asyncio.wait_for(task, timeout=2)
        spawn.assert_awaited_once()
        assert spawn.await_args.args[:7] == (
            "/offline/taskset",
            "--cpu-list",
            "3",
            "/offline/nice",
            "-n",
            "10",
            "/offline/ffmpeg",
        )
        assert spawn.await_args.kwargs == {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.DEVNULL,
        }
        if failure in {"timeout", "cancel"}:
            child.kill.assert_called_once()
            child.wait.assert_awaited_once()
        elif failure == "tool-exit":
            child.kill.assert_not_called()
            child.wait.assert_awaited_once()
        else:
            child.kill.assert_not_called()
            child.wait.assert_not_called()
        assert not (tmp_path / "video.mp4").exists()
        assert not video._compression_lock.locked()
        assert not media_tools.compressions
        monkeypatch.setattr(video, "_media_process", media_tools.process)
        retry = tmp_path / "next-operation"
        retry.mkdir()
        await video.prepare_video(
            _mp4_bytes(CAP + 1), retry, max_bytes=CAP, allow_compression=True
        )
        assert len(media_tools.compressions) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_real_linux_wrapper_affinity_is_inherited_by_neutral_threads():
    if sys.platform != "linux" or not hasattr(os, "sched_getaffinity"):
        pytest.skip("Linux CPU affinity is optional on other platforms")
    taskset, nice = shutil.which("taskset"), shutil.which("nice")
    if not taskset or not nice:
        pytest.skip("Optional taskset/nice executables are not installed")
    allowed = os.sched_getaffinity(0)
    priority = os.getpriority(os.PRIO_PROCESS, 0)
    cpu = min(allowed)
    output = await _media_process(
        taskset,
        "--cpu-list",
        str(cpu),
        nice,
        "-n",
        "10",
        sys.executable,
        "-c",
        "import json, os, threading\n"
        "masks = [sorted(os.sched_getaffinity(0))]\n"
        "def worker():\n"
        "    masks.append(sorted(os.sched_getaffinity(0)))\n"
        "threads = [threading.Thread(target=worker) for _ in range(4)]\n"
        "for thread in threads: thread.start()\n"
        "for thread in threads: thread.join()\n"
        "print(json.dumps([masks, os.getpriority(os.PRIO_PROCESS, 0)]))\n",
        timeout=5,
    )
    masks, child_priority = json.loads(output)
    assert masks == [[cpu]] * 5
    assert child_priority == min(19, priority + 10)
    assert os.sched_getaffinity(0) == allowed
    assert os.getpriority(os.PRIO_PROCESS, 0) == priority
