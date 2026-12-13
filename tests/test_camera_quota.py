"""Per-camera quota enforcement, recorder hook, and retention sweeps (#291)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.storage_service import StorageService
from lookout.config.schema import (
    CameraConfig,
    CameraRetentionConfig,
    ContinuousRecordingConfig,
    StorageConfig,
)
from lookout.media_inventory import write_export_manifest


def _segment(root: Path, camera: str, when: datetime, size: int) -> Path:
    path = root / "continuous" / camera / f"{when:%Y-%m-%d_%H-%M-%S}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _camera(retention: CameraRetentionConfig) -> CameraConfig:
    return CameraConfig(
        id="cam1",
        name="Cam 1",
        stream_url="rtsp://x",
        continuous_recording=True,
        retention=retention,
    )


def _service(
    tmp_path: Path,
    camera: CameraConfig,
    *,
    continuous: ContinuousRecordingConfig | None = None,
) -> StorageService:
    return StorageService(
        config=StorageConfig(base_path=str(tmp_path / "data"), max_storage_gb=10.0),
        repository=InMemoryEventRepository(),
        continuous_config=continuous or ContinuousRecordingConfig(enabled=True),
        cameras=[camera],
    )


def test_per_camera_quota_deletes_oldest_segments_and_updates_state(
    tmp_path: Path,
) -> None:
    """SS-5: enforcement honours max_segments and caches the freed byte count."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    _segment(media, "cam1", now - timedelta(hours=3), 100)
    _segment(media, "cam1", now - timedelta(hours=2), 200)
    _segment(media, "cam1", now - timedelta(hours=1), 300)
    service = _service(
        tmp_path,
        _camera(CameraRetentionConfig(max_segments=2, max_storage_gb=0.00001)),
    )

    state = service.enforce_camera_quota("cam1", now=now)
    remaining = sorted((media / "continuous" / "cam1").glob("*.mp4"))
    assert len(remaining) == 2
    assert state["over_quota"] is False
    assert state["deleted_files"] >= 1
    assert state["bytes_freed"] >= 100
    assert service.camera_quota_state("cam1")["over_quota"] is False


def test_per_camera_quota_keeps_live_segment_and_flags_over_quota(
    tmp_path: Path,
) -> None:
    """SS-6: a protected only segment reports over_quota instead of failing silently."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    segment = _segment(media, "cam1", now - timedelta(seconds=5), 5000)
    events = media / "events"
    events.mkdir(parents=True)
    event_clip = events / "cam1_event.mp4"
    event_clip.write_bytes(b"v" * 700)
    service = _service(
        tmp_path,
        _camera(CameraRetentionConfig(max_segments=1, max_storage_gb=0.000001)),
    )

    state = service.enforce_camera_quota("cam1", now=now)
    assert segment.exists()
    assert state["over_quota"] is True
    assert "continuous" in state["over_quota_classes"]
    assert state["reason"] == "protected_only"
    assert event_clip.exists()


def test_recorder_hook_surfaces_over_quota_in_status(tmp_path: Path) -> None:
    """SS-7: the recorder's quota hook adds over_quota/storage without removing keys."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    camera = CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x", continuous_recording=True)
    _segment(media, "cam1", now - timedelta(seconds=5), 100)
    calls: list[str] = []

    def hook(camera_id: str) -> dict[str, object]:
        calls.append(camera_id)
        return {
            "over_quota": True,
            "over_quota_classes": ["continuous"],
            "reason": "protected_only",
            "checked_at": now.isoformat(),
            "deleted_files": 0,
            "bytes_freed": 0,
        }

    recorder = ContinuousRecorderService(
        config=None,
        cameras=[camera],
        storage_base_path=media,
        continuous_recording_config=ContinuousRecordingConfig(enabled=True),
        camera_storage_hook=hook,
    )
    status = recorder.status()
    entry = status["cam1"]
    assert entry["over_quota"] is True
    assert entry["storage"]["reason"] == "protected_only"
    assert "last_segment" in entry and "state" in entry
    assert calls == ["cam1"]


def test_sweep_continuous_applies_camera_retention_override(tmp_path: Path) -> None:
    """SS-8: a camera's shorter retention wins over the longer global value."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    old = _segment(media, "cam1", now - timedelta(days=2), 100)
    fresh = _segment(media, "cam1", now - timedelta(minutes=5), 100)
    events = media / "events"
    events.mkdir(parents=True)
    event_clip = events / "keep.mp4"
    event_clip.write_bytes(b"v")
    service = _service(
        tmp_path,
        _camera(CameraRetentionConfig(continuous_retention_days=1)),
        continuous=ContinuousRecordingConfig(enabled=True, retention_days=7),
    )

    asyncio.run(service.sweep_continuous())
    assert not old.exists()
    assert fresh.exists()
    assert event_clip.exists()


def test_sweep_exports_applies_camera_export_retention_and_cap(
    tmp_path: Path,
) -> None:
    """SS-9: per-camera export retention removes the mp4 and its manifest."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    exports = media / "exports"
    exports.mkdir(parents=True)
    old_id = "a" * 32
    old_path = exports / f"{old_id}.mp4"
    old_path.write_bytes(b"e" * 100)
    stamp = (now - timedelta(hours=2)).timestamp()
    os.utime(old_path, (stamp, stamp))
    write_export_manifest(exports, old_id, "cam1", now - timedelta(hours=2), now, 100)
    os.utime(exports / f"{old_id}.json", (stamp, stamp))

    other_id = "b" * 32
    other_path = exports / f"{other_id}.mp4"
    other_path.write_bytes(b"e" * 50)
    write_export_manifest(exports, other_id, "cam2", now - timedelta(minutes=5), now, 50)

    events = media / "events"
    events.mkdir(parents=True)
    event_clip = events / "keep.mp4"
    event_clip.write_bytes(b"v")

    service = _service(
        tmp_path,
        _camera(CameraRetentionConfig(export_retention_hours=1)),
        continuous=ContinuousRecordingConfig(enabled=True, export_retention_hours=24),
    )
    asyncio.run(service.sweep_exports())
    assert not old_path.exists()
    assert not (exports / f"{old_id}.json").exists()
    assert other_path.exists()
    assert (exports / f"{other_id}.json").exists()
    assert event_clip.exists()
