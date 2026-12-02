"""Regression tests for child-process lifecycle, cancellation and reaping."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.ffmpeg import FFmpegTranscoderAdapter
from lookout.adapters.subprocess_utils import terminate_and_reap
from lookout.config.schema import LookoutConfig, TranscodeConfig


class _Proc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.waited = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.waited = True
        self.returncode = 0
        return 0


class _Cam:
    def __init__(self, cid: str = "cam1") -> None:
        self.id = cid
        self.enabled = True
        self.continuous_recording = True


async def test_cancelled_spawn_reaps_started_child() -> None:
    """TR-1: a cancellation inside ``_spawn`` still terminates and reaps."""
    started = asyncio.Event()
    release = asyncio.Event()
    proc = _Proc()

    async def factory(*_args: Any, **_kwargs: Any) -> _Proc:
        started.set()
        await release.wait()
        return proc

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam()],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    task = asyncio.create_task(recorder._supervise(_Cam()))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.terminated is True and proc.waited is True


async def test_terminate_and_reap_cleans_process_group_after_leader_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TR-2: an exited leader's group is swept directly."""
    killed_groups: list[tuple[int, int]] = []

    def fake_killpg(pid: int, sig: int) -> None:
        killed_groups.append((pid, sig))

    monkeypatch.setattr("lookout.adapters.subprocess_utils.os.killpg", fake_killpg)

    class _ExitedProc:
        pid = 424242
        returncode = 0

    proc = _ExitedProc()
    await terminate_and_reap(proc, cleanup_group=True)

    assert any(pid == proc.pid for pid, _sig in killed_groups)


async def test_cancelled_transcode_kills_child() -> None:
    """TR-2: a cancelled transcode does not leave an ffmpeg child running."""
    proc = _Proc()
    blocker = asyncio.Event()

    async def fake_communicate() -> tuple[bytes, bytes]:
        await blocker.wait()
        return b"", b""

    proc.communicate = fake_communicate  # type: ignore[attr-defined]

    async def fake_create_subprocess_exec(*_args: Any, **_kwargs: Any) -> _Proc:
        return proc

    adapter = FFmpegTranscoderAdapter(config=TranscodeConfig(use_stream_copy=False))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
        task = asyncio.create_task(adapter._run_command(["ffmpeg", "-version"]))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert proc.terminated is True and proc.waited is True
