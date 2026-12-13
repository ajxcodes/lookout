"""Path containment, symlink, sibling-root, and export-id security (#291)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.sqlite.retention import MediaRetentionWorker
from lookout.adapters.storage_service import StorageService
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    LookoutConfig,
    StorageConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.media_inventory import write_export_manifest


def _client(tmp_path: Path) -> tuple[TestClient, Any, Path]:
    media = tmp_path / "data"
    media.mkdir(parents=True, exist_ok=True)
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(media), max_storage_gb=10.0),
        continuous_recording=ContinuousRecordingConfig(enabled=True),
        cameras=[
            CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x", continuous_recording=True)
        ],
    )
    app = create_app(config=cfg, repository=InMemoryEventRepository())
    return TestClient(app), app, media


def test_delete_rejects_traversal_symlink_and_sibling_root(tmp_path: Path) -> None:
    """SS-17: a symlink or sibling-root file is never a candidate or deleted."""
    client, _app, media = _client(tmp_path)
    now = datetime.now(UTC)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    sibling = tmp_path / "sibling" / "keep.mp4"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(b"sibling")
    segdir = media / "continuous" / "cam1"
    segdir.mkdir(parents=True)
    link = segdir / f"{(now - timedelta(hours=2)):%Y-%m-%d_%H-%M-%S}.mp4"
    link.symlink_to(outside)
    real = segdir / f"{(now - timedelta(hours=1)):%Y-%m-%d_%H-%M-%S}.mp4"
    real.write_bytes(b"x" * 10)
    stamp = (now - timedelta(hours=1)).timestamp()
    os.utime(real, (stamp, stamp))

    preview = client.get(
        "/api/recordings/delete/preview",
        params={
            "camera_id": "cam1",
            "start": (now - timedelta(days=2)).isoformat(),
            "end": now.isoformat(),
        },
    )
    assert preview.status_code == 200, preview.text
    assert "outside" not in preview.text and "sibling" not in preview.text
    assert preview.json()["segments"]["count"] == 1

    bad_camera = client.get("/api/recordings/delete/preview", params={"camera_id": "../cam1"})
    assert bad_camera.status_code == 400
    assert outside.exists() and sibling.exists()


def test_export_delete_requires_valid_id_and_containment(tmp_path: Path) -> None:
    """SS-18: only exports/<hex>.mp4 and its manifest are deletable."""
    client, _app, media = _client(tmp_path)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    exports = media / "exports"
    exports.mkdir(parents=True)
    export_id = "d" * 32
    export_path = exports / f"{export_id}.mp4"
    export_path.write_bytes(b"export")
    write_export_manifest(
        exports,
        export_id,
        "cam1",
        datetime.now(UTC) - timedelta(hours=1),
        datetime.now(UTC),
        6,
    )

    bad = client.delete("/api/recordings/exports/../outside")
    assert bad.status_code in (404, 400)
    assert outside.exists()

    deleted = client.delete(f"/api/recordings/exports/{export_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"state": "deleted"}
    assert not export_path.exists()
    assert not (exports / f"{export_id}.json").exists()
    assert outside.exists()


def test_retention_and_export_sweeps_do_not_follow_outside_symlinks(
    tmp_path: Path,
) -> None:
    """SS-19: sweeps skip symlinked/outside paths but still delete in-root files."""
    now = datetime.now(UTC)
    media = tmp_path / "data"
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")

    continuous = media / "continuous" / "cam1"
    continuous.mkdir(parents=True)
    linked_segment = continuous / "linked.mp4"
    linked_segment.symlink_to(outside)
    real_segment = continuous / "real.mp4"
    real_segment.write_bytes(b"x" * 10)
    old = now.timestamp() - 10 * 86400
    os.utime(real_segment, (old, old))

    exports = media / "exports"
    exports.mkdir(parents=True)
    linked_export = exports / "linked.mp4"
    linked_export.symlink_to(outside)
    stale_export = exports / "stale.mp4"
    stale_export.write_bytes(b"e" * 10)
    os.utime(stale_export, (old, old))

    service = StorageService(
        config=StorageConfig(base_path=str(media), max_storage_gb=10.0),
        repository=InMemoryEventRepository(),
        continuous_config=ContinuousRecordingConfig(
            enabled=True, retention_days=1, export_retention_hours=1
        ),
    )
    asyncio.run(service.sweep_continuous())
    asyncio.run(service.sweep_exports())
    assert outside.exists()
    assert not real_segment.exists()
    assert not stale_export.exists()

    # Event retention worker keeps the same containment rule with a root wired.
    db_path = tmp_path / "events.db"
    repo = SqliteEventRepository(db_path=db_path)
    events_dir = media / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    inside = events_dir / "inside.mp4"
    inside.write_bytes(b"inside")
    linked_event = events_dir / "linked-event.mp4"
    linked_event.symlink_to(outside)
    old_moment = now - timedelta(days=30)
    asyncio.run(
        repo.save(
            CameraEvent(
                id="evt-in",
                camera_id="cam1",
                timestamp=old_moment,
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="inside",
                media_uri="/media/events/inside.mp4",
            )
        )
    )
    asyncio.run(
        repo.save(
            CameraEvent(
                id="evt-link",
                camera_id="cam1",
                timestamp=old_moment,
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="linked",
                media_uri="/media/events/linked-event.mp4",
            )
        )
    )
    worker = MediaRetentionWorker(
        repository=repo,
        routine_retention_days=1,
        critical_retention_days=1,
        base_path=media,
    )
    result = asyncio.run(worker.purge_expired(now=now))
    assert result.files_deleted == 1
    assert not inside.exists()
    assert outside.exists()
    assert linked_event.is_symlink()
