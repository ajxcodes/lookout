"""Tests for the supervised continuous recorder service."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.config.schema import CameraConfig, LookoutConfig


class _Cam:
    def __init__(self, cid: str, enabled: bool = True, cr: bool | None = None, **kwargs) -> None:
        self.id = cid
        self.enabled = enabled
        self.continuous_recording = cr
        for k, v in kwargs.items():
            setattr(self, k, v)


class _Proc:
    def __init__(self, wait_event: asyncio.Event | None = None) -> None:
        self.terminated = False
        self.killed = False
        self.returncode = None
        self._wait_event = wait_event or asyncio.Event()

    async def wait(self) -> int:
        await self._wait_event.wait()
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self._wait_event.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._wait_event.set()


def test_build_ffmpeg_command_segment_layout() -> None:
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    assert "-f" in cmd and "segment" in cmd and "-segment_time" in cmd
    assert "-strftime_mkdir" not in cmd
    out = cmd[-1]
    assert out.endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")


def test_opted_out_camera_not_recorded() -> None:
    cam = _Cam("opted-out", cr=False)
    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[cam],
        storage_base_path="/tmp/scratchpad",
    )
    assert "opted-out" not in recorder.status()


def test_default_config_does_not_record_cameras() -> None:
    calls: list[object] = []

    async def factory(*a, **k):
        calls.append((a, k))
        return _Proc()

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x")],
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    status = recorder.status()
    assert status == {}
    assert calls == []


@pytest.mark.asyncio
async def test_ring_camera_is_reported_unsupported_and_not_started() -> None:
    calls: list[object] = []

    async def factory(*a, **k):
        calls.append((a, k))
        raise RuntimeError("should not be called")

    cfg = LookoutConfig(
        continuous_recording={"enabled": True},
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
                continuous_recording=True,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    await asyncio.sleep(0.2)
    status = recorder.status()["ring1"]
    assert status["supported"] is False
    assert status["state"] == "unsupported"
    reason = (status.get("unsupported_reason") or "").lower()
    assert "ring" in reason and ("live" in reason or "on-demand" in reason or "on demand" in reason)
    assert status["running"] is False
    assert calls == []
    await recorder.stop()


@pytest.mark.asyncio
async def test_ring_camera_does_not_inherit_global_true() -> None:
    calls: list[object] = []
    preload_calls: list[set[str]] = []

    async def factory(*a, **k):
        calls.append((a, k))
        return _Proc()

    cfg = LookoutConfig(
        continuous_recording={"enabled": True},
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
                continuous_recording=None,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
        on_preload_change=lambda ids: preload_calls.append(set(ids)),
    )
    await recorder.start()
    await asyncio.sleep(0.2)
    status = recorder.status()
    # not enabled for recording / no spawn / no preload id
    assert calls == []
    assert all("ring1" not in s for s in preload_calls)
    if "ring1" in status:
        assert status["ring1"].get("running") is False
        assert status["ring1"].get("supported") is False or status["ring1"].get("enabled") is False
    await recorder.stop()


@pytest.mark.asyncio
async def test_status_reports_real_segment_not_template(tmp_path: Path) -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        process_factory=factory,
        health_check_seconds=2.0,
    )
    seg = tmp_path / "continuous" / "cam1" / "2026" / "12" / "05" / "12-00-00.mp4"
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"fake-mp4-segment")

    await recorder.start()
    await asyncio.sleep(0.3)
    status = recorder.status()["cam1"]
    assert status["last_segment"] == str(seg)
    assert status["last_segment_path"] == str(seg)
    assert "%Y" not in status["last_segment"]
    assert "%H" not in status["last_segment"]
    assert isinstance(status["last_segment_bytes"], int) and status["last_segment_bytes"] > 0
    assert status["last_segment_at"]
    await recorder.stop()


@pytest.mark.asyncio
async def test_failed_source_reports_error_state_and_no_retry_loop() -> None:
    calls: list[int] = []

    async def factory(*a, **k):
        calls.append(1)
        raise RuntimeError("ffmpeg missing")

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
        health_check_seconds=0.1,
    )
    await recorder.start()
    await asyncio.sleep(0.4)
    status = recorder.status()["cam1"]
    assert status["state"] in {"unhealthy", "failed"}
    assert status["running"] is False
    assert status["healthy"] is False
    assert status.get("last_error")
    assert status.get("last_segment") is None
    assert len(calls) == 1
    await recorder.stop()


@pytest.mark.asyncio
async def test_no_segment_within_health_window_marks_unhealthy_and_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    preload_calls: list[set[str]] = []
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
        health_check_seconds=0.1,
        on_preload_change=lambda ids: preload_calls.append(set(ids)),
    )
    with caplog.at_level("WARNING", logger="lookout.adapters.continuous_recorder"):
        await recorder.start()
        await asyncio.sleep(0.4)
    status = recorder.status()["cam1"]
    assert proc.terminated is True
    assert status["state"] == "unhealthy"
    assert status["healthy"] is False
    assert "No continuous segment written" in (status.get("last_error") or "")
    assert status["running"] is False
    # no automatic restart occurs
    assert preload_calls == [] or all("cam1" not in s for s in preload_calls)
    warning_messages = [
        r.message
        for r in caplog.records
        if r.levelname == "WARNING" and r.name == "lookout.adapters.continuous_recorder"
    ]
    assert any("cam1" in msg and "No continuous segment written" in msg for msg in warning_messages)
    await recorder.stop()


@pytest.mark.asyncio
async def test_unhealthy_or_unsupported_camera_not_preloaded(tmp_path: Path) -> None:
    preload_calls: list[set[str]] = []

    # Unsupported Ring camera (explicitly requested) should never be preloaded.
    async def ring_factory(*a, **k):
        raise RuntimeError("should not be called")

    ring_cfg = LookoutConfig(
        continuous_recording={"enabled": True},
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
                continuous_recording=True,
            )
        ],
    )
    ring_rec = ContinuousRecorderService(
        config=ring_cfg,
        cameras=ring_cfg.cameras,
        storage_base_path=str(tmp_path),
        process_factory=ring_factory,
        on_preload_change=lambda ids: preload_calls.append(set(ids)),
    )
    await ring_rec.start()
    await asyncio.sleep(0.2)
    assert all("ring1" not in ids for ids in preload_calls)
    await ring_rec.stop()

    # Supported camera that becomes unhealthy should be removed / never preloaded.
    preload_calls2: list[set[str]] = []
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    rec = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        process_factory=factory,
        health_check_seconds=0.1,
        on_preload_change=lambda ids: preload_calls2.append(set(ids)),
    )
    await rec.start()
    await asyncio.sleep(0.4)
    status = rec.status()["cam1"]
    assert status["healthy"] is False
    # never preloaded as healthy; callback may be called with empty set or not called at all
    assert all("cam1" not in ids for ids in preload_calls2)
    await rec.stop()


@pytest.mark.asyncio
async def test_graceful_shutdown_terminates() -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
    )
    await recorder.start()
    await asyncio.sleep(0.1)
    await recorder.stop()
    assert proc.terminated is True


@pytest.mark.asyncio
async def test_status_reports_running_and_no_template_last_segment(tmp_path: Path) -> None:
    proc = _Proc()

    async def factory(*a, **k):
        return proc

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        process_factory=factory,
        health_check_seconds=5.0,
    )
    await recorder.start()
    await asyncio.sleep(0.1)
    status = recorder.status()["cam1"]
    assert status["running"] is True
    # No real segment exists yet, so last_segment must not be a strftime template.
    assert status["last_segment"] is None
    await recorder.stop()


@pytest.mark.asyncio
async def test_no_retry_loop_reaps_child_on_fast_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fast-exiting ffmpeg process does not restart-loop and leaves no unreaped child."""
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
            self.returncode = 1
            return 1

        def terminate(self) -> None:
            self.returncode = 1

        def kill(self) -> None:
            self.returncode = 1

    spawns = 0

    async def factory(*a, **k):
        nonlocal spawns
        spawns += 1
        return _FastProc()

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
        health_check_seconds=0.0,
    )
    await recorder.start()
    for _ in range(200):
        await real_sleep(0)
    await recorder.stop()

    assert spawns == 1
    assert recorder._processes == {}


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
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ],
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


