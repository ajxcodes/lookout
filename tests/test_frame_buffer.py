"""Tests for the rolling frame ring and buffered snapshot/clip primitives."""

from __future__ import annotations

import asyncio
import io
import logging
import struct
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from lookout.adapters.continuous_recorder import (
    ContinuousRecorderService,
    FrameRing,
)
from lookout.adapters.native_stream_manager import MediaCaptureError
from lookout.config.schema import CameraConfig, LookoutConfig


class _Proc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.stderr = None
        self._done = asyncio.Event()

    async def wait(self) -> int:
        await self._done.wait()
        return 0

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0
        self._done.set()

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9
        self._done.set()


def _jpeg(seed: int = 30) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), (seed % 255, 40, 90)).save(buf, format="JPEG")
    return buf.getvalue()


_FRAME = _jpeg(30)
_BUFFER_FPS = 2.0


def _recorder(tmp_path: Path, **kwargs) -> ContinuousRecorderService:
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
    return ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        **kwargs,
    )


async def _wait_healthy(recorder: ContinuousRecorderService) -> None:
    for _ in range(100):
        status = recorder.status().get("cam1") or {}
        if status.get("state") == "recording":
            return
        await asyncio.sleep(0.05)


def test_frame_ring_evicts_oldest_under_byte_pressure() -> None:
    ring = FrameRing(max_seconds=60.0, max_frames=50, max_bytes=10)
    ring.push(b"123456")
    ring.push(b"abcdef")
    assert ring.stats()["dropped_pressure"] > 0
    assert ring.stats()["frames"] == 1


def test_frame_ring_evicts_by_age_relative_to_newest() -> None:
    ring = FrameRing(max_seconds=5.0, max_frames=50, max_bytes=1024)
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    ring.push(b"old", at=now - timedelta(seconds=10))
    ring.push(b"new", at=now)
    assert ring.stats()["dropped_age"] == 1
    assert ring.stats()["frames"] == 1


def test_latest_frame_returns_none_when_stale(tmp_path: Path) -> None:
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ],
        continuous_recording={"buffer_max_staleness_seconds": 1.0},
    )
    recorder = ContinuousRecorderService(
        config=cfg, cameras=cfg.cameras, storage_base_path=str(tmp_path)
    )
    recorder.ingest_frame("cam1", _jpeg(), at=datetime.now(UTC) - timedelta(seconds=120))
    assert recorder.latest_frame("cam1") is None


def test_latest_frame_returns_fresh_buffer(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path)
    recorder.ingest_frame("cam1", _jpeg(), at=datetime.now(UTC))
    latest = recorder.latest_frame("cam1")
    assert latest is not None and latest.startswith(b"\xff\xd8")


@pytest.mark.asyncio
async def test_sampler_pushes_frames_from_provider(tmp_path: Path) -> None:
    proc = _Proc()
    seg_dir = tmp_path / "continuous" / "cam1"
    seg_dir.mkdir(parents=True, exist_ok=True)
    stale_segment = seg_dir / "2026-12-09_12-00-00.mp4"
    stale_segment.write_bytes(b"fake")

    async def factory(*_args, **_kwargs):
        # Grow the existing segment after the pre-spawn baseline so it is fresh.
        stale_segment.write_bytes(b"fake-fresh-segment")
        return proc

    async def provider(_camera_id: str) -> bytes:
        await asyncio.sleep(0)
        return _jpeg()

    recorder = _recorder(
        tmp_path,
        process_factory=factory,
        frame_provider=provider,
        health_check_seconds=0.1,
    )
    await recorder.start()
    for _ in range(100):
        if recorder.buffer_stats("cam1")["frames"] >= 2:
            break
        await asyncio.sleep(0.05)
    frames = recorder.buffer_stats("cam1")["frames"]
    await recorder.stop()
    assert recorder.buffer_stats("cam1")["frames"] >= 2
    assert frames >= 2


@pytest.mark.asyncio
async def test_ring_camera_has_no_frame_buffer(tmp_path: Path) -> None:
    spawned: list[int] = []

    async def factory(*_args, **_kwargs):
        spawned.append(1)
        raise RuntimeError("Ring must never spawn a segment recorder")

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
        storage_base_path=str(tmp_path),
        process_factory=factory,
        frame_provider=lambda _cid: _jpeg(),
    )
    await recorder.start()
    await asyncio.sleep(0.1)
    assert recorder.ingest_frame("ring1", _jpeg()) is False
    assert recorder.latest_frame("ring1") is None
    await recorder.stop()
    assert spawned == []


