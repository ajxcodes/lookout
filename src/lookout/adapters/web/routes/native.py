"""REST API endpoints for native ingestion credentials, discovery, and status."""

from __future__ import annotations

import contextlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from lookout.adapters.native_stream_manager import (
    consumer_diagnostics,
    redact_error,
    rtsp_diagnostics,
)
from lookout.adapters.runtime_health import camera_silence
from lookout.adapters.web.helpers import build_camera_card_data, infer_camera_icon
from lookout.config.native_adoption import (
    adopt_native_cameras,
    discovery_catalog,
    find_native_camera,
    normalize_discovered_device,
)
from lookout.config.schema import RingConfig, RuntimeHealthConfig, WyzeConfig
from lookout.providers.config_io import atomic_write_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/native", tags=["native"])

_EVENT_COUNTERS = (
    "fetched",
    "deduped",
    "filtered",
    "filtered_stale",
    "filtered_kind",
    "ingested",
    "dropped",
)


def _event_poller_counters(poller_status: Any) -> dict[str, int]:
    """Aggregate per-camera event counters from a poller status snapshot."""
    result = {counter: 0 for counter in _EVENT_COUNTERS}
    if not isinstance(poller_status, dict):
        return result
    for key in ("cameras", "health", "per_camera"):
        container = poller_status.get(key)
        if not isinstance(container, dict):
            continue
        for health in container.values():
            if isinstance(health, dict):
                for counter in _EVENT_COUNTERS:
                    result[counter] += int(health.get(counter) or 0)
        break
    return result


class NativeCredentialsRequest(BaseModel):
    provider: str | None = Field(default=None, description="Provider id (wyze/ring)")
    credentials: dict[str, Any] | None = Field(default=None, description="Credential payload")
    native_ingestion: bool | None = Field(default=None, description="Enable native ingestion")
    wyze: dict[str, Any] | None = None
    ring: dict[str, Any] | None = None


class NativeAdoptRequest(BaseModel):
    provider: str = Field(..., description="Provider id (wyze/ring)")
    device_ids: list[str] = Field(
        default_factory=list, description="Discovered device ids to adopt"
    )
    enabled: bool = Field(default=True, description="Whether the adopted cameras start enabled")
    icons: dict[str, str] | None = Field(
        default=None,
        description="Optional per-device display emoji overrides keyed by discovered device id",
    )


def _persist_config(request: Request) -> None:
    """Persist the active config, creating parent directories as needed."""
    active_config = getattr(request.app.state, "config", None)
    config_path = getattr(request.app.state, "config_path", None)
    if active_config is None or not config_path:
        return
    path = Path(config_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(active_config.model_dump(mode="json"), sort_keys=False),
            encoding="utf-8",
        )
        # The file carries cloud refresh tokens, so keep it owner-only.
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("Failed to persist native credentials to %s: %s", path, exc)


def _merge_validated(config: Any, updates: dict[str, Any], model: type[Any]) -> Any:
    """Validate a merge of ``updates`` into ``config`` without mutating it.

    Returns a fully validated model instance. Callers are responsible for copying
    the validated fields onto the original object when identity must be preserved
    (see :func:`_update_in_place`).
    """
    merged = {**config.model_dump(), **updates}
    return model.model_validate(merged)


def _update_in_place(existing: Any, updates: dict[str, Any], model: type[Any]) -> Any:
    """Validate merged values, then copy them onto the live config object.

    Native adapters (``app.state.wyze_native`` / ``app.state.ring_native``) hold a
    reference to these config objects, so replacing the object would leave them
    running with stale credentials. Copying field-by-field preserves identity.
    """
    if existing is None:
        return model.model_validate(updates)
    validated = _merge_validated(existing, updates, model)
    for name in type(existing).model_fields:
        setattr(existing, name, getattr(validated, name))
    return existing


