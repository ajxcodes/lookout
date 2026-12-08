"""Service/route tests for the audited Ring device-settings surface (#83).

The app comes from ``create_app``; the PTZ service is replaced with one wired
to a fake ``DeviceSettingsPort`` so no HTTP leaves the process.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.config_store import AtomicConfigStore
from lookout.adapters.ring_device_settings import (
    RingDeviceSettingsAuthError,
    RingDeviceSettingsError,
)
from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig
from lookout.domain.models import (
    DeviceEventTypes,
    DeviceHealth,
    DeviceInfo,
    MotionProfile,
    MotionProfileWriteResult,
)
from lookout.domain.ptz_service import PtzControlService

DECOY_TOKEN = "SYNTHETIC-NOT-A-REAL-TOKEN"


def _ring_camera(**overrides: Any) -> CameraConfig:
    data: dict[str, Any] = {
        "id": "front-door",
        "name": "Front Door",
        "stream_url": "rtsp://localhost/front-door",
        "native_provider": "ring",
        "native_device_id": "100000001",
    }
    data.update(overrides)
    return CameraConfig(**data)


class FakeDeviceSettings:
    """Records calls and serves configurable typed results or a typed error."""

    def __init__(
        self,
        *,
        device: DeviceInfo | None = None,
        health: DeviceHealth | None = None,
        profile: MotionProfile | None = None,
        event_types: DeviceEventTypes | None = None,
        error: Exception | None = None,
    ) -> None:
        self.device = device or DeviceInfo(
            device_api_id="100000001",
            device_id="synthetic-device-hash",
            name="Synthetic Doorbell",
            connection_status="online",
            metadata={"refresh_token": "<redacted>", "wifi_signal_strength": -42},
        )
        self.health = health or DeviceHealth(
            device_api_id="100000001",
            reachable=True,
            connection_status="online",
            metadata={"refresh_token": "<redacted>"},
        )
        self.profile = profile or MotionProfile(
            device_api_id="100000001",
            supported=True,
            profile={"sensitivity": "standard"},
        )
        self.event_types = event_types or DeviceEventTypes(
            device_api_id="100000001",
            supported=True,
            event_types=["motion", "ding"],
        )
        self.error = error
        self.calls: list[tuple[str, str]] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []

    async def get_device(self, device_id: str) -> DeviceInfo:
        self.calls.append(("get_device", device_id))
        if self.error is not None:
            raise self.error
        return self.device

    async def get_health(self, device_id: str, *, device: DeviceInfo | None = None) -> DeviceHealth:
        self.calls.append(("get_health", device_id))
        if device is not None:
            self.calls.append(("get_health_device", device.device_api_id))
        return self.health

    async def get_motion_profile(self, device_id: str) -> MotionProfile:
        self.calls.append(("get_motion_profile", device_id))
        return self.profile

    async def set_motion_profile(
        self, device_id: str, profile: dict[str, Any]
    ) -> MotionProfileWriteResult:
        self.calls.append(("set_motion_profile", device_id))
        self.writes.append((device_id, dict(profile)))
        if self.error is not None:
            raise self.error
        return MotionProfileWriteResult(
            device_api_id=device_id,
            supported=True,
            profile=dict(profile),
            raw={"status": "ok"},
        )

    async def list_event_types(self, device_id: str) -> DeviceEventTypes:
        self.calls.append(("list_event_types", device_id))
        return self.event_types


def _build_app(
    tmp_path: Path, port: FakeDeviceSettings, *, camera: CameraConfig | None = None
) -> tuple[LookoutConfig, AuditLogger, TestClient]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        cameras=[camera or _ring_camera()],
    )
    config_path = tmp_path / "config.yaml"
    app = create_app(config=config, config_path=config_path)
    audit_logger = AuditLogger(db_path=":memory:")
    app.state.ptz_service = PtzControlService(
        cameras=config.cameras,
        device_settings_adapter=port,
        audit_logger=audit_logger,
        config=config,
        config_store=AtomicConfigStore(config_path),
    )
    return config, audit_logger, TestClient(app)


# ----------------------------------------------------------------------
# TR-18: typed snapshot
# ----------------------------------------------------------------------
def test_ring_settings_route_returns_typed_snapshot(tmp_path: Path) -> None:
    port = FakeDeviceSettings()
    _config, _audit, client = _build_app(tmp_path, port)

    response = client.get("/api/cameras/front-door/ring_settings")

    assert response.status_code == 200
    body = response.json()
    assert body["camera_id"] == "front-door"
    assert body["supported"] is True
    assert body["health"]["reachable"] is True
    assert body["event_types"]["event_types"] == ["motion", "ding"]
    assert ("get_health_device", "100000001") in port.calls
    assert [name for name, _ in port.calls].count("get_device") == 1


# ----------------------------------------------------------------------
# TR-19: non-Ring degradation
# ----------------------------------------------------------------------
def test_ring_settings_route_returns_unsupported_for_non_ring_camera(tmp_path: Path) -> None:
    camera = _ring_camera(
        id="wyze-cam",
        name="Wyze Cam",
        native_provider="wyze",
        native_device_id="AA:BB:CC:DD:EE:FF",
    )
    port = FakeDeviceSettings()
    _config, _audit, client = _build_app(tmp_path, port, camera=camera)

    response = client.get("/api/cameras/wyze-cam/ring_settings")

    assert response.status_code == 200
    assert response.json()["supported"] is False
    assert port.calls == []


# ----------------------------------------------------------------------
# TR-20: audited write
# ----------------------------------------------------------------------
def test_ring_settings_route_patch_writes_and_audits(tmp_path: Path) -> None:
    port = FakeDeviceSettings()
    _config, audit_logger, client = _build_app(tmp_path, port)

    response = client.patch(
        "/api/cameras/front-door/ring_settings",
        json={"motion_sensitivity_profile": {"sensitivity": "high"}},
    )

    assert response.status_code == 200
    assert port.writes == [("100000001", {"sensitivity": "high"})]
    entries = asyncio.run(audit_logger.query(action="ring_motion_profile_set"))
    assert entries[0]["action"] == "ring_motion_profile_set"
    assert entries[0]["details"]["motion_sensitivity_profile"]["sensitivity"] == "high"


# ----------------------------------------------------------------------
# TR-21: error mapping
# ----------------------------------------------------------------------
def test_ring_settings_route_maps_auth_and_upstream_errors(tmp_path: Path) -> None:
    auth_port = FakeDeviceSettings(
        error=RingDeviceSettingsAuthError("auth rejected", reason="auth_rejected")
    )
    _config, _audit, auth_client = _build_app(tmp_path / "auth", auth_port)
    auth_response = auth_client.get("/api/cameras/front-door/ring_settings")
    assert auth_response.status_code == 401

    upstream_port = FakeDeviceSettings(
        error=RingDeviceSettingsError("upstream failed", reason="upstream_failed")
    )
    _config, _audit, upstream_client = _build_app(tmp_path / "upstream", upstream_port)
    upstream_response = upstream_client.get("/api/cameras/front-door/ring_settings")
    assert upstream_response.status_code == 502

    _config, _audit, missing_client = _build_app(tmp_path / "missing", FakeDeviceSettings())
    missing_response = missing_client.get("/api/cameras/unknown-camera/ring_settings")
    assert missing_response.status_code == 404


# ----------------------------------------------------------------------
# TR-22: no token material in either response
# ----------------------------------------------------------------------
def test_ring_settings_route_response_never_contains_token_material(tmp_path: Path) -> None:
    port = FakeDeviceSettings()
    _config, _audit, client = _build_app(tmp_path, port)

    get_response = client.get("/api/cameras/front-door/ring_settings")
    patch_response = client.patch(
        "/api/cameras/front-door/ring_settings",
        json={"motion_sensitivity_profile": {"sensitivity": "high"}},
    )

    for response in (get_response, patch_response):
        assert DECOY_TOKEN not in response.text
        assert "ring:?camera_id=" not in response.text
