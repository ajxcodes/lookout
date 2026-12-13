"""Storage inventory/override API and over-quota surface (#291)."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    LookoutConfig,
    StorageConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.media_inventory import write_export_manifest


def _app(tmp_path: Path) -> tuple[TestClient, Any, Path]:
    media = tmp_path / "data"
    media.mkdir(parents=True, exist_ok=True)
    config_path = tmp_path / "config.yaml"
    cfg = LookoutConfig(
        storage=StorageConfig(
            base_path=str(media),
            database_path=str(tmp_path / "data" / "lookout.db"),
            max_storage_gb=10.0,
        ),
        continuous_recording=ContinuousRecordingConfig(
            enabled=True, segment_seconds=60, max_storage_gb=10.0
        ),
        cameras=[
            CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x", continuous_recording=True),
            CameraConfig(id="cam2", name="Cam 2", stream_url="rtsp://x", continuous_recording=True),
        ],
    )
    repository = InMemoryEventRepository()
    app = create_app(config=cfg, repository=repository, config_path=config_path)
    recorder = ContinuousRecorderService(config=cfg, cameras=cfg.cameras, storage_base_path=media)
    app.state.continuous_recorder = recorder
    return TestClient(app), app, media


def _segment(media: Path, camera: str, when: datetime, size: int) -> Path:
    path = media / "continuous" / camera / f"{when:%Y-%m-%d_%H-%M-%S}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def test_camera_storage_endpoint_matches_filesystem_and_db(tmp_path: Path) -> None:
    """SS-10: inventory totals match files/manifests/DB and hide host paths."""
    client, app, media = _app(tmp_path)
    now = datetime.now(UTC)
    _segment(media, "cam1", now - timedelta(hours=2), 100)
    _segment(media, "cam1", now - timedelta(hours=1), 200)
    exports = media / "exports"
    exports.mkdir(parents=True)
    export_id = "e" * 32
    (exports / f"{export_id}.mp4").write_bytes(b"e" * 250)
    write_export_manifest(exports, export_id, "cam1", now - timedelta(hours=1), now, 250)
    (exports / "legacy.mp4").write_bytes(b"l" * 40)
    events = media / "events"
    events.mkdir(parents=True)
    (events / "clip.mp4").write_bytes(b"v" * 300)
    app.state.repository._events["evt1"] = CameraEvent(
        id="evt1",
        camera_id="cam1",
        timestamp=now - timedelta(minutes=10),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="event",
        media_uri="/media/events/clip.mp4",
    )

    response = client.get("/api/storage/cameras")
    assert response.status_code == 200, response.text
    body = response.json()
    cam1 = next(camera for camera in body["cameras"] if camera["camera_id"] == "cam1")
    assert cam1["classes"]["continuous"]["count"] == 2
    assert cam1["classes"]["continuous"]["bytes"] == 300
    assert cam1["classes"]["exports"]["count"] == 1
    assert cam1["classes"]["exports"]["bytes"] == 250
    assert cam1["classes"]["event_clips"]["count"] == 1
    assert cam1["classes"]["event_clips"]["bytes"] == 300
    assert body["unattributed_exports"] == {"count": 1, "bytes": 40}
    assert str(tmp_path) not in response.text


def test_camera_override_patch_validates_persists_and_clears(tmp_path: Path) -> None:
    """SS-11: PATCH validates caps, persists config.yaml, and null clears inheritance."""
    client, _app_obj, _media = _app(tmp_path)
    config_path = tmp_path / "config.yaml"

    updated = client.patch("/api/storage/cameras/cam1", json={"max_segments": 2, "max_exports": 3})
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["limits"]["max_segments"] == 2
    assert body["limits"]["max_exports"] == 3
    assert "max_segments: 2" in config_path.read_text(encoding="utf-8")

    over_cap = client.patch("/api/storage/cameras/cam1", json={"max_storage_gb": 999.0})
    assert over_cap.status_code == 422

    unknown = client.patch("/api/storage/cameras/cam1", json={"unknown_field": 1})
    assert unknown.status_code == 422

    cleared = client.patch("/api/storage/cameras/cam1", json={"max_segments": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["limits"]["max_segments"] is None
    assert cleared.json()["retention"]["max_exports"] == 3


def test_recordings_status_and_health_expose_over_quota(tmp_path: Path) -> None:
    """SS-12: a tiny camera cap surfaces over_quota in status, inventory, and health."""
    client, _app_obj, media = _app(tmp_path)
    now = datetime.now(UTC)
    _segment(media, "cam1", now - timedelta(seconds=5), 5000)

    patched = client.patch("/api/storage/cameras/cam1", json={"max_storage_gb": 0.000001})
    assert patched.status_code == 200, patched.text
    assert patched.json()["over_quota"] is True

    inventory = client.get("/api/storage/cameras/cam1").json()
    assert inventory["over_quota"] is True
    assert "continuous" in inventory["over_quota_classes"]

    status = client.get("/api/recordings/status").json()
    assert status["cam1"]["over_quota"] is True
    assert status["cam1"]["storage"]["over_quota"] is True

    health = client.get("/health")
    assert health.status_code == 200, health.text
    payload = health.json()
    assert payload["checks"]["storage"]["ok"] is False
    assert "storage_over_quota:cam1" in payload["reasons"]
    assert payload["status"] == "degraded"
