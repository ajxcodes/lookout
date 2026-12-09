"""API tests for native discovery and adoption."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.adapters.web.helpers import build_camera_card_data
from lookout.config.schema import CameraConfig, LookoutConfig, RingConfig, StorageConfig, WyzeConfig


class FakeNativeAdapter:
    def __init__(self, devices: list[dict[str, Any]]) -> None:
        self.devices = devices
        self.calls = 0

    async def discover_devices(self) -> list[dict[str, Any]]:
        self.calls += 1
        return list(self.devices)


class FakeManager:
    def __init__(self) -> None:
        self.running = False
        self.streams: dict[str, str | None] = {}
        self.ensured: list[str] = []

    async def ensure_stream(self, camera_id: str, source: str | None = None, **kwargs: Any) -> None:
        self.ensured.append(camera_id)
        self.streams[camera_id] = source

    async def start(self, *args: Any, **kwargs: Any) -> None:
        self.running = True


class FailingManager(FakeManager):
    async def start(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("go2rtc is unavailable")


class FakePoller:
    def __init__(self) -> None:
        self.running = False
        self.config: Any = None

    def start(self) -> None:
        self.running = True


RING_DEVICE = {
    "id": "ring-dev-1",
    "device_api_id": "ring-dev-1",
    "device_id": "hw-1",
    "name": "Front Door",
    "model": "doorbell_2",
    "family": "doorbell",
    "connection_status": "online",
    "native_provider": "ring",
}

SECOND_RING_DEVICE = {
    "id": "ring-dev-2",
    "device_api_id": "ring-dev-2",
    "device_id": "hw-2",
    "name": "Back Yard",
    "model": "stickup_cam",
    "family": "camera",
    "connection_status": "offline",
    "native_provider": "ring",
}

WYZE_DEVICE = {
    "id": "AA:BB:CC:DD:EE:FF",
    "mac": "AA:BB:CC:DD:EE:FF",
    "name": "Mochi Pan",
    "model": "HL_PAN3",
    "native_provider": "wyze",
    "stream_source": "wyze://192.0.2.10?uid=uid&enr=enr&mac=AA:BB:CC:DD:EE:FF",
}


def _config(tmp_path: Path, cameras: list[CameraConfig] | None = None) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        ring=RingConfig(refresh_token="ring-token"),
        wyze=WyzeConfig(refresh_token="wyze-token"),
        cameras=cameras or [],
    )


def _client(
    tmp_path: Path,
    *,
    devices: list[dict[str, Any]] | None = None,
    provider: str = "ring",
    cameras: list[CameraConfig] | None = None,
    manager: FakeManager | None = None,
) -> tuple[TestClient, Any, Path]:
    config_path = tmp_path / "config.yaml"
    config = _config(tmp_path, cameras)
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    adapter = FakeNativeAdapter(devices if devices is not None else [RING_DEVICE])
    setattr(app.state, f"{provider}_native", adapter)
    app.state.native_stream_manager = manager or FakeManager()
    app.state.native_event_poller = None
    app.state.native_poller_factory = lambda: FakePoller()
    return TestClient(app), app, config_path


def _legacy_camera() -> CameraConfig:
    return CameraConfig(
        id="front-porch",
        name="Legacy Porch",
        stream_url="rtsp://legacy.example/front-porch",
    )


def test_discover_exposes_normalized_cameras_and_adopted_flags(tmp_path: Path) -> None:
    """TR-8: discovery keeps raw devices and adds a normalised catalog."""
    client, _app, _path = _client(
        tmp_path,
        devices=[{"id": "dev-1", "native_provider": "fake"}],
        provider="ring",
    )
    client.app.state.ring_native.devices = [{"id": "dev-1", "native_provider": "fake"}]

    response = client.post("/api/native/discover", json={"provider": "ring"})

    assert response.status_code == 200
    body = response.json()
    assert body["devices"] == [{"id": "dev-1", "native_provider": "fake"}]
    assert body["cameras"][0]["id"] == "dev-1"
    assert body["cameras"][0]["adopted"] is False


def test_adopt_persists_camera_and_enables_native_ingestion(tmp_path: Path) -> None:
    """TR-9: adoption persists the camera and enables native ingestion."""
    client, _app, config_path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["native_ingestion"] is True
    assert body["native_device_ids"] == ["ring-dev-1"]
    assert body["persisted"] is True
    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    native = [c for c in written["cameras"] if c.get("native_provider") == "ring"]
    assert len(native) == 1
    assert written["ring"]["native_ingestion"] is True


def test_adopt_is_idempotent_across_requests(tmp_path: Path) -> None:
    """TR-10: two identical adoptions leave one native camera."""
    client, _app, config_path = _client(tmp_path, cameras=[_legacy_camera()])

    payload = {"provider": "ring", "device_ids": ["ring-dev-1"]}
    assert client.post("/api/native/adopt", json=payload).status_code == 200
    assert client.post("/api/native/adopt", json=payload).status_code == 200

    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert len(written["cameras"]) == 2
    native = [c for c in written["cameras"] if c.get("native_device_id") == "ring-dev-1"]
    assert len(native) == 1
    assert written["ring"]["native_device_ids"] == ["ring-dev-1"]


def test_adopt_keeps_legacy_camera_in_persisted_config(tmp_path: Path) -> None:
    """TR-11: adoption never deletes or rewrites a legacy camera."""
    client, _app, config_path = _client(tmp_path, cameras=[_legacy_camera()])

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200
    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert any(camera["id"] == "front-porch" for camera in written["cameras"])
    assert written["cameras"][0]["stream_url"] == "rtsp://legacy.example/front-porch"


def test_adopt_rejects_unknown_device_ids(tmp_path: Path) -> None:
    """TR-12: an id the account does not expose is rejected before writing."""
    client, _app, config_path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["missing-device"]},
    )

    assert response.status_code == 400
    assert "missing-device" in response.json()["detail"]
    assert not config_path.exists()


def test_adopt_rolls_back_in_memory_state_when_persist_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-13: a failed write restores cameras and provider state."""
    client, app, _path = _client(tmp_path, cameras=[_legacy_camera()])

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("lookout.adapters.web.routes.native.atomic_write_config", _boom)

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 500
    assert [camera.id for camera in app.state.config.cameras] == ["front-porch"]
    assert app.state.config.ring.native_ingestion is False