def test_clip_command_uses_image2pipe_and_h264(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path)
    cmd = recorder.build_frame_clip_command(2.0, tmp_path / "clip.mp4")
    assert "image2pipe" in cmd and "libx264" in cmd


def test_window_frames_samples_the_window(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path)
    now = datetime.now(UTC)
    for index in range(20):
        recorder.ingest_frame("cam1", _jpeg(index), at=now - timedelta(seconds=20 - index))
    frames = recorder.window_frames("cam1", now, activity=[], max_samples=8)
    assert len(frames) >= 2


def test_stop_camera_terminates_process_and_sampler(tmp_path: Path) -> None:
    async def scenario() -> None:
        proc = _Proc()
        seg_dir = tmp_path / "continuous" / "cam1"
        seg_dir.mkdir(parents=True, exist_ok=True)
        stale_segment = seg_dir / "2026-12-09_12-00-00.mp4"
        stale_segment.write_bytes(b"fake")

        async def factory(*_args, **_kwargs):
            # Grow the existing segment after the pre-spawn baseline so it is fresh.
            stale_segment.write_bytes(b"fake-fresh-segment")
            return proc

        async def provider(_camera_id: str) -> bytes:
            return _jpeg()

        recorder = _recorder(
            tmp_path,
            process_factory=factory,
            frame_provider=provider,
            health_check_seconds=0.1,
        )
        await recorder.start()
        await _wait_healthy(recorder)
        assert "cam1" in recorder._samplers
        await recorder.stop_camera("cam1")
        assert proc.terminated is True
        assert "cam1" not in recorder._samplers

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_ring_detection_sampler_emits_local_candidate(tmp_path: Path) -> None:
    candidates = []
    spawned: list[int] = []
    counter = {"n": 0}

    async def snapshot_provider(_camera_id: str) -> bytes:
        counter["n"] += 1
        await asyncio.sleep(0.01)
        return _jpeg(counter["n"] * 30)

    async def on_candidate(candidate) -> None:
        candidates.append(candidate)

    async def factory(*_args, **_kwargs):
        spawned.append(1)
        raise RuntimeError("Ring must not spawn a segment recorder")

    cfg = LookoutConfig(
        continuous_recording={
            "local_detection_enabled": False,
            "motion_min_frames": 1,
            "candidate_cooldown_seconds": 0.0,
        },
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
                native_provider="ring",
                detection_mode="local",
                detection_interval_seconds=0.05,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        snapshot_provider=snapshot_provider,
        on_local_candidate=on_candidate,
        process_factory=factory,
    )
    await recorder.start()
    for _ in range(100):
        if candidates:
            break
        await asyncio.sleep(0.05)
    await recorder.stop()

    assert candidates
    assert recorder.buffer_stats("ring1")["frames"] >= 1
    assert spawned == []
    assert candidates[0].provider == "ring"


