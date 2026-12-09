"""Unit tests for the pure native discovery/adoption helpers."""

from __future__ import annotations

from typing import Any

from lookout.config.native_adoption import (
    adopt_native_cameras,
    discovery_catalog,
    native_stream_url,
    normalize_discovered_device,
    slugify_camera_id,
    unique_camera_id,
)
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig


def _config(cameras: list[CameraConfig] | None = None) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(base_path="./data"),
        cameras=cameras or [],
    )


def test_normalize_discovered_devices_produces_provider_neutral_catalog() -> None:
    """TR-1: Wyze discovery normalises to the provider-neutral catalog shape."""
    devices = [
        {
            "id": "AA:BB:CC:DD:EE:FF",
            "mac": "AA:BB:CC:DD:EE:FF",
            "name": "Mochi Pan",
            "model": "HL_PAN3",
        }
    ]

    catalog = discovery_catalog("wyze", devices)

    assert catalog[0] == {
        "id": "AA:BB:CC:DD:EE:FF",
        "name": "Mochi Pan",
        "model": "HL_PAN3",
        "family": "HL_PAN3",
        "online": None,
        "connection_status": None,
        "provider": "wyze",
    }


def test_normalize_discovered_devices_maps_ring_connection_state() -> None:
    """TR-2: Ring connection_status is carried through and drives online."""
    devices = [
        {
            "id": "ring-dev-1",
            "device_api_id": "ring-dev-1",
            "device_id": "hw-1",
            "name": "Front Door",
            "model": "doorbell_2",
            "family": "doorbell",
            "connection_status": "online",
        }
    ]

    catalog = discovery_catalog("ring", devices)

    assert catalog[0]["online"] is True
    assert catalog[0]["connection_status"] == "online"
    assert catalog[0]["family"] == "doorbell"


def test_adopt_native_cameras_creates_camera_with_native_identity() -> None:
    """TR-3: adoption creates a camera carrying the native identity."""
    config = _config()
    device = {
        "id": "ring-dev-1",
        "device_api_id": "ring-dev-1",
        "device_id": "hw-1",
        "name": "Front Door",
        "model": "doorbell_2",
        "family": "doorbell",
        "connection_status": "online",
    }

    adopt_native_cameras(config, "ring", [device])

    assert len(config.cameras) == 1
    camera = config.cameras[0]
    assert camera.native_provider == "ring"
    assert camera.native_device_id == "ring-dev-1"
    assert camera.camera_type == "ring"
    assert camera.provider == "ring"
    assert camera.name == "Front Door"
    assert camera.native_model == "doorbell_2"
    assert camera.enabled is True


def test_adopt_native_cameras_accepts_hl_pan3_device_document() -> None:
    """TR-5: adoption has no model allowlist; ``HL_PAN3`` is adopted verbatim."""
    config = _config()
    device = {
        "id": "AA:BB:CC:DD:EE:FF",
        "mac": "AA:BB:CC:DD:EE:FF",
        "name": "Mochi Pan Cam",
        "model": "HL_PAN3",
        "native_provider": "wyze",
        "stream_source": (
            "wyze://192.168.1.60?uid=UPE2UNBNWDFAKE02AB"
            "&enr=mnfNV14qMEFPrcnS%2Fpan3&mac=AA%3ABB%3ACC%3ADD%3AEE%3AFF"
            "&model=HL_PAN3&subtype=hd&dtls=true"
        ),
    }

    outcome = adopt_native_cameras(config, "wyze", [device])

    assert outcome.created == ("mochi-pan-cam",)
    camera = config.cameras[0]
    assert camera.native_model == "HL_PAN3"
    assert camera.native_device_id == "AA:BB:CC:DD:EE:FF"
    assert camera.stream_url == device["stream_source"]
    assert camera.stream_url.startswith("wyze://")