def _apply_payload(active_config: Any, payload: dict[str, Any] | None) -> None:
    """Apply credential/nested-block updates through strict model validation."""
    if active_config is None or not isinstance(payload, dict):
        return

    provider = payload.get("provider")
    credentials = payload.get("credentials")
    if isinstance(credentials, dict) and credentials:
        target = str(provider or "").lower()
        if target == "wyze":
            active_config.wyze = _update_in_place(active_config.wyze, credentials, WyzeConfig)
        elif target == "ring":
            active_config.ring = _update_in_place(active_config.ring, credentials, RingConfig)

    for section, model in (("wyze", WyzeConfig), ("ring", RingConfig)):
        block = payload.get(section)
        if isinstance(block, dict) and block:
            setattr(
                active_config,
                section,
                _update_in_place(getattr(active_config, section), block, model),
            )

    native_ingestion = payload.get("native_ingestion")
    if isinstance(native_ingestion, bool):
        active_config.wyze.native_ingestion = native_ingestion
        active_config.ring.native_ingestion = native_ingestion


def _coerce_request(payload: Any) -> NativeCredentialsRequest | None:
    if payload is None:
        return None
    if isinstance(payload, NativeCredentialsRequest):
        return payload
    if isinstance(payload, dict):
        return NativeCredentialsRequest(**payload)
    return None


def _build_adapter(request: Request, provider: str, credentials: dict[str, Any] | None) -> Any:
    """Build a temporary adapter from supplied credentials."""
    from lookout.adapters.ring_native import RingNativeAdapter
    from lookout.adapters.wyze_native import WyzeNativeAdapter

    state = request.app.state
    manager = getattr(state, "native_stream_manager", None)
    active_config = getattr(state, "config", None)
    if provider == "wyze":
        base = getattr(active_config, "wyze", None) or WyzeConfig()
        config = _merge_validated(base, credentials, WyzeConfig) if credentials else base
        return WyzeNativeAdapter(
            config=config,
            stream_manager=manager,
            cameras=(getattr(active_config, "cameras", None) or []),
        )
    if provider == "ring":
        base = getattr(active_config, "ring", None) or RingConfig()
        config = _merge_validated(base, credentials, RingConfig) if credentials else base
        return RingNativeAdapter(
            config=config,
            stream_manager=manager,
            cameras=(getattr(active_config, "cameras", None) or []),
        )
    raise HTTPException(status_code=400, detail=f"Unknown native provider '{provider}'")


def _resolve_adapter(request: Request, provider: str, credentials: dict[str, Any] | None) -> Any:
    """Use the app-state adapter when possible, else build a temporary one."""
    if not credentials:
        adapter = getattr(request.app.state, f"{provider}_native", None)
        if adapter is not None:
            return adapter
    return _build_adapter(request, provider, credentials)


def _normalize_result(provider: str, result: dict[str, Any]) -> dict[str, Any]:
    reachable = bool(result.get("reachable"))
    return {
        "status": "ok" if reachable else "error",
        "reachable": reachable,
        "provider": provider,
        "devices": list(result.get("devices") or []),
        "error": result.get("error"),
    }


@router.post("/credentials")
async def create_or_update_credentials(
    request: Request, payload: NativeCredentialsRequest | None = None
) -> dict[str, Any]:
    active_config = getattr(request.app.state, "config", None)
    data: dict[str, Any] = payload.model_dump() if payload is not None else {}
    try:
        _apply_payload(active_config, data)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors()) from exc
    _persist_config(request)
    return {"status": "ok", "result": "ok"}