@pytest.mark.asyncio
async def test_detection_only_wyze_camera_buffers_without_continuous_recording(
    tmp_path: Path,
) -> None:
    candidates = []
    spawned: list[int] = []
    counter = {"n": 0}

    async def frame_provider(_camera_id: str) -> bytes:
        counter["n"] += 1
        await asyncio.sleep(0.01)
        return _jpeg(counter["n"] * 30)

    async def on_candidate(candidate) -> None:
        candidates.append(candidate)

    async def factory(*_args, **_kwargs):
        spawned.append(1)
        raise RuntimeError("detection-only camera must not spawn a segment recorder")

    cfg = LookoutConfig(
        continuous_recording={
            "enabled": False,
            "local_detection_enabled": False,
            "motion_min_frames": 1,
            "candidate_cooldown_seconds": 0.0,
        },
        cameras=[
            CameraConfig(
                id="wyze1",
                name="Wyze",
                stream_url="rtsp://go2rtc.local/wyze1",
                provider="wyze",
                native_provider="wyze",
                detection_mode="local",
                continuous_recording=False,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        frame_provider=frame_provider,
        on_local_candidate=on_candidate,
        process_factory=factory,
    )
    await recorder.start()
    for _ in range(100):
        if candidates:
            break
        await asyncio.sleep(0.05)
    await recorder.stop()

    assert candidates
    assert recorder.buffer_stats("wyze1")["frames"] >= 1
    assert spawned == []
    assert recorder._processes == {}


@pytest.mark.asyncio
async def test_detection_only_wyze_camera_honours_configured_interval(tmp_path: Path) -> None:
    """The per-camera interval drives stream-camera cadence, not buffer_fps."""

    call_times: list[float] = []

    async def frame_provider(_camera_id: str) -> bytes:
        call_times.append(time.monotonic())
        return _jpeg()

    cfg = LookoutConfig(
        continuous_recording={
            "enabled": False,
            # Default buffer cadence would be 2 s; the configured detection
            # interval is far shorter, so the extra samples prove it is used.
            "buffer_fps": 0.5,
            "local_detection_enabled": False,
            "motion_min_frames": 1,
            "candidate_cooldown_seconds": 0.0,
        },
        cameras=[
            CameraConfig(
                id="wyze1",
                name="Wyze",
                stream_url="rtsp://go2rtc.local/wyze1",
                provider="wyze",
                native_provider="wyze",
                detection_mode="local",
                detection_interval_seconds=0.05,
                continuous_recording=False,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        frame_provider=frame_provider,
    )
    await recorder.start()
    await asyncio.sleep(0.35)
    await recorder.stop()

    cam = cfg.cameras[0]
    assert recorder._configured_detection_interval(cam) == pytest.approx(0.05)
    detection = recorder.status()["wyze1"]["local_detection"]
    assert detection["sampling_interval_seconds"] == pytest.approx(0.05)
    # A 2 s buffer cadence yields one immediate sample in this window; the
    # configured 0.05 s cadence yields several.
    assert len(call_times) >= 3
    gaps = [later - earlier for earlier, later in zip(call_times, call_times[1:], strict=False)]
    assert gaps and max(gaps) < 1.0


@pytest.mark.asyncio
async def test_ring_snapshot_failure_records_sampling_error_and_backs_off(
    tmp_path: Path,
) -> None:
    secret = "https://media.example.invalid/snapshot.jpg?sig=SECRET-TOKEN"

    async def snapshot_provider(_camera_id: str) -> bytes:
        raise ValueError(secret)

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
                native_provider="ring",
                detection_mode="local",
                detection_interval_seconds=0.05,
            )
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        snapshot_provider=snapshot_provider,
        on_local_candidate=lambda _candidate: asyncio.sleep(0),
    )
    await recorder.start()
    for _ in range(50):
        if recorder.status()["ring1"]["local_detection"]["sampling_errors"] >= 1:
            break
        await asyncio.sleep(0.02)
    await recorder.stop()

    detection = recorder.status()["ring1"]["local_detection"]
    assert detection["sampling_errors"] >= 1
    assert detection["candidates"] == 0
    assert detection["last_sampling_error"] == "ValueError"
    assert secret not in str(detection)


def _detection_only_recorder(tmp_path: Path, frame_provider: Any) -> ContinuousRecorderService:
    cfg = LookoutConfig(
        continuous_recording={
            "enabled": False,
            "local_detection_enabled": False,
            "motion_min_frames": 1,
            "candidate_cooldown_seconds": 60.0,
        },
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://go2rtc.local/cam1",
                provider="wyze",
                native_provider="wyze",
                detection_mode="local",
                detection_interval_seconds=0.02,
                continuous_recording=False,
            )
        ],
    )
    return ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        frame_provider=frame_provider,
    )


@pytest.mark.asyncio
async def test_status_reports_failing_sampling_streak_with_actionable_detail(
    tmp_path: Path,
) -> None:
    async def provider(_camera_id: str) -> bytes:
        raise MediaCaptureError("Snapshot failed (HTTP 500)")

    recorder = _detection_only_recorder(tmp_path, provider)
    await recorder.start()
    try:
        for _ in range(100):
            detection = recorder.status()["cam1"]["local_detection"]
            if detection["consecutive_sampling_failures"] >= 2:
                break
            await asyncio.sleep(0.02)

        detection = recorder.status()["cam1"]["local_detection"]
        assert detection["consecutive_sampling_failures"] >= 2
        assert detection["sampling_status"] == "failing"
        assert detection["last_sampling_error_at"] is not None
        assert detection["last_successful_sample_at"] is None
        assert "MediaCaptureError" in detection["sampling_status_detail"]
        assert "backoff" in detection["sampling_status_detail"]
    finally:
        await recorder.stop()


