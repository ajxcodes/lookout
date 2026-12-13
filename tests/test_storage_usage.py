"""Per-camera storage usage math, manifest attribution, and forecast (#291)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.storage_service import StorageService
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    StorageConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.storage import (
    CameraStorageLimits,
    MediaClassUsage,
    summarize_usage,
)
from lookout.media_inventory import scan_exports, write_export_manifest


def _segment(root: Path, camera: str, when: datetime, size: int) -> Path:
    path = root / "continuous" / camera / f"{when:%Y-%m-%d_%H-%M-%S}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _service(tmp_path: Path, camera: CameraConfig, **continuous: object) -> StorageService:
    config = StorageConfig(base_path=str(tmp_path / "data"), max_storage_gb=10.0)
    return StorageService(
        config=config,
        repository=InMemoryEventRepository(),
        continuous_config=ContinuousRecordingConfig(enabled=True, **continuous),
        cameras=[camera],
    )


@pytest.mark.asyncio
async def test_camera_usage_sums_continuous_exports_and_event_media(tmp_path: Path) -> None:
    """SS-1: usage matches the filesystem, manifests, and DB references."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    camera = CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x", continuous_recording=True)
    service = _service(tmp_path, camera)
    _segment(media, "cam1", now - timedelta(hours=3), 100)
    _segment(media, "cam1", now - timedelta(hours=2), 200)
    _segment(media, "cam1", now - timedelta(seconds=5), 300)

    exports = media / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    export_id = "a" * 32
    (exports / f"{export_id}.mp4").write_bytes(b"e" * 250)
    write_export_manifest(exports, export_id, "cam1", now - timedelta(hours=1), now, 250)

    events = media / "events"
    events.mkdir(parents=True, exist_ok=True)
    (events / "cam1_event.mp4").write_bytes(b"v" * 700)
    await service.repository.save(
        CameraEvent(
            id="evt1",
            camera_id="cam1",
            timestamp=now - timedelta(minutes=30),
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.LOW,
            summary="event",
            media_uri="/media/events/cam1_event.mp4",
        )
    )

    usage = await service.get_camera_usage("cam1", now=now)
    assert usage is not None
    assert usage.classes["continuous"].count == 3
    assert usage.classes["continuous"].bytes == 600
    assert usage.classes["continuous"].in_progress_count >= 1
    assert usage.classes["exports"].count == 1
    assert usage.classes["exports"].bytes == 250
    assert usage.classes["event_clips"].count == 1
    assert usage.classes["event_clips"].bytes == 700
    assert usage.oldest_at is not None and usage.newest_at is not None
    assert usage.oldest_at < usage.newest_at
    payload = json.dumps(usage.to_dict())
    assert str(tmp_path) not in payload
    assert "continuous/cam1" not in payload


def test_usage_reports_unattributed_exports_and_missing_event_files(
    tmp_path: Path,
) -> None:
    """SS-2: legacy exports are unattributed; missing/absolute refs do not crash."""
    media = tmp_path / "data"
    exports = media / "exports"
    exports.mkdir(parents=True)
    (exports / ("b" * 32 + ".mp4")).write_bytes(b"legacy")
    (exports / "legacy.mp4").write_bytes(b"older")

    grouped, unattributed = scan_exports(media)
    assert grouped == {}
    assert unattributed == {"count": 2, "bytes": 11}

    from lookout.domain.storage import CameraMediaReference
    from lookout.media_inventory import scan_event_refs

    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"never-counted")
    refs = [
        CameraMediaReference(media_uri=str(outside), snapshot_uri=None, at=datetime.now(UTC)),
        CameraMediaReference(
            media_uri="/media/events/missing.mp4", snapshot_uri=None, at=datetime.now(UTC)
        ),
    ]
    usage = scan_event_refs(media, refs)
    assert usage.count == 0
    assert usage.missing_count == 2


def test_forecast_uses_effective_camera_retention(tmp_path: Path) -> None:
    """SS-3: the forecast reflects the camera override or global retention."""
    now = datetime.now(UTC)
    classes = {
        "continuous": MediaClassUsage(
            count=2,
            bytes=1000,
            oldest_at=now - timedelta(days=2),
            newest_at=now,
        )
    }
    override = summarize_usage(
        classes,
        CameraStorageLimits(continuous_retention_days=2, export_retention_hours=1),
        camera_id="cam1",
        camera_name="Cam 1",
        now=now,
    )
    assert override.forecast is not None
    assert override.forecast.retention_days == 2
    assert override.forecast.projected_bytes > 0

    global_limits = CameraStorageLimits(continuous_retention_days=7, export_retention_hours=24)
    inherited = summarize_usage(
        classes,
        global_limits,
        camera_id="cam2",
        camera_name="Cam 2",
        now=now,
    )
    assert inherited.forecast is not None
    assert inherited.forecast.retention_days == 7
    assert inherited.forecast.projected_bytes > override.forecast.projected_bytes


def test_forecast_reports_quota_limited_and_over_quota(tmp_path: Path) -> None:
    """SS-4: current usage and projected growth cross the camera cap states."""
    now = datetime.now(UTC)
    classes = {
        "continuous": MediaClassUsage(
            count=2,
            bytes=1000,
            oldest_at=now - timedelta(days=2),
            newest_at=now,
        )
    }
    over = summarize_usage(
        classes,
        CameraStorageLimits(
            continuous_retention_days=2, export_retention_hours=1, max_storage_gb=0.0000005
        ),
        camera_id="cam1",
        camera_name="Cam 1",
        now=now,
        quota_bytes=500,
    )
    assert over.over_quota is True
    assert "continuous" in over.over_quota_classes
    assert over.forecast is not None and over.forecast.state == "over_quota"

    limited = summarize_usage(
        classes,
        CameraStorageLimits(
            continuous_retention_days=30, export_retention_hours=1, max_storage_gb=0.00001
        ),
        camera_id="cam1",
        camera_name="Cam 1",
        now=now,
        quota_bytes=10000,
    )
    assert limited.forecast is not None and limited.forecast.state == "quota_limited"

    insufficient = summarize_usage(
        {"continuous": MediaClassUsage(count=1, bytes=500, oldest_at=now, newest_at=now)},
        CameraStorageLimits(continuous_retention_days=2, export_retention_hours=1),
        camera_id="cam1",
        camera_name="Cam 1",
        now=now,
    )
    assert insufficient.forecast is not None
    assert insufficient.forecast.state == "insufficient_data"