async def _test_provider(
    request: Request, provider: str, credentials: dict[str, Any] | None
) -> dict[str, Any]:
    try:
        adapter = _resolve_adapter(request, provider, credentials)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors()) from exc
    try:
        result = await adapter.test_connection()
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller
        return {
            "status": "error",
            "reachable": False,
            "provider": provider,
            "devices": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
    return _normalize_result(provider, result)


@router.post("/credentials/test")
async def test_native_credentials(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = payload or {}
    provider = data.get("provider")
    credentials = data.get("credentials")
    if not provider:
        return {
            "wyze": await _test_provider(request, "wyze", credentials),
            "ring": await _test_provider(request, "ring", credentials),
        }
    return await _test_provider(request, str(provider).lower(), credentials)


@router.post("/test-connection")
async def test_native_connection(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    return await test_native_credentials(request, payload)


@router.post("/discover")
async def native_discover(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = payload or {}
    provider = str(data.get("provider") or "").lower()
    if provider not in ("wyze", "ring"):
        raise HTTPException(status_code=400, detail="provider must be 'wyze' or 'ring'")
    credentials = data.get("credentials")
    try:
        adapter = _resolve_adapter(request, provider, credentials)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=exc.errors()) from exc
    try:
        devices = await adapter.discover_devices()
    except Exception as exc:  # noqa: BLE001 - surfaced as a provider error
        raise HTTPException(
            status_code=502,
            detail=redact_error(exc),
        ) from exc
    models_backfilled = _backfill_native_models(request, provider, devices)
    catalog = discovery_catalog(provider, devices)
    active_config = getattr(request.app.state, "config", None)
    for entry in catalog:
        adopted_camera = None
        if active_config is not None:
            adopted_camera = find_native_camera(active_config, provider, entry["id"])
        entry["adopted"] = adopted_camera is not None
        if adopted_camera is not None:
            card = build_camera_card_data(adopted_camera)
            entry["icon"] = card["icon"]
            entry["icon_custom"] = card["icon_custom"]
        else:
            entry["icon"] = infer_camera_icon(entry["name"])
            entry["icon_custom"] = None
    return {
        "status": "ok",
        "provider": provider,
        "devices": devices,
        "cameras": catalog,
        "models_backfilled": models_backfilled,
    }


@router.post("/adopt")
async def native_adopt(request: Request, payload: NativeAdoptRequest) -> dict[str, Any]:
    """Adopt discovered native devices into the configuration and start ingestion."""
    provider = str(payload.provider or "").lower()
    if provider not in ("wyze", "ring"):
        raise HTTPException(status_code=400, detail="provider must be 'wyze' or 'ring'")

    device_ids: list[str] = []
    for raw_id in payload.device_ids or []:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise HTTPException(
                status_code=400,
                detail="device_ids must be a non-empty list of non-empty strings",
            )
        if raw_id not in device_ids:
            device_ids.append(raw_id)
    if not device_ids:
        raise HTTPException(
            status_code=400,
            detail="device_ids must be a non-empty list of non-empty strings",
        )

    from lookout.adapters.web.app import activate_native_runtime, rebind_native_runtime

    rebind_native_runtime(request.app)

    active_config = getattr(request.app.state, "config", None)
    if active_config is None:
        raise HTTPException(status_code=400, detail="No active configuration")
    provider_cfg = getattr(active_config, provider, None)
    if provider_cfg is None:
        raise HTTPException(status_code=400, detail=f"Unknown native provider '{provider}'")
    if bool(getattr(provider_cfg, "logged_out", False)):
        raise HTTPException(
            status_code=400,
            detail=(f"{provider.title()} is logged out. Reauthenticate before adopting cameras."),
        )

    adapter = _resolve_adapter(request, provider, None)
    try:
        devices = await adapter.discover_devices()
    except Exception as exc:  # noqa: BLE001 - surfaced as a provider error
        raise HTTPException(status_code=502, detail=redact_error(exc)) from exc

    normalized: list[dict[str, Any]] = []
    devices_by_id: dict[str, dict[str, Any]] = {}
    for device in devices:
        entry = normalize_discovered_device(provider, device)
        if entry is not None:
            normalized.append(entry)
            devices_by_id.setdefault(entry["id"], device)
    account_ids = {entry["id"] for entry in normalized}
    unknown = [device_id for device_id in device_ids if device_id not in account_ids]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown device id(s) for {provider}: {', '.join(unknown)}",
        )

    # Normalize per-device emoji overrides. Only selected, account-known ids are
    # applied; anything else is ignored (never a 400, never a config change).
    applied_icons: dict[str, str] = {}
    ignored_icon_ids: set[str] = set()
    for raw_key, raw_value in (payload.icons or {}).items():
        key = str(raw_key).strip()
        if not isinstance(raw_value, str):
            raise HTTPException(
                status_code=422,
                detail="icons values must be strings",
            )
        value = raw_value.strip()
        if len(value) > 16:
            raise HTTPException(
                status_code=400,
                detail=f"Emoji override for '{key}' exceeds 16 characters",
            )
        if key in device_ids and key in account_ids:
            applied_icons[key] = value
        else:
            ignored_icon_ids.add(key)

    # Pass the raw (already account-validated) device documents so the pure
    # helper can read Ring's hardware device_id and Wyze's stream_source.
    selected = [devices_by_id[device_id] for device_id in device_ids]

    old_cameras = list(active_config.cameras)
    old_ingestion = bool(getattr(provider_cfg, "native_ingestion", False))
    old_ids = list(getattr(provider_cfg, "native_device_ids", []) or [])
    config_path = getattr(request.app.state, "config_path", None)
    persisted = False

    try:
        outcome = adopt_native_cameras(
            active_config, provider, selected, enabled=payload.enabled, icons=applied_icons
        )
        provider_cfg.native_ingestion = True
        merged_ids = list(old_ids)
        for device_id in outcome.native_device_ids:
            if device_id not in merged_ids:
                merged_ids.append(device_id)
        provider_cfg.native_device_ids = merged_ids
        if config_path:
            atomic_write_config(active_config, config_path)
            persisted = True
    except Exception as exc:  # noqa: BLE001 - rolled back and reported
        active_config.cameras[:] = old_cameras
        provider_cfg.native_ingestion = old_ingestion
        provider_cfg.native_device_ids = old_ids
        raise HTTPException(status_code=500, detail=redact_error(exc)) from exc

    try:
        activation = await activate_native_runtime(request.app)
    except Exception as exc:  # noqa: BLE001 - adoption stays persisted
        manager = getattr(request.app.state, "native_stream_manager", None)
        activation = {
            "stream_manager_running": bool(getattr(manager, "running", False)),
            "event_poller_running": False,
            "restart_required": True,
            "detail": redact_error(exc),
        }

    adopted = [
        {
            "camera_id": camera.id,
            "native_device_id": camera.native_device_id,
            "native_provider": camera.native_provider,
            "name": camera.name,
            "stream_url": camera.stream_url,
            "created": camera.id in outcome.created,
        }
        for camera in outcome.cameras
    ]
    restart_required = bool(activation.get("restart_required"))
    return {
        "status": "adopted",
        "provider": provider,
        "adopted": adopted,
        "cameras": [camera.model_dump(mode="json") for camera in outcome.cameras],
        "native_ingestion": bool(getattr(provider_cfg, "native_ingestion", False)),
        "native_device_ids": list(getattr(provider_cfg, "native_device_ids", []) or []),
        "persisted": persisted,
        "activation": activation,
        "restart_required": restart_required,
        "icons_applied": applied_icons,
        "ignored_icon_ids": sorted(ignored_icon_ids),
    }


def _backfill_native_models(request: Request, provider: str, devices: list[dict[str, Any]]) -> int:
    """Persist discovered product models onto matching configured Wyze cameras."""
    if provider != "wyze":
        return 0
    active_config = getattr(request.app.state, "config", None)
    cameras = getattr(active_config, "cameras", None) or []
    discovered: dict[str, str] = {}
    for device in devices:
        if not isinstance(device, dict):
            continue
        mac = device.get("mac") or device.get("id")
        model = device.get("model")
        if mac and model:
            discovered[str(mac)] = str(model)
    backfilled = 0
    for camera in cameras:
        if str(getattr(camera, "native_provider", "") or "").lower() != "wyze":
            continue
        device_id = str(getattr(camera, "native_device_id", "") or "")
        if not device_id or getattr(camera, "native_model", None):
            continue
        model = discovered.get(device_id)
        if not model:
            continue
        camera.native_model = model
        backfilled += 1
    if backfilled:
        _persist_config(request)
    return backfilled


@router.get("/status")
async def native_status(request: Request) -> dict[str, Any]:
    active_config = getattr(request.app.state, "config", None)
    manager = getattr(request.app.state, "native_stream_manager", None)
    wyze_cfg = getattr(active_config, "wyze", None)
    ring_cfg = getattr(active_config, "ring", None)
    stream_manager: dict[str, Any] | None = None
    if manager is not None:
        from lookout.adapters.web.app import _redact_source

        consumer_snapshot = consumer_diagnostics(manager)
        stream_health: dict[str, Any] = {}
        if hasattr(manager, "stream_health"):
            for cam_id in getattr(manager, "streams", {}) or {}:
                try:
                    health = manager.stream_health(cam_id)
                except Exception:  # noqa: BLE001 - status must never fail
                    continue
                stream_health[str(cam_id)] = {
                    key: health.get(key)
                    for key in (
                        "status",
                        "classification",
                        "error",
                        "codecs",
                        "consecutive_failures",
                        "retry_after_seconds",
                        "consumers",
                        "recommendation",
                    )
                }
                stream_health[str(cam_id)]["consumers"] = consumer_snapshot["consumer_counts"].get(
                    str(cam_id), 0
                )
        stream_manager = {
            "running": bool(getattr(manager, "running", False)),
            "api_url": getattr(manager, "api_url", None),
            "streams": {
                name: _redact_source(source)
                for name, source in (getattr(manager, "streams", {}) or {}).items()
            },
            "binary": getattr(manager, "binary_path", None),
            "stream_health": stream_health,
            **rtsp_diagnostics(manager),
            "consumer_counts": consumer_snapshot["consumer_counts"],
            "consumer_total": consumer_snapshot["consumer_total"],
        }
    poller = getattr(request.app.state, "native_event_poller", None)
    # #64: auth state + per-camera auth-required list.
    health = getattr(poller, "health", None) if poller is not None else None
    logged_out = {
        "wyze": bool(getattr(wyze_cfg, "logged_out", False)),
        "ring": bool(getattr(ring_cfg, "logged_out", False)),
    }
    auth_required_cameras = []
    for cam in getattr(active_config, "cameras", []) if active_config else []:
        native_provider = str(getattr(cam, "native_provider", "") or "").lower()
        if native_provider in ("wyze", "ring") and logged_out.get(native_provider):
            auth_required_cameras.append(str(getattr(cam, "id", "")))
    # Collector: per-camera failure/error detail from the poller.
    poller_status = None
    if poller is not None:
        try:
            raw = poller.status() if callable(getattr(poller, "status", None)) else None
            if raw is not None and hasattr(raw, "__await__"):
                raw = await raw
            poller_status = raw
        except Exception:  # noqa: BLE001
            poller_status = None
    event_poller_last_error = getattr(poller, "last_error", None)
    if callable(event_poller_last_error):
        event_poller_last_error = None
    event_poller_last_success = getattr(poller, "last_success", None)
    if callable(event_poller_last_success):
        event_poller_last_success = None
    event_poller_last_event_count = getattr(poller, "last_event_count", 0)
    if callable(event_poller_last_event_count):
        event_poller_last_event_count = 0
    # Collect per-camera errors for convenience.
    event_poller_errors: list[str] = []
    event_poller_errors_by_camera: dict[str, Any] = {}
    if isinstance(poller_status, dict):
        for container_key in ("cameras", "health", "per_camera"):
            container = poller_status.get(container_key)
            if isinstance(container, dict):
                for cam_id, camera_health in container.items():
                    if isinstance(camera_health, dict) and camera_health.get("last_error"):
                        event_poller_errors.append(str(camera_health["last_error"]))
                        event_poller_errors_by_camera[str(cam_id)] = camera_health.get("last_error")

    # Per-camera ingestion silence (issue #176): derive the same state the
    # runtime-health probe uses, from the poller's per-camera timestamps.
    runtime_health_cfg = getattr(active_config, "runtime_health", None)
    silence_threshold = getattr(runtime_health_cfg, "max_camera_silence_seconds", None)
    if not isinstance(silence_threshold, (int, float)) or float(silence_threshold) <= 0:
        silence_threshold = RuntimeHealthConfig().max_camera_silence_seconds
    threshold_seconds = float(silence_threshold)
    cameras_by_id = {
        str(getattr(camera, "id", "")): camera
        for camera in (getattr(active_config, "cameras", None) or [])
    }
    paused_providers: set[str] = set()
    if isinstance(poller_status, dict):
        paused_providers = {
            str(provider).lower() for provider in (poller_status.get("paused_providers") or [])
        }
    if isinstance(health, dict):
        paused_providers |= {
            str(provider).lower() for provider in (health.get("paused_providers") or [])
        }
    poller_cameras: dict[str, dict[str, Any]] = {}
    if isinstance(poller_status, dict):
        poller_container = poller_status.get("cameras")
        if isinstance(poller_container, dict):
            poller_cameras = {
                str(cam_id): cam_health
                for cam_id, cam_health in poller_container.items()
                if isinstance(cam_health, dict)
            }
    silence_now = datetime.now(UTC)
    silence_started_at = getattr(request.app.state, "started_at", None)
    camera_silence_states: dict[str, dict[str, Any]] = {}
    for cam_id, cam_health in poller_cameras.items():
        camera = cameras_by_id.get(cam_id)
        provider = (
            str(getattr(camera, "native_provider", "") or "").lower() if camera is not None else ""
        )
        applies = provider in ("wyze", "ring") and provider not in paused_providers
        camera_silence_states[cam_id] = camera_silence(
            cam_id,
            cam_health,
            now=silence_now,
            started_at=silence_started_at,
            threshold_seconds=threshold_seconds,
            applies=applies,
        )
    if isinstance(poller_status, dict) and camera_silence_states:
        enriched_status = dict(poller_status)
        for container_key in ("cameras", "health", "per_camera"):
            container = enriched_status.get(container_key)
            if not isinstance(container, dict):
                continue
            enriched_container: dict[str, Any] = {}
            for cam_id, cam_health in container.items():
                entry = dict(cam_health) if isinstance(cam_health, dict) else cam_health
                state = camera_silence_states.get(str(cam_id))
                if isinstance(entry, dict) and state is not None:
                    entry.update(state)
                enriched_container[cam_id] = entry
            enriched_status[container_key] = enriched_container
        for cam_id, state in camera_silence_states.items():
            entry = enriched_status.get(cam_id)
            if isinstance(entry, dict):
                merged = dict(entry)
                merged.update(state)
                enriched_status[cam_id] = merged
        poller_status = enriched_status
    silent_cameras = [
        cam_id for cam_id, state in camera_silence_states.items() if state.get("silent")
    ]
    return {
        "status": "ok",
        "wyze_native_ingestion": bool(getattr(wyze_cfg, "native_ingestion", False)),
        "ring_native_ingestion": bool(getattr(ring_cfg, "native_ingestion", False)),
        "wyze_configured": bool(
            not logged_out["wyze"]
            and (
                getattr(wyze_cfg, "auth_token", None)
                or getattr(wyze_cfg, "refresh_token", None)
                or getattr(wyze_cfg, "email", None)
            )
        ),
        "ring_configured": bool(
            not logged_out["ring"]
            and (getattr(ring_cfg, "refresh_token", None) or getattr(ring_cfg, "auth_token", None))
        ),
        "logged_out": logged_out,
        "auth_required_cameras": auth_required_cameras,
        "stream_manager": stream_manager,
        "event_poller_running": bool(getattr(poller, "running", False)),
        "event_poller_consecutive_failures": (
            int(health.get("consecutive_failures", 0)) if isinstance(health, dict) else 0
        ),
        "event_poller": poller_status,
        "event_poller_last_error": event_poller_last_error,
        "event_poller_last_success": event_poller_last_success,
        "event_poller_last_event_count": event_poller_last_event_count,
        "event_poller_errors": event_poller_errors,
        "event_poller_errors_by_camera": event_poller_errors_by_camera,
        "event_poller_silent_cameras": silent_cameras,
        "event_poller_camera_silence": camera_silence_states,
        "event_poller_camera_silence_threshold_seconds": threshold_seconds,
        "event_poller_counters": _event_poller_counters(poller_status),
    }


native_alias_router = APIRouter()


@native_alias_router.post("/credentials/native")
async def alias_credentials_native(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    return await create_or_update_credentials(request, _coerce_request(payload))


@native_alias_router.post("/settings/native-credentials")
async def alias_settings_native_credentials(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    return await create_or_update_credentials(request, _coerce_request(payload))


@native_alias_router.post("/providers/wyze/native/credentials")
async def alias_wyze_native_credentials(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    data = dict(payload or {})
    data.setdefault("provider", "wyze")
    return await create_or_update_credentials(request, _coerce_request(data))
