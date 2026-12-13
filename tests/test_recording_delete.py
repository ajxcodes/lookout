"""Recordings day/range preview, delete, archive, and containment (#291)."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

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


@contextmanager
def _client(tmp_path: Path) -> Iterator[tuple[TestClient, Any, Path]]:
    media = tmp_path / "data"
    media.mkdir(parents=True, exist_ok=True)
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(media), max_storage_gb=10.0),
        continuous_recording=ContinuousRecordingConfig(enabled=True, segment_seconds=60),
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://x",
                continuous_recording=True,
            ),
            CameraConfig(
                id="cam2",
                name="Cam 2",
                stream_url="rtsp://x",
                continuous_recording=True,
            ),
        ],
    )
    repository = InMemoryEventRepository()
    app = create_app(config=cfg, repository=repository)
    with TestClient(app) as client:
        yield client, app, media


def _segment(media: Path, camera: str, when: datetime, size: int) -> Path:
    path = media / "continuous" / camera / f"{when:%Y-%m-%d_%H-%M-%S}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _export(
    media: Path,
    camera: str,
    export_id: str,
    start: datetime,
    end: datetime,
    size: int,
) -> Path:
    exports = media / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    path = exports / f"{export_id}.mp4"
    path.write_bytes(b"e" * size)
    write_export_manifest(exports, export_id, camera, start, end, size)
    return path


def _preview(client: TestClient, start: datetime, end: datetime) -> dict[str, Any]:
    response = client.get(
        "/api/recordings/delete/preview",
        params={
            "camera_id": "cam1",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "include_exports": "true",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _run_delete(
    client: TestClient,
    start: datetime,
    end: datetime,
    plan: dict[str, Any],
    mode: str = "delete",
) -> dict[str, Any]:
    created = client.post(
        "/api/recordings/delete",
        json={
            "camera_id": "cam1",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "mode": mode,
            "include_exports": True,
            "confirm": True,
            "expected_digest": plan["digest"],
        },
    )
    assert created.status_code == 202, created.text
    status_url = created.json()["status_url"]
    body = created.json()
    for _ in range(300):
        body = client.get(status_url).json()
        if body["state"] in {"completed", "failed"}:
            break
        time.sleep(0.02)
    assert body["state"] == "completed", body
    return body


def test_preview_and_delete_day_removes_only_selected_segments_and_exports(
    tmp_path: Path,
) -> None:
    """SS-13: only the selected camera's range segments/exports disappear."""
    with _client(tmp_path) as (client, app, media):
        now = datetime.now().astimezone()
        other = _segment(media, "cam2", now - timedelta(hours=2), 111)
        old = _segment(media, "cam1", now - timedelta(hours=2), 222)
        fresh = _segment(media, "cam1", now - timedelta(seconds=5), 333)
        export_path = _export(
            media,
            "cam1",
            "a" * 32,
            now - timedelta(hours=2),
            now - timedelta(hours=1),
            444,
        )
        events = media / "events"
        events.mkdir(parents=True)
        event_clip = events / "cam1_event.mp4"
        event_clip.write_bytes(b"v" * 555)
        app.state.repository._events["evt1"] = CameraEvent(
            id="evt1",
            camera_id="cam1",
            timestamp=now - timedelta(hours=1),
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.LOW,
            summary="event",
            media_uri="/media/events/cam1_event.mp4",
        )

        start = now - timedelta(hours=3)
        end = now
        plan = _preview(client, start, end)
        assert plan["segments"]["count"] == 1
        assert plan["exports"]["count"] == 1
        assert plan["event_clips"] == {"count": 1, "bytes": 555, "protected": True}
        assert plan["digest"].startswith("sha256:")
        assert str(tmp_path) not in str(plan)

        body = _run_delete(client, start, end, plan)
        assert body["result"]["event_media_untouched"] is True
        assert not old.exists()
        assert not export_path.exists()
        assert fresh.exists() and other.exists() and event_clip.exists()


