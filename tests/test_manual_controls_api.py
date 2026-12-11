"""Integration tests for manual camera controls and settings."""

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig
from lookout.domain.ptz_service import PtzControlService


@pytest.fixture
def config(tmp_path) -> LookoutConfig:
    return LookoutConfig(
        system_name="Manual Controls Test",
        storage=StorageConfig(base_path=str(tmp_path / "data")),
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://localhost:8554/cam1",
            ),
        ],
    )


def test_manual_snapshot_endpoint(config) -> None:
    """TR-18: Manual snapshot endpoint returns 200."""
    app = create_app(config=config)
    app.state.api_key = "test-key"
    app.state.continuous_recorder = _BufferedRecorder(b"\xff\xd8buffered-jpeg\xff\xd9")
    client = TestClient(app)
    response = client.post("/api/cameras/cam1/snapshot", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200


def test_manual_record_endpoint(config, tmp_path) -> None:
    """TR-19: Manual record endpoint returns 200."""
    clip = tmp_path / "manual-record.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
    app = create_app(config=config)
    app.state.api_key = "test-key"
    app.state.continuous_recorder = _BufferedRecorder(b"", clip)
    client = TestClient(app)
    response = client.post("/api/cameras/cam1/record", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200


def test_patch_camera_settings_persisted(config) -> None:
    """TR-20: PATCH camera settings persists enabled=False."""
    app = create_app(config=config)
    app.state.api_key = "test-key"
    client = TestClient(app)
    response = client.patch(
        "/api/cameras/cam1/settings",
        json={"enabled": False},
        headers={"X-API-Key": "test-key"},
    )
    assert response.status_code == 200
    assert response.json()["enabled"] is False


class _FakeVideoRecorder:
    async def capture_snapshot(self, camera_id: str) -> str:
        return f"/tmp/{camera_id}.jpg"

    async def record_clip(self, camera_id: str, duration: float) -> str:
        return f"/tmp/{camera_id}.mp4"


@pytest.mark.asyncio
async def test_manual_controls_audit_entry(config) -> None:
    """TR-21: Manual control creates audit entry with manual_ action."""
    audit_logger = AuditLogger(db_path=":memory:")
    cam = config.cameras[0]
    service = PtzControlService(
        cameras=[cam],
        audit_logger=audit_logger,
        video_recorder=_FakeVideoRecorder(),
    )
    await service.capture_snapshot("cam1")
    audit_entries = await audit_logger.query()
    audit_entry = audit_entries[0]
    assert audit_entry["action"].startswith("manual_")


def test_patch_camera_notification_granularity_persisted(tmp_path) -> None:
    """TR-1: Verify PATCH /api/cameras/{id}/settings persists notification granularity."""
    from fastapi.testclient import TestClient

    from lookout.adapters.web.app import create_app
    from lookout.config.schema import CameraConfig, LookoutConfig

    cfg = LookoutConfig(
        cameras=[CameraConfig(id="porch", name="Porch", stream_url="rtsp://localhost/porch")]
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        response = client.patch(
            "/api/cameras/porch/settings",
            json={
                "notifications_enabled": True,
                "notification_min_threat": "MEDIUM",
                "notification_event_types": ["person", "ding"],
                "notify_pass1": True,
                "notify_pass2": False,
            },
        )
    assert response.status_code == 200
    assert response.json()["camera"]["notifications_enabled"] is True


class _BufferedRecorder:
    def __init__(self, frame: bytes, clip: object | None = None) -> None:
        self._frame = frame
        self._clip = clip

    def latest_frame(self, _camera_id: str) -> bytes:
        return self._frame

    def clip_window(self, *_args, **_kwargs):
        return self._clip

    def window_policy(self):
        from types import SimpleNamespace

        return SimpleNamespace(pre_seconds=5.0, post_seconds=5.0)


def test_snapshot_uses_buffered_frame_when_available(config) -> None:
    app = create_app(config=config)
    app.state.api_key = "test-key"
    app.state.continuous_recorder = _BufferedRecorder(b"\xff\xd8buffered-jpeg\xff\xd9")
    client = TestClient(app)
    response = client.post("/api/cameras/cam1/snapshot", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
    assert response.json()["result"]["source"] == "buffer"


def test_record_uses_buffered_window_when_available(config, tmp_path) -> None:
    clip = tmp_path / "buffered-clip.mp4"
    clip.write_bytes(b"fake-mp4")
    app = create_app(config=config)
    app.state.api_key = "test-key"
    app.state.continuous_recorder = _BufferedRecorder(b"", clip)
    client = TestClient(app)
    response = client.post("/api/cameras/cam1/record", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
    assert response.json()["result"]["source"] == "buffer"


def test_patch_rejects_continuous_recording_for_ring_camera(tmp_path) -> None:
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "data")),
        cameras=[
            CameraConfig(
                id="ring1",
                name="Ring",
                stream_url="ring://1",
                provider="ring",
            )
        ],
    )
    app = create_app(config=cfg)
    app.state.api_key = "test-key"
    client = TestClient(app)
    response = client.patch(
        "/api/cameras/ring1/settings",
        json={"continuous_recording": True},
        headers={"X-API-Key": "test-key"},
    )
    assert response.status_code == 400