def test_adopt_starts_native_runtime_without_restart(tmp_path: Path) -> None:
    """TR-14: successful activation reports no restart requirement."""
    client, _app, _path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["activation"]["stream_manager_running"] is True
    assert body["activation"]["event_poller_running"] is True
    assert body["restart_required"] is False


def test_adopt_reports_restart_required_when_activation_fails(tmp_path: Path) -> None:
    """TR-15: activation failure is reported without rolling back adoption."""
    client, _app, _path = _client(tmp_path, manager=FailingManager())

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["restart_required"] is True
    assert isinstance(body["activation"]["detail"], str)
    assert body["activation"]["detail"]


def test_setup_finalize_preserves_live_native_state(tmp_path: Path) -> None:
    """TR-16: finalize keeps live native state when the payload omits it."""
    config_path = tmp_path / "config.yaml"
    config = _config(tmp_path)
    config.ring.native_ingestion = True
    config.ring.native_device_ids = ["ring-dev-1"]
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    client = TestClient(app)

    response = client.post(
        "/api/setup/finalize",
        json={
            "cameras": [
                {
                    "id": "front-porch",
                    "name": "Legacy Porch",
                    "stream_url": "rtsp://legacy.example/front-porch",
                }
            ],
            "ring": {"enabled": True},
        },
    )

    assert response.status_code == 200, response.text
    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert written["ring"]["native_ingestion"] is True
    assert written["ring"]["native_device_ids"] == ["ring-dev-1"]


def test_adopt_appends_new_device_ids_without_dropping_existing(tmp_path: Path) -> None:
    """TR-24: adopting a second device unions ids and keeps both cameras."""
    client, _app, config_path = _client(tmp_path, devices=[RING_DEVICE, SECOND_RING_DEVICE])

    assert (
        client.post(
            "/api/native/adopt",
            json={"provider": "ring", "device_ids": ["ring-dev-1"]},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/native/adopt",
            json={"provider": "ring", "device_ids": ["ring-dev-2"]},
        ).status_code
        == 200
    )

    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert written["ring"]["native_device_ids"] == ["ring-dev-1", "ring-dev-2"]
    device_ids = {camera.get("native_device_id") for camera in written["cameras"]}
    assert {"ring-dev-1", "ring-dev-2"} <= device_ids


def test_adopt_works_for_wyze_and_persists_discovered_source(tmp_path: Path) -> None:
    """TR-25: Wyze adoption persists the discovered source, never a secret."""
    client, _app, config_path = _client(
        tmp_path,
        devices=[WYZE_DEVICE],
        provider="wyze",
    )

    response = client.post(
        "/api/native/adopt",
        json={"provider": "wyze", "device_ids": ["AA:BB:CC:DD:EE:FF"]},
    )

    assert response.status_code == 200, response.text
    adopted = response.json()["adopted"]
    assert adopted[0]["native_provider"] == "wyze"
    assert adopted[0]["native_device_id"] == "AA:BB:CC:DD:EE:FF"
    assert adopted[0]["stream_url"].startswith("wyze://")
    written = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert written["wyze"]["native_ingestion"] is True


def test_adopt_rebinds_runtime_to_current_config_after_finalize(tmp_path: Path) -> None:
    """TR-26: a post-finalize adoption rebinds adapters, cameras, and poller."""
    client, app, _path = _client(tmp_path)

    replacement = _config(tmp_path, [])
    app.state.config = replacement

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200, response.text
    assert app.state.ring_native.config is app.state.config.ring
    assert app.state.ring_native.cameras is app.state.config.cameras
    assert app.state.native_event_poller.config is app.state.config


