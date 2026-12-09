"""Pure discovery normalisation and native-camera adoption helpers.

The REST layer owns authentication, persistence and runtime activation.  This
module owns the provider-neutral identity rules so discovery and adoption can be
tested without FastAPI, YAML, filesystem, or network dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from lookout.config.schema import CameraConfig

_SLUG_RE = re.compile(r"[^a-z0-9]+")

_ONLINE_TRUE = frozenset({"online", "true", "connected", "up", "active"})
_ONLINE_FALSE = frozenset({"offline", "false", "disconnected", "down", "inactive"})


def _first_text(device: Mapping[str, Any], keys: Iterable[str]) -> str | None:
    """Return the first non-empty string/number value for ``keys``."""
    for key in keys:
        value = device.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def stable_device_id(device: Mapping[str, Any]) -> str | None:
    """Return the first stable provider identity for ``device``."""
    return _first_text(device, ("id", "mac", "device_api_id", "device_id"))


def _coerce_online(value: Any) -> bool | None:
    """Coerce a boolean or known status word to ``bool``; never guess numbers."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _ONLINE_TRUE:
            return True
        if text in _ONLINE_FALSE:
            return False
    return None


def normalize_discovered_device(provider: str, device: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a provider-neutral device document, or ``None`` without a stable id."""
    if not isinstance(device, Mapping):
        return None
    device_id = stable_device_id(device)
    if device_id is None:
        return None

    model = _first_text(device, ("model", "product_model"))
    family = _first_text(device, ("family", "kind")) or model
    name = _first_text(device, ("name", "nickname")) or device_id

    online: bool | None = None
    if "online" in device:
        online = _coerce_online(device.get("online"))
    if online is None:
        online = _coerce_online(device.get("connection_status"))
    if online is None and "conn_state" in device:
        online = _coerce_online(device.get("conn_state"))

    raw_status = device.get("connection_status")
    connection_status = raw_status if isinstance(raw_status, str) else None
    stream_source = device.get("stream_source")

    return {
        "id": device_id,
        "name": name,
        "model": model,
        "family": family,
        "online": online,
        "connection_status": connection_status,
        "provider": provider,
        "stream_source": stream_source if isinstance(stream_source, str) else None,
    }


def discovery_catalog(provider: str, devices: Iterable[Any]) -> list[dict[str, Any]]:
    """Normalise discovered devices for the UI, preserving discovery order."""
    catalog: list[dict[str, Any]] = []
    for device in devices:
        normalized = normalize_discovered_device(provider, device)
        if normalized is None:
            continue
        normalized.pop("stream_source", None)
        catalog.append(normalized)
    return catalog


def native_stream_url(provider: str, device: Mapping[str, Any], camera_id: str) -> str:
    """Build a schema-valid, secret-free stream identity for an adopted camera."""
    if provider == "ring":
        api_id = (
            _first_text(device, ("device_api_id", "camera_id", "id"))
            or stable_device_id(device)
            or camera_id
        )
        hardware_id = _first_text(device, ("device_id",)) or api_id
        return (
            f"ring://{quote(api_id, safe='')}"
            f"?camera_id={quote(api_id, safe='')}&device_id={quote(hardware_id, safe='')}"
        )
    stream_source = device.get("stream_source")
    if isinstance(stream_source, str) and stream_source:
        return stream_source
    return f"rtsp://localhost:8554/{camera_id}"


def slugify_camera_id(name: str, provider: str) -> str:
    """Slugify a discovery name into a camera id with a provider prefix fallback."""
    slug = _SLUG_RE.sub("-", str(name or "").lower()).strip("-")
    return slug or f"{provider}-camera"


def unique_camera_id(base: str, existing_ids: Iterable[str]) -> str:
    """Return ``base`` unless taken, else append ``-2``, ``-3``, ..."""
    taken = {str(value) for value in existing_ids}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


def _identity_provider(camera: CameraConfig) -> str:
    return str(getattr(camera, "native_provider", "") or "").lower()


def find_native_camera(config: Any, provider: str, device_id: str) -> CameraConfig | None:
    """Return the configured camera with the same ``(provider, device_id)`` pair."""
    target_provider = str(provider or "").lower()
    target_device = str(device_id)
    for camera in getattr(config, "cameras", None) or []:
        candidate: CameraConfig = camera
        if _identity_provider(candidate) != target_provider:
            continue
        if str(getattr(candidate, "native_device_id", "") or "") == target_device:
            return candidate
    return None


@dataclass(frozen=True)
class AdoptionOutcome:
    """Result of adopting a set of discovered devices."""

    created: tuple[str, ...]
    updated: tuple[str, ...]
    cameras: tuple[CameraConfig, ...]
    native_device_ids: tuple[str, ...]


def _should_refresh_stream_url(camera: CameraConfig) -> bool:
    """Return whether the configured URL is generated rather than a user override."""
    url = str(getattr(camera, "stream_url", "") or "")
    if not url:
        return True
    if url.startswith(("wyze://", "ring://", "ring:")):
        return True
    return url == f"rtsp://localhost:8554/{camera.id}"


def _normalize_icon(value: Any) -> str | None:
    """Trim a per-device emoji override; blank/non-string values mean "no override"."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def adopt_native_cameras(
    config: Any,
    provider: str,
    devices: Iterable[Any],
    *,
    enabled: bool = True,
    icons: Mapping[str, str] | None = None,
) -> AdoptionOutcome:
    """Create or update native cameras for ``devices`` and replace the list in place.

    ``icons`` is an optional per-device display-emoji override map keyed by the
    discovered device id. A present (possibly blank) value sets or clears the
    resulting camera icon; an absent key leaves an existing icon untouched.
    """
    provider_id = str(provider or "").lower()
    icon_overrides: Mapping[str, str] = icons or {}
    new_cameras = list(getattr(config, "cameras", None) or [])
    created: list[str] = []
    updated: list[str] = []
    adopted: list[CameraConfig] = []
    device_ids: list[str] = []

    for raw_device in devices:
        normalized = normalize_discovered_device(provider_id, raw_device)
        if normalized is None:
            continue
        device_id = str(normalized["id"])
        if device_id not in device_ids:
            device_ids.append(device_id)

        existing = find_native_camera(config, provider_id, device_id)
        if existing is None:
            for candidate in new_cameras:
                if (
                    _identity_provider(candidate) == provider_id
                    and str(getattr(candidate, "native_device_id", "") or "") == device_id
                ):
                    existing = candidate
                    break

        if existing is not None:
            camera_id = str(existing.id)
            updates: dict[str, Any] = {
                "name": normalized["name"],
                "camera_type": provider_id,
                "provider": provider_id,
                "native_provider": provider_id,
                "native_device_id": device_id,
                "native_model": normalized.get("model"),
                "enabled": enabled,
            }
            if _should_refresh_stream_url(existing):
                updates["stream_url"] = native_stream_url(provider_id, normalized, camera_id)
            if device_id in icon_overrides:
                updates["icon"] = _normalize_icon(icon_overrides[device_id])
            replacement = existing.model_copy(update=updates)
            index = new_cameras.index(existing)
            new_cameras[index] = replacement
            updated.append(camera_id)
            adopted.append(replacement)
            continue

        camera_id = unique_camera_id(
            slugify_camera_id(normalized["name"], provider_id),
            (str(camera.id) for camera in new_cameras),
        )
        camera = CameraConfig(
            id=camera_id,
            name=normalized["name"],
            stream_url=native_stream_url(provider_id, normalized, camera_id),
            camera_type=provider_id,
            provider=provider_id,
            native_provider=provider_id,
            native_device_id=device_id,
            native_model=normalized.get("model"),
            enabled=enabled,
            icon=_normalize_icon(icon_overrides.get(device_id)),
        )
        new_cameras.append(camera)
        created.append(camera_id)
        adopted.append(camera)

    config.cameras[:] = new_cameras
    return AdoptionOutcome(
        created=tuple(created),
        updated=tuple(updated),
        cameras=tuple(adopted),
        native_device_ids=tuple(device_ids),
    )
