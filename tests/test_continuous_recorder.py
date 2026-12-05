"""Tests for the supervised continuous recorder service."""

import asyncio

import pytest

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.config.schema import LookoutConfig


class _Cam:
    def __init__(self, cid: str, enabled: bool = True, cr: bool | None = None) -> None:
        self.id = cid
        self.enabled = enabled
        self.continuous_recording = cr


class _Proc:
    def __init__(self, wait_event: asyncio.Event | None = None) -> None:
        self.terminated = False
        self.killed = False
        self._wait_event = wait_event or asyncio.Event()

    async def wait(self) -> int:
        await self._wait_event.wait()
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self._wait_event.set()

    def kill(self) -> None:
        self.killed = True
        self._wait_event.set()


def test_build_ffmpeg_command_segment_layout() -> None:
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    assert "-f" in cmd and "segment" in cmd and "-segment_time" in cmd
    assert cmd[-1].endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")
    assert "-strftime_mkdir" not in cmd


def test_opted_out_camera_not_recorded() -> None:
    cam = _Cam("opted-out", cr=False)
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[cam],
        storage_base_path="/tmp/scratchpad",
    )
    assert "opted-out" not in recorder.status()


@pytest.mark.asyncio
async def test_supervisor_restarts_on_failure() -> None:
    async def factory(*a, **k):
        raise RuntimeError("boom")

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    await asyncio.sleep(0.3)
    await recorder.stop()
    assert recorder.restart_count >= 1 and recorder.backoff_seconds in (1, 2, 4)


@pytest.mark.asyncio
async def test_graceful_shutdown_terminates() -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    await asyncio.sleep(0.1)
    await recorder.stop()
    assert proc.terminated is True


@pytest.mark.asyncio
async def test_status_reports_running_and_last_segment() -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    await asyncio.sleep(0.1)
    status = recorder.status()
    assert status["cam1"]["running"] is True and status["cam1"]["last_segment"] is not None
    await recorder.stop()


@pytest.mark.asyncio
async def test_accelerated_restart_loop_reaps_every_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TR-27: an accelerated restart loop leaves no unreaped children behind."""
    real_sleep = asyncio.sleep

    async def fast_sleep(*_args, **_kwargs):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    class _FastProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.wait_calls = 0

        async def wait(self) -> int:
            self.wait_calls += 1
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

    proc = _FastProc()
    spawns = 0

    async def factory(*a, **k):
        nonlocal spawns
        if spawns >= 20:
            raise RuntimeError("restart budget exhausted")
        spawns += 1
        return proc

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    for _ in range(10_000):
        if spawns >= 20 and proc.wait_calls >= 20:
            break
        await real_sleep(0)
    await recorder.stop()

    assert proc.wait_calls == 20 and recorder._processes == {}


def test_build_ffmpeg_command_is_bookworm_safe_no_strftime_mkdir() -> None:
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    joined = " ".join(cmd)
    assert "-strftime_mkdir" not in cmd
    out = cmd[-1]
    assert out.endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")
    assert "/%Y/%m/%d/" not in out
    assert "%Y/%m/%d" not in joined


def test_build_ffmpeg_command_segment_layout_flat_path() -> None:
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    assert "-f" in cmd and "segment" in cmd
    assert "-segment_time" in cmd
    out = cmd[-1]
    assert out.endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")
    assert "-strftime_mkdir" not in cmd


@pytest.mark.asyncio
async def test_spawn_creates_per_camera_segment_dir(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cam_dir = tmp_path / "continuous" / "cam1"
    if cam_dir.exists():
        # clean just in case
        for p in sorted(cam_dir.rglob("*"), reverse=True):
            if p.is_file():
                p.unlink()
            else:
                p.rmdir()
        cam_dir.rmdir()

    class P:
        returncode = 0
        stderr = None

        async def wait(self) -> int:
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path=str(tmp_path),
    )
    calls: dict[str, object] = {}

    async def fake_exec(*cmd, **kwargs):
        calls["cmd"] = list(cmd)
        calls["kwargs"] = kwargs
        calls["dir_exists_at_spawn"] = cam_dir.is_dir()
        return P()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await recorder._spawn("cam1")

    assert calls.get("dir_exists_at_spawn") is True
    assert cam_dir.is_dir()


@pytest.mark.asyncio
async def test_nonzero_exit_records_stderr_tail_in_last_error(tmp_path) -> None:
    class P:
        def __init__(self) -> None:
            self.returncode = 1
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_data(
                b"Failed to open segment '/tmp/x/2026/12/05/02-41-50.mp4'\n"
                b"Could not write header for output file #0: No such file or directory\n"
            )
            self.stderr.feed_eof()

        async def wait(self) -> int:
            return 1

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    async def factory():
        return P()

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path=str(tmp_path),
        process_factory=factory,
    )
    await recorder.start()
    for _ in range(200):
        err = (recorder.status().get("cam1") or {}).get("last_error")
        if err and "exited with code 1" in err:
            break
        await asyncio.sleep(0.01)
    err = (recorder.status().get("cam1") or {}).get("last_error")
    await recorder.stop()

    assert err is not None
    assert "exited with code 1" in err
    assert "No such file or directory" in err
    assert recorder.restart_count >= 1