@pytest.mark.asyncio
async def test_sampling_failure_logs_one_warning_then_info_on_recovery(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls = {"n": 0}

    async def provider(_camera_id: str) -> bytes:
        calls["n"] += 1
        if calls["n"] == 1:
            raise MediaCaptureError("Snapshot failed https://example.invalid/?sig=SECRET123")
        return _jpeg()

    recorder = _detection_only_recorder(tmp_path, provider)
    with caplog.at_level(logging.INFO, logger="lookout.adapters.continuous_recorder"):
        await recorder.start()
        try:
            for _ in range(100):
                detection = recorder.status()["cam1"]["local_detection"]
                if detection["last_sampling_recovered_at"] is not None:
                    break
                await asyncio.sleep(0.02)
        finally:
            await recorder.stop()

    warnings = [
        record
        for record in caplog.records
        if record.name == "lookout.adapters.continuous_recorder"
        and record.levelno == logging.WARNING
    ]
    infos = [
        record
        for record in caplog.records
        if record.name == "lookout.adapters.continuous_recorder" and record.levelno == logging.INFO
    ]
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    assert "MediaCaptureError" in warnings[0].getMessage()
    assert len(infos) == 1, [record.getMessage() for record in infos]
    assert "recovered" in infos[0].getMessage().lower()
    assert "SECRET123" not in caplog.text


def _fake_buffered_encode(monkeypatch: pytest.MonkeyPatch, *, probed: float | None) -> None:
    """Replace the ffmpeg run and duration probe with deterministic doubles."""

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"fake-mp4")
        return type("Completed", (), {"returncode": 0, "stderr": b""})()

    monkeypatch.setattr("lookout.adapters.continuous_recorder.subprocess.run", fake_run)
    monkeypatch.setattr(
        "lookout.adapters.continuous_recorder._probe_duration",
        lambda *_args, **_kwargs: probed,
    )


