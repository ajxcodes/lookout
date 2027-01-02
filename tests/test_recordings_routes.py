"""Tests for continuous recordings REST routes."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.recording_export import ExportResult
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    LookoutConfig,
    StorageConfig,
)


def _make_app(tmp_path: Path, continuous: ContinuousRecordingConfig | None = None):
    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(media)),
        continuous_recording=continuous or ContinuousRecordingConfig(),
    )
    cfg.cameras = [
        CameraConfig(id="cam1", name="cam1", stream_url="rtsp://x", continuous_recording=True)
    ]
    app = create_app(config=cfg, repository=InMemoryEventRepository())
    recorder = ContinuousRecorderService(config=cfg, cameras=cfg.cameras, storage_base_path=media)
    app.state.continuous_recorder = recorder
    return app, media


def _write_segment(media: Path, name: str, payload: bytes = b"x" * 100) -> Path:
    seg = media / "continuous" / "cam1" / name
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(payload)
    return seg


def test_list_continuous_segments_by_camera_date(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    seg = media / "continuous" / "cam1" / "2026" / "11" / "19" / "12-00-00.mp4"
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"x" * 100)
    client = TestClient(app)
    response = client.get(
        "/api/recordings/segments", params={"camera_id": "cam1", "date": "2026-11-19"}
    )
    assert response.status_code == 200 and isinstance(response.json()["segments"], list)


def test_list_segments_returns_time_order_gaps_and_relative_paths(tmp_path: Path) -> None:
    continuous = ContinuousRecordingConfig(enabled=True, segment_seconds=60)
    app, media = _make_app(tmp_path, continuous)
    for name in ("2026-12-11_10-03-00.mp4", "2026-12-11_10-00-00.mp4", "2026-12-11_10-01-00.mp4"):
        _write_segment(media, name)

    client = TestClient(app)
    response = client.get(
        "/api/recordings/segments",
        params={"camera_id": "cam1", "date": "2026-12-11"},
    )
    body = response.json()

    assert body["count"] == 3
    assert [row["start"] for row in body["segments"]] == sorted(
        row["start"] for row in body["segments"]
    )
    assert "segment_path" not in body["segments"][0]
    gaps = body["coverage"]["gaps"]
    assert len(gaps) == 1
    start = datetime.fromisoformat(gaps[0]["start"])
    end = datetime.fromisoformat(gaps[0]["end"])
    assert (end - start).total_seconds() == 60
    assert str(tmp_path) not in response.text


def test_segments_play_through_media_route(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    _write_segment(media, "2026-12-11_10-00-00.mp4", b"segment-bytes")
    client = TestClient(app)

    body = client.get(
        "/api/recordings/segments",
        params={"camera_id": "cam1", "date": "2026-12-11"},
    ).json()
    segment = body["segments"][0]
    assert segment["media_uri"] == "/media/continuous/cam1/2026-12-11_10-00-00.mp4"
    media_response = client.get(segment["media_uri"])
    assert media_response.status_code == 200
    assert media_response.content == b"segment-bytes"

    from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

    repo = app.state.repository
    event = CameraEvent(
        id="evt1",
        camera_id="cam1",
        timestamp=datetime.now().astimezone(),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="test",
    )
    import asyncio

    asyncio.run(repo.save(event))
    response = client.post(
        "/api/recordings/attach",
        json={"segment_path": str(media / "continuous" / "cam1" / "2026-12-11_10-00-00.mp4")},
    )
    assert response.status_code == 200
    assert response.json()["media_uri"].startswith("/media/events/")
    assert str(tmp_path) not in response.text


def test_rejects_camera_and_path_traversal_with_400(tmp_path: Path) -> None:
    app, _media = _make_app(tmp_path)
    client = TestClient(app)

    response = client.get("/api/recordings/segments", params={"camera_id": "../cam1"})
    assert response.status_code == 400

    response = client.post("/api/recordings/attach", json={"segment_path": "/etc/hosts"})
    assert response.status_code == 400
    assert response.json()["detail"] == "segment path outside allowed directory"


def test_export_rejects_overlong_range_with_configured_cap(tmp_path: Path) -> None:
    continuous = ContinuousRecordingConfig(enabled=True, export_max_range_seconds=60)
    app, _media = _make_app(tmp_path, continuous)
    client = TestClient(app)
    response = client.post(
        "/api/recordings/exports",
        json={
            "camera_id": "cam1",
            "start": "2026-12-11T00:00:00",
            "end": "2026-12-11T00:02:00",
        },
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "cap" in detail and "60" in detail


def test_export_rejects_over_budget_range_with_configured_budget(tmp_path: Path) -> None:
    continuous = ContinuousRecordingConfig(enabled=True, export_max_bytes=1024)
    app, media = _make_app(tmp_path, continuous)
    _write_segment(media, "2026-12-11_10-00-00.mp4", b"a" * 2048)
    _write_segment(media, "2026-12-11_10-01-00.mp4", b"b" * 2048)
    client = TestClient(app)
    response = client.post(
        "/api/recordings/exports",
        json={
            "camera_id": "cam1",
            "start": "2026-12-11T10:00:00",
            "end": "2026-12-11T10:01:30",
        },
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "budget" in detail and "1024" in detail


def test_export_status_lifecycle_running_ready_expired(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path, ContinuousRecordingConfig(enabled=True))
    _write_segment(media, "2026-12-11_10-00-00.mp4")
    exports = media / "exports"

    class FakeExporter:
        available = True

        async def export(self, camera_id, spans, start, end):  # noqa: ANN001
            exports.mkdir(parents=True, exist_ok=True)
            path = exports / "fake.mp4"
            path.write_bytes(b"export")
            return ExportResult(
                path=path,
                size=path.stat().st_size,
                range_seconds=(end - start).total_seconds(),
            )

    app.state.recording_exporter = FakeExporter()
    client = TestClient(app)
    response = client.post(
        "/api/recordings/exports",
        json={
            "camera_id": "cam1",
            "start": "2026-12-11T10:00:10",
            "end": "2026-12-11T10:00:40",
        },
    )
    assert response.status_code == 202
    created = response.json()
    assert created["state"] == "running"
    export_id = created["export_id"]

    body = created
    for _ in range(100):
        body = client.get(f"/api/recordings/exports/{export_id}").json()
        if body["state"] == "ready":
            break
        time.sleep(0.02)
    assert body["state"] == "ready"
    assert body["download_url"]
    assert body["media_uri"].startswith("/media/exports/")

    deleted = client.delete(f"/api/recordings/exports/{export_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"state": "deleted"}
    missing = client.get(f"/api/recordings/exports/{export_id}")
    assert missing.status_code == 404
    assert missing.json()["state"] == "expired"


def test_recording_states_unsupported_and_empty(tmp_path: Path) -> None:
    base = tmp_path / "state"
    base.mkdir(parents=True, exist_ok=True)
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(base)),
        continuous_recording=ContinuousRecordingConfig(enabled=True),
        cameras=[
            CameraConfig(id="ring1", name="Ring", stream_url="ring://1", provider="ring"),
            CameraConfig(id="cam1", name="Cam", stream_url="rtsp://x"),
        ],
    )
    client = TestClient(create_app(config=cfg, repository=InMemoryEventRepository()))
    ring = client.get("/api/recordings/segments", params={"camera_id": "ring1"}).json()
    assert ring["recording"]["supported"] is False and ring["recording"]["reason"]
    empty = client.get("/api/recordings/segments", params={"camera_id": "cam1"}).json()
    assert empty["recording"]["enabled"] is True and empty["recording"]["state"] == "empty"
    assert empty["segments"] == [] and empty["count"] == 0


def test_attach_segment_to_event_copies_file(tmp_path: Path) -> None:
    from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

    app, media = _make_app(tmp_path)
    seg = media / "continuous" / "cam1" / "2026" / "11" / "19" / "12-00-00.mp4"
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"x" * 100)

    repo = app.state.repository
    event = CameraEvent(
        id="evt1",
        camera_id="cam1",
        timestamp=datetime.now().astimezone(),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="test",
    )
    import asyncio as _a

    _a.run(repo.save(event))

    client = TestClient(app)
    response = client.post(
        "/api/recordings/attach",
        json={"segment_path": str(seg), "event_id": "evt1"},
    )
    assert response.status_code == 200
    updated = _a.run(repo.get_by_id("evt1"))
    assert updated.media_uri.startswith("/media/events/")
    assert (media / "events" / Path(updated.media_uri).name).exists()
    assert Path(seg).exists()


def test_recorder_status_endpoint(tmp_path: Path) -> None:
    app, _media = _make_app(tmp_path)
    client = TestClient(app)
    response = client.get("/api/recordings/status")
    assert response.status_code == 200 and "cam1" in response.json()


def test_continuous_status_exposes_recovery_fields(tmp_path: Path) -> None:
    app, _media = _make_app(tmp_path)
    recorder = app.state.continuous_recorder
    client = TestClient(app)

    fresh = client.get("/api/continuous/status").json()["cam1"]
    assert fresh["restart_count"] == 0
    assert fresh["next_retry_at"] is None
    assert fresh["last_recovery_at"] is None

    recorder._state["cam1"].update(
        {
            "restart_count": 3,
            "next_retry_at": "2027-01-01T00:00:05+00:00",
            "last_recovery_at": "2027-01-01T00:00:01+00:00",
        }
    )
    status = client.get("/api/continuous/status").json()["cam1"]
    assert status["restart_count"] == 3
    assert status["next_retry_at"] == "2027-01-01T00:00:05+00:00"
    assert status["last_recovery_at"] == "2027-01-01T00:00:01+00:00"