def test_delete_requires_confirmation_and_matching_digest(tmp_path: Path) -> None:
    """SS-14: false confirmation is 400 and a stale digest is 409 with no deletion."""
    with _client(tmp_path) as (client, _app, media):
        now = datetime.now().astimezone()
        old = _segment(media, "cam1", now - timedelta(hours=2), 200)
        start, end = now - timedelta(hours=3), now
        plan = _preview(client, start, end)

        unconfirmed = client.post(
            "/api/recordings/delete",
            json={
                "camera_id": "cam1",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "mode": "delete",
                "confirm": False,
                "expected_digest": plan["digest"],
            },
        )
        assert unconfirmed.status_code == 400
        assert old.exists()

        stale = client.post(
            "/api/recordings/delete",
            json={
                "camera_id": "cam1",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "mode": "delete",
                "confirm": True,
                "expected_digest": "sha256:" + "0" * 64,
            },
        )
        assert stale.status_code == 409
        assert old.exists()

        body = _run_delete(client, start, end, plan)
        assert body["state"] == "completed"
        assert not old.exists()


def test_delete_skips_in_progress_and_changed_files(tmp_path: Path, monkeypatch: Any) -> None:
    """SS-15: a file changed after the accepted preview is skipped, not deleted."""
    with _client(tmp_path) as (client, _app, media):
        now = datetime.now().astimezone()
        first = _segment(media, "cam1", now - timedelta(hours=3), 100)
        second = _segment(media, "cam1", now - timedelta(hours=2), 200)
        start, end = now - timedelta(hours=4), now
        plan = _preview(client, start, end)
        assert plan["segments"]["count"] == 2

        from lookout.adapters.web.routes import recordings as recordings_module
        from lookout.media_deletion import execute_delete_plan

        def wrapped(base: Path, plan_obj: Any, *, mode: str, progress: Any = None) -> Any:
            plan_obj.candidates[0].path.write_bytes(b"y" * 300)
            return execute_delete_plan(base, plan_obj, mode=mode, progress=progress)

        monkeypatch.setattr(recordings_module, "execute_delete_plan", wrapped)
        body = _run_delete(client, start, end, plan)
        reasons = [entry["reason"] for entry in body["result"]["skipped"]]
        assert "changed" in reasons
        assert body["result"]["deleted"]["segments"] == 1
        remaining = [path for path in (media / "continuous" / "cam1").glob("*.mp4")]
        assert len(remaining) == 1
        assert remaining[0] in {first, second}


def test_archive_mode_moves_candidates_into_contained_trash(
    tmp_path: Path,
) -> None:
    """SS-16: archive moves candidates into trash, never touching event media."""
    with _client(tmp_path) as (client, _app, media):
        now = datetime.now().astimezone()
        segment = _segment(media, "cam1", now - timedelta(hours=2), 200)
        export_path = _export(
            media,
            "cam1",
            "c" * 32,
            now - timedelta(hours=2),
            now - timedelta(hours=1),
            100,
        )
        events = media / "events"
        events.mkdir(parents=True)
        event_clip = events / "keep.mp4"
        event_clip.write_bytes(b"v")
        start, end = now - timedelta(hours=3), now
        plan = _preview(client, start, end)
        body = _run_delete(client, start, end, plan, mode="archive")
        result = body["result"]
        assert result["event_media_untouched"] is True
        assert result["archived"]["segments"] == 1
        assert result["archived"]["exports"] == 1
        assert not segment.exists()
        assert not export_path.exists()
        assert event_clip.exists()
        run_dirs = list((media / "trash").iterdir())
        assert len(run_dirs) == 1
        assert (run_dirs[0] / "continuous" / "cam1" / segment.name).exists()
        assert (run_dirs[0] / "exports" / f"{'c' * 32}.mp4").exists()

        usage = client.get("/api/storage/cameras/cam1").json()
        assert usage["classes"]["continuous"]["count"] == 0
        assert usage["classes"]["exports"]["count"] == 0