@pytest.mark.asyncio
async def test_stalled_stderr_tail_does_not_deadlock_supervision() -> None:
    """A child that never closes stderr must not pin the not-healthy supervisor."""
    proc = _Proc()
    proc.stderr = asyncio.StreamReader()  # never receives EOF

    async def factory():
        return proc

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/scratchpad",
        process_factory=factory,
        health_check_seconds=0.0,
        stderr_drain_timeout=0.05,
    )
    await recorder.start()
    status = recorder.status()["cam1"]
    for _ in range(200):
        status = recorder.status()["cam1"]
        if status["state"] == "unhealthy":
            break
        await asyncio.sleep(0.01)
    await recorder.stop()

    assert status["state"] == "unhealthy"
    assert proc.terminated is True
    assert "No continuous segment written" in (status["last_error"] or "")
    assert "cam1" not in recorder._processes


@pytest.mark.asyncio
async def test_wait_for_first_segment_uses_running_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The health window must use asyncio.get_running_loop(), not get_event_loop()."""
    real_get_running_loop = asyncio.get_running_loop
    recorded_calls: list[bool] = []

    def recording_get_running_loop():
        recorded_calls.append(True)
        return real_get_running_loop()

    recorder = ContinuousRecorderService(
        config=LookoutConfig(),
        cameras=[_Cam("cam1")],
        storage_base_path="/tmp/scratchpad",
        health_check_seconds=0.0,
    )

    class _Stub:
        returncode = None

    monkeypatch.setattr(asyncio, "get_running_loop", recording_get_running_loop)
    result = await recorder._wait_for_first_segment("cam1", _Stub())

    assert result is False
    assert recorded_calls
