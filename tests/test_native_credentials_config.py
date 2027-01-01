"""Tests for native credential routes: persistence, validation, and real connection tests."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig


class FakeNativeAdapter:
    def __init__(self, reachable: bool, error: str | None = None) -> None:
        self.reachable = reachable
        self.error = error
        self.calls = 0

    async def test_connection(self) -> dict[str, Any]:
        self.calls += 1
        return {
            "reachable": self.reachable,
            "provider": "fake",
            "devices": [{"id": "dev-1"}] if self.reachable else [],
            "error": self.error,
        }

    async def discover_devices(self) -> list[dict[str, Any]]:
        return [{"id": "dev-1", "native_provider": "fake"}]


def _client(tmp_path: Path) -> tuple[TestClient, Any]:
    config_path = tmp_path / "nested" / "config.yaml"
    app = create_app(
        config=LookoutConfig(),
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    return TestClient(app), app


def test_credentials_create_persists_real_config_file(tmp_path: Path) -> None:
    client, _app = _client(tmp_path)

    response = client.post(
        "/api/native/credentials",
        json={
            "provider": "wyze",
            "credentials": {"auth_token": "access-token", "refresh_token": "refresh-token"},
        },
    )

    assert response.status_code == 200
    written = yaml.safe_load((tmp_path / "nested" / "config.yaml").read_text())
    assert written["wyze"]["auth_token"] == "access-token"
    assert written["wyze"]["refresh_token"] == "refresh-token"


def test_credentials_reject_invalid_values(tmp_path: Path) -> None:
    client, _app = _client(tmp_path)

    response = client.post(
        "/api/native/credentials",
        json={"provider": "wyze", "credentials": {"not_a_real_field": "x"}},
    )

    assert response.status_code == 400
    assert not (tmp_path / "nested" / "config.yaml").exists()


def test_credentials_update_live_adapter_config_in_place(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    ring_config = app.state.ring_native.config
    wyze_config = app.state.wyze_native.config

    response = client.post(
        "/api/native/credentials",
        json={"ring": {"refresh_token": "new-ring-refresh"}},
    )

    assert response.status_code == 200
    # The adapters keep the same config object, so credentials reach them live.
    assert app.state.ring_native.config is ring_config
    assert app.state.config.ring is ring_config
    assert ring_config.refresh_token == "new-ring-refresh"
    written = yaml.safe_load((tmp_path / "nested" / "config.yaml").read_text())
    assert written["ring"]["refresh_token"] == "new-ring-refresh"

    response = client.post(
        "/api/native/credentials",
        json={"provider": "wyze", "credentials": {"refresh_token": "new-wyze-refresh"}},
    )

    assert response.status_code == 200
    assert app.state.wyze_native.config is wyze_config
    assert app.state.config.wyze is wyze_config
    assert wyze_config.refresh_token == "new-wyze-refresh"
    written = yaml.safe_load((tmp_path / "nested" / "config.yaml").read_text())
    assert written["wyze"]["refresh_token"] == "new-wyze-refresh"


def test_credentials_reject_invalid_nested_block(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    ring_config = app.state.ring_native.config

    response = client.post(
        "/api/native/credentials",
        json={"ring": {"refresh_token": "changed", "not_a_real_field": "x"}},
    )

    assert response.status_code == 400
    # Strict validation happens before any field is copied onto the live object.
    assert ring_config.refresh_token is None
    assert not (tmp_path / "nested" / "config.yaml").exists()


def test_persisted_config_is_owner_only(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file permissions only")

    client, _app = _client(tmp_path)
    response = client.post(
        "/api/native/credentials",
        json={"provider": "ring", "credentials": {"refresh_token": "refresh-token"}},
    )

    assert response.status_code == 200
    path = tmp_path / "nested" / "config.yaml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_credentials_test_uses_adapter_result_not_hardcoded_true(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.wyze_native = FakeNativeAdapter(reachable=False, error="401 Unauthorized")

    response = client.post("/api/native/credentials/test", json={"provider": "wyze"})

    assert response.status_code == 200
    body = response.json()
    assert body["reachable"] is False
    assert body["status"] == "error"
    assert body["error"] == "401 Unauthorized"
    assert app.state.wyze_native.calls == 1


def test_test_connection_checks_both_providers(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.wyze_native = FakeNativeAdapter(reachable=True)
    app.state.ring_native = FakeNativeAdapter(reachable=False, error="expired")

    response = client.post("/api/native/test-connection", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["wyze"]["reachable"] is True
    assert body["ring"]["reachable"] is False
    assert body["ring"]["error"] == "expired"


def test_alias_routes_call_real_handlers(tmp_path: Path) -> None:
    client, _app = _client(tmp_path)

    response = client.post(
        "/api/providers/wyze/native/credentials",
        json={"credentials": {"auth_token": "alias-token"}},
    )

    assert response.status_code == 200
    written = yaml.safe_load((tmp_path / "nested" / "config.yaml").read_text())
    assert written["wyze"]["auth_token"] == "alias-token"


def test_discover_returns_real_provider_devices(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.ring_native = FakeNativeAdapter(reachable=True)

    response = client.post("/api/native/discover", json={"provider": "ring"})

    assert response.status_code == 200
    assert response.json()["devices"] == [{"id": "dev-1", "native_provider": "fake"}]


def test_discover_rejects_unknown_provider(tmp_path: Path) -> None:
    client, _app = _client(tmp_path)

    response = client.post("/api/native/discover", json={"provider": "nope"})

    assert response.status_code == 400


class FakeWyzeDiscovery:
    async def discover_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "AA:BB:CC:DD:EE:FF",
                "mac": "AA:BB:CC:DD:EE:FF",
                "model": "HL_PAN3",
            }
        ]


def test_discover_backfills_native_model_for_matching_camera(tmp_path: Path) -> None:
    """TR-28: discovery persists native_model for the matching Wyze camera only."""
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        cameras=[
            CameraConfig(
                id="mochi_pan_cam",
                name="Mochi Pan",
                stream_url="wyze://?mac=AA:BB:CC:DD:EE:FF&subtype=hd",
                native_provider="wyze",
                native_device_id="AA:BB:CC:DD:EE:FF",
            ),
            CameraConfig(
                id="office_cam",
                name="Office",
                stream_url="wyze://?mac=11:22:33:44:55:66&subtype=hd",
                native_provider="wyze",
                native_device_id="11:22:33:44:55:66",
            ),
        ],
    )
    config_path = tmp_path / "nested" / "config.yaml"
    app = create_app(config=config, config_path=config_path)
    app.state.wyze_native = FakeWyzeDiscovery()
    client = TestClient(app)

    response = client.post("/api/native/discover", json={"provider": "wyze"})

    assert response.status_code == 200
    assert response.json()["models_backfilled"] == 1
    written = yaml.safe_load(config_path.read_text())
    cameras = {camera["id"]: camera for camera in written["cameras"]}
    assert cameras["mochi_pan_cam"]["native_model"] == "HL_PAN3"
    assert cameras["office_cam"]["native_model"] is None


def test_status_reports_configuration_without_network_io(tmp_path: Path) -> None:
    client, _app = _client(tmp_path)

    response = client.get("/api/native/status")

    assert response.status_code == 200
    body = response.json()
    assert body["wyze_native_ingestion"] is False
    assert body["ring_native_ingestion"] is False
    assert body["wyze_configured"] is False
    assert body["ring_configured"] is False
    assert body["stream_manager"] is not None
    assert body["stream_manager"]["running"] is False


def test_native_status_redacts_ring_refresh_token(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.native_stream_manager.streams = {
        "front_door": "ring:?camera_id=123&device_id=abc&refresh_token=SECRET123"
    }

    response = client.get("/api/native/status")

    assert response.status_code == 200
    assert "SECRET123" not in response.text
    assert "refresh_token=[redacted]" in response.text
    stream = response.json()["stream_manager"]["streams"]["front_door"]
    assert "front_door" in response.json()["stream_manager"]["streams"]
    assert "camera_id=123" in stream


def test_native_status_redacts_bridge_refresh_token(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.native_stream_manager.streams = {
        "front_door": (
            "exec:node /app/ring_bridge/index.mjs --camera-id 123 --refresh-token SECRET123"
        )
    }

    response = client.get("/api/native/status")

    assert response.status_code == 200
    assert "SECRET123" not in response.text
    assert "--refresh-token [redacted]" in response.text


def test_native_status_preserves_stream_shape_and_fields(tmp_path: Path) -> None:
    client, app = _client(tmp_path)
    app.state.native_stream_manager.streams = {
        "front_door": "ring:?camera_id=123&device_id=abc&refresh_token=SECRET123",
        "backyard_snapshot": ("ring:?camera_id=456&device_id=def&refresh_token=SECRET456&snapshot"),
    }

    response = client.get("/api/native/status")

    assert response.status_code == 200
    body = response.json()
    assert set(body["stream_manager"]["streams"]) == {"front_door", "backyard_snapshot"}
    assert all(isinstance(v, str) for v in body["stream_manager"]["streams"].values())
    assert isinstance(body["stream_manager"]["running"], bool)
    assert "api_url" in body["stream_manager"]
    assert "binary" in body["stream_manager"]
    assert isinstance(body["ring_configured"], bool)
    assert isinstance(body["wyze_configured"], bool)


def test_native_status_surfaces_per_camera_silence(tmp_path: Path) -> None:
    """TR-11: /api/native/status exposes per-camera silence and split counters."""
    now = datetime.now(UTC)
    cameras = [
        CameraConfig(
            id=camera_id,
            name=camera_id.title(),
            stream_url=f"ring:?camera_id={index}&device_id=abc{index}",
            native_provider="ring",
        )
        for index, camera_id in enumerate(("door", "office"), start=1)
    ]
    status_payload = {
        "running": True,
        "consecutive_failures": 0,
        "cameras": {
            "door": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "last_fetched_at": now.isoformat(),
                "last_ingested_at": now.isoformat(),
                "filtered_stale": 0,
                "filtered_kind": 0,
            },
            "office": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "last_fetched_at": (now - timedelta(minutes=1)).isoformat(),
                "last_ingested_at": (now - timedelta(hours=5)).isoformat(),
                "filtered_stale": 2,
                "filtered_kind": 1,
            },
        },
    }
    poller = SimpleNamespace(
        running=True,
        health=status_payload,
        last_error=None,
        last_success=None,
        last_event_count=0,
        status=lambda: status_payload,
    )
    app = create_app(
        config=LookoutConfig(cameras=cameras),
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "config.yaml",
    )
    app.state.started_at = now - timedelta(hours=6)
    app.state.native_event_poller = poller

    response = TestClient(app).get("/api/native/status")

    assert response.status_code == 200
    body = response.json()
    assert body["event_poller_silent_cameras"] == ["office"]
    assert body["event_poller_camera_silence"]["office"]["silent"] is True
    assert body["event_poller"]["cameras"]["office"]["silent"] is True
    assert body["event_poller_counters"]["filtered_stale"] == 2


def test_native_status_exposes_rtsp_diagnostics_without_secrets(tmp_path: Path) -> None:
    """TR-20: RTSP diagnostics are exposed and the bind error is redacted."""
    client, app = _client(tmp_path)
    manager = app.state.native_stream_manager
    manager.requested_rtsp_port = 8554
    manager.rtsp_port = 19554
    manager.rtsp_port_source = "fallback"
    manager.rtsp_bound = False
    manager.rtsp_port_conflict = True
    manager.last_bind_error = (
        "listen tcp 127.0.0.1:8554: bind: address already in use token=SECRET123"
    )

    response = client.get("/api/native/status")

    assert response.status_code == 200
    body = response.json()["stream_manager"]
    assert body["requested_rtsp_port"] == 8554
    assert body["rtsp_port"] == 19554
    assert body["rtsp_port_source"] == "fallback"
    assert body["rtsp_bound"] is False
    assert body["rtsp_port_conflict"] is True
    assert body["last_bind_error"] is not None
    assert "SECRET123" not in response.text


def test_native_status_reports_go2rtc_consumer_counts(tmp_path: Path) -> None:
    """TR-7: /api/native/status exposes cached per-stream and total consumer counts."""
    client, app = _client(tmp_path)
    manager = app.state.native_stream_manager
    manager.streams = {"office_cam": "wyze://office"}
    manager._consumer_counts = {"office_cam": 7}
    manager._consumer_total = 7

    response = client.get("/api/native/status")

    assert response.status_code == 200
    stream_manager = response.json()["stream_manager"]
    assert stream_manager["consumer_counts"] == {"office_cam": 7}
    assert stream_manager["consumer_total"] == 7
    assert stream_manager["stream_health"]["office_cam"]["consumers"] == 7