def test_adopt_native_cameras_is_idempotent_by_provider_and_device_id() -> None:
    """TR-4: a second adoption updates the existing camera instead of duplicating."""
    config = _config()
    first_device = {
        "id": "ring-dev-1",
        "device_api_id": "ring-dev-1",
        "device_id": "hw-1",
        "name": "Front Door",
        "model": "doorbell_2",
        "connection_status": "online",
    }
    second_device = {**first_device, "name": "Front Door Renamed"}

    adopt_native_cameras(config, "ring", [first_device])
    outcome = adopt_native_cameras(config, "ring", [second_device])

    assert len(config.cameras) == 1
    assert config.cameras[0].name == "Front Door Renamed"
    assert len(outcome.created) == 0
    assert len(outcome.updated) == 1


def test_adopt_native_cameras_preserves_legacy_cameras() -> None:
    """TR-5: legacy cameras are copied through untouched."""
    legacy = CameraConfig(
        id="front-porch",
        name="Legacy Porch",
        stream_url="rtsp://legacy.example/front-porch",
    )
    before = legacy.model_dump()
    config = _config([legacy])
    device = {
        "id": "ring-dev-1",
        "device_api_id": "ring-dev-1",
        "device_id": "hw-1",
        "name": "Front Door",
        "model": "doorbell_2",
        "connection_status": "online",
    }

    adopt_native_cameras(config, "ring", [device])

    assert {camera.id for camera in config.cameras} == {"front-porch", "front-door"}
    assert legacy.model_dump() == before


def test_adopt_native_cameras_preserves_user_settings_on_update() -> None:
    """TR-6: re-adoption only rewrites identity/name/stream fields."""
    existing = CameraConfig(
        id="front-door",
        name="Old Name",
        stream_url="rtsp://custom.example/front-door",
        native_provider="ring",
        native_device_id="ring-dev-1",
        sensitivity=0.9,
        notifications_muted=True,
    )
    config = _config([existing])
    device = {
        "id": "ring-dev-1",
        "device_api_id": "ring-dev-1",
        "device_id": "hw-1",
        "name": "Front Door Renamed",
        "model": "doorbell_2",
        "connection_status": "online",
    }

    adopt_native_cameras(config, "ring", [device])

    updated = config.cameras[0]
    assert updated.sensitivity == 0.9
    assert updated.notifications_muted is True
    assert updated.name == "Front Door Renamed"
    assert updated.stream_url == "rtsp://custom.example/front-door"


def test_camera_id_slug_is_stable_and_unique_for_collisions() -> None:
    """TR-7: slugs are stable and collision suffixes are deterministic."""
    assert unique_camera_id("front-door", {"front-door"}) == "front-door-2"
    assert slugify_camera_id("Front Door: Main", "ring") == "front-door-main"


def test_ring_stream_url_is_token_free_marker() -> None:
    """Ring identity URLs carry ids only, never a refresh token."""
    device = {"id": "ring-dev-1", "device_api_id": "ring-dev-1", "device_id": "hw-1"}

    source = native_stream_url("ring", device, "front-door")

    assert source == "ring://ring-dev-1?camera_id=ring-dev-1&device_id=hw-1"
    assert "refresh_token" not in source


def test_wyze_stream_url_prefers_discovered_source_and_falls_back_to_placeholder() -> None:
    """Wyze persists the discovered source, else a schema-valid identity placeholder."""
    asserted: dict[str, Any] = {"stream_source": "wyze://192.0.2.10?uid=u&enr=e&mac=m"}
    assert native_stream_url("wyze", asserted, "front-door").startswith("wyze://")

    assert native_stream_url("wyze", {}, "front-door") == "rtsp://localhost:8554/front-door"


def test_normalize_returns_none_without_a_stable_id() -> None:
    """Devices without any stable identity are omitted from the catalog."""
    assert normalize_discovered_device("ring", {"name": "No Id"}) is None
    assert discovery_catalog("ring", [{"name": "No Id"}]) == []