def _fake_buffered_encode_by_frame_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub ffmpeg so the file duration is derived from the encoded frame count."""

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        fps = float(cmd[cmd.index("-framerate") + 1])
        frames = len(kwargs.get("input") or b"") // len(_FRAME)
        output = Path(cmd[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(struct.pack(">d", frames / fps))
        return type("Completed", (), {"returncode": 0, "stderr": b""})()

    monkeypatch.setattr("lookout.adapters.continuous_recorder.subprocess.run", fake_run)
    monkeypatch.setattr(
        "lookout.adapters.continuous_recorder._probe_duration",
        lambda path, **_kwargs: struct.unpack(">d", Path(path).read_bytes())[0],
    )


def _seed_grid(recorder: ContinuousRecorderService, end: datetime, *, seconds: float) -> None:
    """Seed a 2 fps frame grid ending exactly at ``end``."""
    count = max(1, int(seconds * _BUFFER_FPS))
    for index in range(count):
        recorder.ingest_frame(
            "cam1", _FRAME, at=end - timedelta(seconds=(count - 1 - index) / _BUFFER_FPS)
        )


def _seed_sparse_grid(
    recorder: ContinuousRecorderService,
    end: datetime,
    *,
    frames: int,
    span_seconds: float,
) -> None:
    """Seed ``frames`` samples evenly across ``span_seconds`` ending at ``end``."""
    step = span_seconds / max(1, frames - 1)
    for index in range(frames):
        recorder.ingest_frame(
            "cam1", _FRAME, at=end - timedelta(seconds=(frames - 1 - index) * step)
        )


def test_clip_window_info_extends_post_when_pre_roll_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC).replace(microsecond=0)
    for second in range(11):
        recorder.ingest_frame("cam1", _jpeg(second), at=anchor + timedelta(seconds=second))
    _fake_buffered_encode(monkeypatch, probed=10.0)

    info = recorder.clip_window_info("cam1", anchor, duration=10.0, wait_for_post=False)

    assert info is not None
    assert info.window.duration_seconds == pytest.approx(10.0)
    assert info.window.start == anchor
    assert info.partial is True
    assert info.partial_reason == "pre_roll_unavailable"


def test_clip_window_info_uses_full_buffer_and_reports_media_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC).replace(microsecond=0)
    for second in range(-5, 6):
        recorder.ingest_frame("cam1", _jpeg(second), at=anchor + timedelta(seconds=second))
    _fake_buffered_encode(monkeypatch, probed=10.0)

    info = recorder.clip_window_info("cam1", anchor, duration=10.0, wait_for_post=False)

    assert info is not None
    assert info.window.start == anchor - timedelta(seconds=5)
    assert info.window.end == anchor + timedelta(seconds=5)
    assert info.window.duration_seconds == pytest.approx(10.0)
    assert info.partial is False


# TR-8 / AC1, AC3
def test_clip_window_info_uses_pre_roll_when_anchor_is_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC)
    _seed_grid(recorder, anchor - timedelta(seconds=0.4), seconds=43.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info(
        "cam1", anchor, duration=10.0, wait_for_post=False, anchor_is_now=True
    )

    assert info is not None
    assert info.window.duration_seconds == pytest.approx(10.0, abs=0.5)
    assert info.window.end <= anchor
    assert (anchor - info.window.start).total_seconds() >= 9.5
    assert info.partial is False


# 0.10.4 hotfix: a 1 fps floor shortened sparse now-anchor clips.
def test_clip_window_info_now_anchor_preserves_span_for_sparse_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ~0.5 fps stream with only 5 frames in the last 10 s still yields 10 s."""
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC)
    # Five sparse frames spanning the requested 10 s window.
    _seed_sparse_grid(recorder, anchor - timedelta(seconds=0.4), frames=5, span_seconds=10.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info(
        "cam1", anchor, duration=10.0, wait_for_post=False, anchor_is_now=True
    )

    assert info is not None
    assert info.window.duration_seconds == pytest.approx(10.0, abs=0.5)
    assert info.window.end <= anchor
    assert info.partial is False
    assert info.partial_reason is None


# TR-9 / AC2
def test_clip_window_info_marks_partial_when_buffer_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC)
    _seed_grid(recorder, anchor - timedelta(seconds=0.4), seconds=8.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info(
        "cam1", anchor, duration=10.0, wait_for_post=False, anchor_is_now=True
    )

    assert info is not None
    assert info.window.duration_seconds < 9.5
    assert info.window.duration_seconds == pytest.approx(7.5, abs=0.5)
    assert info.partial is True
    assert info.partial_reason == "buffer_underflow"


# 0.10.4 hotfix: the sparse short-buffer case reports the real encoded span.
def test_clip_window_info_sparse_short_buffer_reports_actual_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC)
    _seed_sparse_grid(recorder, anchor - timedelta(seconds=0.4), frames=3, span_seconds=5.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info(
        "cam1", anchor, duration=10.0, wait_for_post=False, anchor_is_now=True
    )

    assert info is not None
    assert info.window.duration_seconds == pytest.approx(5.0, abs=0.5)
    assert info.partial is True
    assert info.partial_reason == "buffer_underflow"


# TR-10 / AC3
def test_clip_window_info_event_anchor_keeps_post_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC) - timedelta(seconds=20)
    _seed_grid(recorder, anchor + timedelta(seconds=5), seconds=40.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info("cam1", anchor, duration=10.0, wait_for_post=False)

    assert info is not None
    assert info.window.start == anchor - timedelta(seconds=5)
    assert info.window.end == anchor + timedelta(seconds=5)
    assert info.window.duration_seconds == pytest.approx(10.0)
    assert info.partial is False


# TR-11 / AC2
def test_clip_window_info_marks_stale_buffer_when_frontier_is_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _recorder(tmp_path)
    anchor = datetime.now(UTC)
    _seed_grid(recorder, anchor - timedelta(seconds=8), seconds=43.0)
    _fake_buffered_encode_by_frame_count(monkeypatch)

    info = recorder.clip_window_info(
        "cam1", anchor, duration=10.0, wait_for_post=False, anchor_is_now=True
    )

    assert info is not None
    assert info.window.duration_seconds == pytest.approx(10.0, abs=0.5)
    assert info.partial is True
    assert info.partial_reason == "stale_buffer"