def test_adopt_rejects_logged_out_provider(tmp_path: Path) -> None:
    """A locally logged-out provider must be reauthenticated before adoption."""
    client, app, config_path = _client(tmp_path)
    app.state.config.ring.logged_out = True

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 400
    assert "Reauthenticate" in response.json()["detail"]
    assert not config_path.exists()


# ---------------------------------------------------------------------------
# Per-device display emoji (0.8.6 camera-icon pass)
# ---------------------------------------------------------------------------


def test_adopt_persists_per_device_icons(tmp_path: Path) -> None:
    """TR-23: a per-device icon override lands on the resulting CameraConfig."""
    client, app, _path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": "🦉"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    cameras = {camera.id: camera for camera in app.state.config.cameras}
    assert cameras["front-door"].icon == "🦉" and body["icons_applied"] == {"ring-dev-1": "🦉"}


def test_adopt_without_icons_falls_back_to_inference(tmp_path: Path) -> None:
    """TR-24: omitting icons leaves CameraConfig.icon unset (inference at payload time)."""
    client, app, _path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    camera = next(c for c in app.state.config.cameras if c.native_device_id == "ring-dev-1")
    card = build_camera_card_data(camera)

    assert (
        camera.icon is None
        and card["icon"] == "🚪"
        and card["icon_custom"] is None
        and body["icons_applied"] == {}
    )


def test_adopt_ignores_unknown_icon_ids(tmp_path: Path) -> None:
    """TR-25: icon keys outside the selected, account-known ids never change config."""
    client, app, _path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": "🦉", "ghost-device": "🐶"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    cameras = {camera.id: camera for camera in app.state.config.cameras}
    assert (
        body["icons_applied"] == {"ring-dev-1": "🦉"}
        and body["ignored_icon_ids"] == ["ghost-device"]
        and cameras["front-door"].icon == "🦉"
    )


def test_adopt_blank_icon_clears_existing_override(tmp_path: Path) -> None:
    """TR-26: a blank value on re-adoption clears the persisted override."""
    client, app, _path = _client(tmp_path)

    first = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": "🦉"},
        },
    )
    assert first.status_code == 200, first.text

    response = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": ""},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    cameras = {camera.id: camera for camera in app.state.config.cameras}
    assert cameras["front-door"].icon is None and body["icons_applied"] == {"ring-dev-1": ""}


def test_discovery_catalog_exposes_custom_and_effective_icons(tmp_path: Path) -> None:
    """TR-27: discovery rows carry the raw and effective icon values."""
    adopted = CameraConfig(
        id="front-door",
        name="Front Door",
        stream_url="rtsp://localhost:8554/front-door",
        native_provider="ring",
        native_device_id="ring-dev-1",
        icon="🦉",
    )
    inferred_device = {
        "id": "ring-dev-2",
        "device_api_id": "ring-dev-2",
        "device_id": "hw-2",
        "name": "Side Door",
        "native_provider": "ring",
    }
    client, _app, _path = _client(
        tmp_path,
        devices=[RING_DEVICE, inferred_device],
        cameras=[adopted],
    )

    response = client.post("/api/native/discover", json={"provider": "ring"})
    assert response.status_code == 200, response.text
    entries = {entry["id"]: entry for entry in response.json()["cameras"]}

    custom_entry = entries["ring-dev-1"]
    inferred_entry = entries["ring-dev-2"]
    assert (
        custom_entry["icon_custom"] == "🦉"
        and custom_entry["icon"] == "🦉"
        and inferred_entry["icon_custom"] is None
        and inferred_entry["icon"] == "🚪"
    )


def test_adopt_rejects_overlong_icon_without_mutating_config(tmp_path: Path) -> None:
    """TR-29: overlong icon values are rejected before any config write."""
    client, _app, config_path = _client(tmp_path)

    response = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": "🦉" * 20},
        },
    )

    assert response.status_code == 400 and not config_path.exists()


def test_adopt_omitted_icon_preserves_existing_custom_icon(tmp_path: Path) -> None:
    """TR-30: re-adoption without an icon key keeps the user's custom emoji."""
    client, app, _path = _client(tmp_path)

    first = client.post(
        "/api/native/adopt",
        json={
            "provider": "ring",
            "device_ids": ["ring-dev-1"],
            "icons": {"ring-dev-1": "🦉"},
        },
    )
    assert first.status_code == 200, first.text

    response = client.post(
        "/api/native/adopt",
        json={"provider": "ring", "device_ids": ["ring-dev-1"]},
    )

    assert response.status_code == 200, response.text
    cameras = {camera.id: camera for camera in app.state.config.cameras}
    assert cameras["front-door"].icon == "🦉"
