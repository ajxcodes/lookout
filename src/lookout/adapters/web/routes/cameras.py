"""REST API endpoints for camera discovery, snapshot serving, and WebRTC metadata."""

import asyncio
import contextlib
import inspect
import logging
import os
import secrets
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError, field_validator

from lookout.adapters.audio_capability import resolve_camera_audio_candidates
from lookout.adapters.ring_device_settings import (
    RingDeviceSettingsAuthError,
    RingDeviceSettingsError,
    RingDeviceSettingsNotFoundError,
)
from lookout.adapters.web.camera_diagnostics import (
    build_camera_diagnostics,
    redact_diagnostic_text,
)
from lookout.adapters.web.errors import http_exception_from
from lookout.adapters.web.helpers import (
    build_camera_card_data,
    continuous_recording_support,
    infer_camera_icon,
)
from lookout.adapters.web.manual_capture import CaptureResult, ManualCaptureService
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import QuietHoursWindowConfig, resolve_record_audio
from lookout.domain.acoustic import resolve_audio_classification_enabled
from lookout.domain.models import PUSH_SETTING_KEYS
from lookout.domain.notification_filters import normalize_notification_categories
from lookout.domain.sd_coverage import MAX_EPOCH_SECONDS
from lookout.domain.timezones import normalize_timezone_name, timezone_status
from lookout.providers import config_io

atomic_write_config = config_io.atomic_write_config
_ORIGINAL_ATOMIC_WRITE_CONFIG = config_io.atomic_write_config

__all__ = ["TINY_JPEG", "build_camera_card_data", "infer_camera_icon", "router"]

router = APIRouter(tags=["cameras"])

logger = logging.getLogger(__name__)

# Only non-secret, presentation-ready fields are copied from the monitor's
# per-camera snapshot into the camera card. Error text, stream URLs, and token
# counters never leave the health payload through this route.
_CAMERA_HEALTH_FIELDS = (
    "last_event_at",
    "last_event_age_seconds",
    "consecutive_failures",
    "retry_after_seconds",
    "backoff_active",
    "silent",
    "status",
)

# Valid 1x1 pixel baseline JPEG binary (633 bytes) for placeholder/idle snapshot delivery
TINY_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00\x05\x03\x04\x04\x04\x03\x05\x04\x04\x04\x05\x05\x05\x06\x07\x0c"
    b"\x08\x07\x07\x07\x07\x0f\x0b\x0b\t\x0c\x11\x0f\x12\x12\x11\x0f\x11\x11\x13\x16\x1c"
    b'\x17\x13\x14\x1a\x15\x11\x11\x18!\x18\x1a\x1d\x1d\x1f\x1f\x1f\x13\x17"$"\x1e$\x1c'
    b"\x1e\x1f\x1e\xff\xdb\x00C\x01\x05\x05\x05\x07\x06\x07\x0e\x08\x08\x0e\x1e\x14\x11\x14"
    b"\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e"
    b"\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e"
    b'\x1e\x1e\x1e\x1e\x1e\x1e\x1e\x1e\xff\xc0\x00\x11\x08\x00\x01\x00\x01\x03\x01"\x00'
    b"\x02\x11\x01\x03\x11\x01\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xc4"
    b"\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04\x04\x00\x00\x01}\x01\x02"
    b'\x03\x00\x04\x11\x05\x12!1A\x06\x13Qa\x07"q\x142\x81\x91\xa1\x08#B\xb1\xc1\x15R'
    b"\xd1\xf0$3br\x82\t\n\x16\x17\x18\x19\x1a%&'()*456789:CDEFGHIJSTUVWXYZcdefghij"
    b"stuvwxyz\x83\x84\x85\x86\x87\x88\x89\x8a\x92\x93\x94\x95\x96\x97\x98\x99\x9a\xa2"
    b"\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4"
    b"\xc5\xc6\xc7\xc8\xc9\xca\xd2\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe1\xe2\xe3\xe4\xe5"
    b"\xe6\xe7\xe8\xe9\xea\xf1\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xc4\x00\x1f\x01"
    b"\x00\x03\x01\x01\x01\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x01\x02\x03"
    b"\x04\x05\x06\x07\x08\t\n\x0b\xff\xc4\x00\xb5\x11\x00\x02\x01\x02\x04\x04\x03\x04"
    b'\x07\x05\x04\x04\x00\x01\x02w\x00\x01\x02\x03\x11\x04\x05!1\x06\x12AQ\x07aq\x13"'
    b"2\x81\x08\x14B\x91\xa1\xb1\xc1\t#3R\xf0\x15br\xd1\n\x16$4\xe1%\xf1\x17\x18\x19\x1a"
    b"&'()*56789:CDEFGHIJSTUVWXYZcdefghijstuvwxyz\x82\x83\x84\x85\x86\x87\x88\x89\x8a"
    b"\x92\x93\x94\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3"
    b"\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca\xd2\xd3\xd4\xd5"
    b"\xd6\xd7\xd8\xd9\xda\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9\xea\xf2\xf3\xf4\xf5\xf6\xf7"
    b"\xf8\xf9\xfa\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00?\x00\xf9^\x8a(\xafH"
    b"\xe5?\xff\xd9"
)


@router.get("/cameras")
async def list_cameras(request: Request) -> dict[str, Any]:
    """Retrieve all configured camera feeds with status, icons, and stream badges."""
    config = request.app.state.config
    if config is None or not hasattr(config, "cameras"):
        return {"cameras": []}

    from lookout.adapters.web.app import _redact_source

    auth_required_cameras = []
    for section_name in ("wyze", "ring"):
        section = getattr(config, section_name, None)
        if section is not None and getattr(section, "logged_out", False):
            auth_required_cameras.append(section_name)
    recorder = getattr(request.app.state, "continuous_recorder", None)
    snapshot = getattr(request.app.state, "runtime_health_snapshot", None)
    snapshot_cameras = snapshot.get("cameras") if isinstance(snapshot, dict) else None
    continuous_config = getattr(config, "continuous_recording", None)
    continuous_enabled = bool(getattr(continuous_config, "enabled", False))
    tz_status = timezone_status(config)
    detector = getattr(request.app.state, "audio_capability_detector", None)
    snapshot_fn = getattr(detector, "snapshot", None)
    cameras = []
    for cam in config.cameras:
        audio_capability: dict[str, Any] | None = None
        if callable(snapshot_fn):
            try:
                cached = snapshot_fn(cam.id)
                if isinstance(cached, dict):
                    audio_capability = dict(cached)
            except Exception:  # noqa: BLE001 - card capability is best effort
                audio_capability = None
        buffer_frames: int | None = None
        if recorder is not None:
            try:
                buffer_frames = int((recorder.buffer_stats(cam.id) or {}).get("frames", 0))
            except Exception:  # noqa: BLE001 - buffer status is best effort
                buffer_frames = None
        card = build_camera_card_data(
            cam,
            auth_required=str(getattr(cam, "native_provider", "") or "").lower()
            in auth_required_cameras,
            buffer_frames=buffer_frames,
            continuous_enabled=continuous_enabled,
            timezone_status=tz_status,
            record_audio_effective=resolve_record_audio(cam, config),
            audio_capability=audio_capability,
        )
        if isinstance(snapshot_cameras, dict):
            cam_health = snapshot_cameras.get(cam.id)
            if isinstance(cam_health, dict):
                card["health"] = {
                    key: cam_health.get(key) for key in _CAMERA_HEALTH_FIELDS if key in cam_health
                }
        if card.get("stream_url"):
            card["stream_url"] = _redact_source(card["stream_url"])
        cameras.append(card)
    return {"cameras": cameras}


@router.delete("/cameras/{camera_id}")
@router.delete("/v1/cameras/{camera_id}")
async def remove_camera(camera_id: str, request: Request) -> dict[str, Any]:
    """Explicitly remove a camera (any provider) without touching event history.

    This is only ever called from the user-initiated "Remove camera" action;
    logout and poller auth failures never invoke it.
    """
    from lookout.providers.config_io import atomic_write_config

    config = request.app.state.config
    cam = _get_camera(config, camera_id)
    if cam is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None

    native_provider = str(getattr(cam, "native_provider", "") or "").lower()
    native_device_id = getattr(cam, "native_device_id", None)

    config.cameras = [c for c in config.cameras if getattr(c, "id", None) != camera_id]

    if native_provider in ("wyze", "ring") and native_device_id:
        provider_cfg = getattr(config, native_provider, None)
        if provider_cfg is not None:
            ids = list(getattr(provider_cfg, "native_device_ids", []) or [])
            if native_device_id in ids:
                ids.remove(native_device_id)
                provider_cfg.native_device_ids = ids

    manager = getattr(request.app.state, "native_stream_manager", None)
    if manager is not None:
        remover = getattr(manager, "remove_stream", None)
        if callable(remover):
            try:
                result = remover(camera_id)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - stream cleanup is best effort
                pass

    config_path = getattr(request.app.state, "config_path", None)
    if config_path:
        atomic_write_config(config, config_path)

    _refresh_storage_cameras(request, config)

    ha_sync = getattr(request.app.state, "ha_sync", None)
    if ha_sync is not None:
        remover = getattr(ha_sync, "remove_camera", None)
        if callable(remover):
            try:
                result = remover(camera_id)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.warning("Home Assistant cleanup failed for %s: %s", camera_id, exc)

    return {"status": "removed", "camera_id": camera_id}


@router.post("/cameras")
@router.post("/v1/cameras")
async def add_camera(request: Request) -> dict[str, Any]:
    """Add a camera (any provider) to the running configuration.

    Accepts a direct camera object, ``{"camera": {...}}``, or
    ``{"cameras": [...]}``. Validates via ``CameraConfig``, rejects duplicates,
    malformed native device ids and logged-out providers, then atomically
    persists the config with a ``0600`` backup and rollback on failure.
    """
    from lookout.adapters.web.app import _redact_source
    from lookout.config.schema import CameraConfig
    from lookout.providers import config_io
    from lookout.providers.config_io import atomic_write_config as _atomic_write_config

    # Resolve the writer, honoring patches made to either the module global
    # or ``config_io.atomic_write_config`` by tests.
    _module_writer = globals().get("atomic_write_config", None)
    _configio_writer = getattr(config_io, "atomic_write_config", None)
    if callable(_module_writer) and _module_writer is not _ORIGINAL_ATOMIC_WRITE_CONFIG:
        atomic_write_config = _module_writer
    elif callable(_configio_writer) and _configio_writer is not _ORIGINAL_ATOMIC_WRITE_CONFIG:
        atomic_write_config = _configio_writer
    else:
        atomic_write_config = _atomic_write_config

    config = request.app.state.config
    if config is None:
        raise HTTPException(status_code=500, detail="Configuration not available") from None

    # Parse request body.
    try:
        body = await request.json()
    except Exception:
        body = {}
    if body is None:
        body = {}
    if isinstance(body, list):
        raw_items = [item for item in body if isinstance(item, dict)]
    elif isinstance(body, dict):
        if isinstance(body.get("camera"), dict):
            raw_items = [body["camera"]]
        elif isinstance(body.get("cameras"), list):
            raw_items = [item for item in body["cameras"] if isinstance(item, dict)]
        else:
            raw_items = [body]
    else:
        raw_items = []
    if not raw_items:
        raise HTTPException(status_code=400, detail="Camera payload is required") from None

    # Validate every candidate before mutating state.
    candidates: list[CameraConfig] = []
    for raw in raw_items:
        try:
            cam = CameraConfig.model_validate(raw)
        except ValidationError:
            raise HTTPException(status_code=400, detail="Invalid camera configuration") from None
        # Native device id validation.
        native_provider = (cam.native_provider or "").lower() or None
        if cam.native_device_id is not None and (
            not isinstance(cam.native_device_id, str) or not cam.native_device_id.strip()
        ):
            raise HTTPException(status_code=400, detail="Malformed native device id") from None
        if native_provider in ("ring", "wyze"):
            if not cam.native_device_id:
                raise HTTPException(status_code=400, detail="Malformed native device id") from None
            provider_cfg = getattr(config, native_provider, None)
            if provider_cfg is not None and getattr(provider_cfg, "logged_out", False):
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider '{native_provider}' is logged out; Reauthenticate",
                ) from None
        # Duplicate check (existing + within batch).
        if _camera_exists(config, cam.id) or any(c.id == cam.id for c in candidates):
            raise HTTPException(status_code=400, detail=f"Duplicate camera id '{cam.id}'") from None
        candidates.append(cam)

    # Apply mutations transactionally.
    appended: list[CameraConfig] = []
    provider_old: dict[str, list[str]] = {}
    stream_ids: list[str] = []
    manager = getattr(request.app.state, "native_stream_manager", None)
    try:
        for cam in candidates:
            config.cameras.append(cam)
            appended.append(cam)

            native_provider = (cam.native_provider or "").lower() or None
            if native_provider in ("ring", "wyze"):
                provider_cfg = getattr(config, native_provider, None)
                if provider_cfg is not None:
                    ids = list(getattr(provider_cfg, "native_device_ids", []) or [])
                    if cam.native_device_id not in ids:
                        if native_provider not in provider_old:
                            provider_old[native_provider] = list(ids)
                        ids = ids + [cam.native_device_id]
                        provider_cfg.native_device_ids = ids

            if (
                manager is not None
                and isinstance(getattr(manager, "streams", None), dict)
                and cam.id not in manager.streams
            ):
                manager.streams[cam.id] = cam.stream_url
                stream_ids.append(cam.id)

        config_path = getattr(request.app.state, "config_path", None)
        if config_path:
            atomic_write_config(config, config_path)
        _refresh_storage_cameras(request, config)
    except Exception as exc:  # noqa: BLE001 - rollback on any failure
        # Roll back streams.
        if manager is not None and isinstance(getattr(manager, "streams", None), dict):
            for cid in stream_ids:
                manager.streams.pop(cid, None)
        # Roll back provider ids.
        for provider, old_ids in provider_old.items():
            provider_cfg = getattr(config, provider, None)
            if provider_cfg is not None:
                provider_cfg.native_device_ids = old_ids
        # Roll back cameras.
        for cam in appended:
            try:
                config.cameras.remove(cam)
            except ValueError:
                config.cameras = [c for c in config.cameras if getattr(c, "id", None) != cam.id]
        raise http_exception_from(exc) from None

    # Best-effort Home Assistant sync for each newly persisted camera.
    ha_sync = getattr(request.app.state, "ha_sync", None)
    if ha_sync is not None:
        for cam in candidates:
            try:
                if getattr(cam, "ha_enabled", True):
                    res = ha_sync.sync_camera(cam)
                    if inspect.isawaitable(res):
                        await res
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.warning("Home Assistant sync failed for %s: %s", cam.id, exc)

    # Build redacted response.
    primary = candidates[0]
    card = build_camera_card_data(primary)
    if card.get("stream_url"):
        card["stream_url"] = _redact_source(card["stream_url"])
    return {
        "status": "added",
        "camera_id": primary.id,
        "camera": card,
        "cameras": [c.id for c in candidates],
    }


@router.get("/cameras/{camera_id}/snapshot")
async def get_camera_snapshot(camera_id: str, request: Request) -> Response:
    """Serve the latest snapshot image for a camera feed."""
    config = request.app.state.config
    if config is not None and hasattr(config, "cameras"):
        cam_ids = {c.id for c in config.cameras}
        if camera_id not in cam_ids:
            raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None

        cam_obj = next((c for c in config.cameras if c.id == camera_id), None)
        card_data = build_camera_card_data(cam_obj) if cam_obj is not None else {}
        is_on_demand = card_data.get("stream_mode") == "on_demand"

        native_provider = str(getattr(cam_obj, "native_provider", "") or "").lower()
        is_native = native_provider in ("wyze", "ring")

        # Buffered snapshot first: the rolling frame buffer is fresher than disk.
        recorder = getattr(request.app.state, "continuous_recorder", None)
        if recorder is not None:
            try:
                buffered = recorder.latest_frame(camera_id)
            except Exception:  # noqa: BLE001 - buffer is best effort
                buffered = None
            if isinstance(buffered, (bytes, bytearray)) and bytes(buffered).startswith(b"\xff\xd8"):
                return Response(
                    content=bytes(buffered),
                    media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"},
                )

        base_path = Path(config.storage.base_path)
        snapshot_file = base_path / "snapshots" / f"{camera_id}.jpg"

        # Native-aware: prefer a fresh live frame from the native stream/adapter
        # before stale on-disk snapshots.
        if is_native:
            manager = getattr(request.app.state, "native_stream_manager", None)
            if manager is not None and camera_id in getattr(manager, "streams", {}):
                try:
                    frame_result = manager.frame(camera_id)
                    if inspect.isawaitable(frame_result):
                        frame_result = await frame_result
                    content = bytes(frame_result)
                    if content.startswith(b"\xff\xd8") and len(content) > 150:
                        return Response(
                            content=content,
                            media_type="image/jpeg",
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
                        )
                except Exception:  # noqa: BLE001 - fall through to next source
                    pass

            adapter = None
            if native_provider == "wyze":
                adapter = getattr(request.app.state, "wyze_native", None)
            elif native_provider == "ring":
                adapter = getattr(request.app.state, "ring_native", None)
            if adapter is not None and hasattr(adapter, "capture_snapshot"):
                try:
                    path = await adapter.capture_snapshot(camera_id)
                    captured = Path(path).read_bytes()
                    if captured.startswith(b"\xff\xd8") and len(captured) > 150:
                        return Response(
                            content=captured,
                            media_type="image/jpeg",
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
                        )
                except Exception:  # noqa: BLE001 - fall through to next source
                    pass

        # 1. Check for newest cached motion or recorded event snapshot on disk (by mtime)
        candidates: list[Path] = []
        if snapshot_file.is_file():
            candidates.append(snapshot_file)

        event_snap_dirs = [
            base_path / "snapshots" / "events",
            Path("/snapshots/events"),
            Path("/tmp/lookout_snapshots"),
        ]
        for snap_dir in event_snap_dirs:
            if snap_dir.is_dir():
                candidates.extend(p for p in snap_dir.glob(f"{camera_id}_*.jpg") if p.is_file())

        if candidates:

            def _snap_sort_key(p: Path) -> tuple[float, str]:
                try:
                    return (p.stat().st_mtime, p.name)
                except OSError:
                    return (0.0, p.name)

            newest = max(candidates, key=_snap_sort_key)
            return FileResponse(
                newest,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
            )

        # 3. Dynamic live frame from go2rtc (only for continuous live_rtc streams)
        if not is_on_demand:
            go2rtc_api = "http://127.0.0.1:1984"
            if hasattr(config, "go2rtc") and config.go2rtc.api_url:
                go2rtc_api = config.go2rtc.api_url.rstrip("/")
                if "lookout" in go2rtc_api:
                    go2rtc_api = "http://127.0.0.1:1984"

            frame_url = f"{go2rtc_api}/api/frame.jpeg?src={camera_id}"
            try:
                import httpx

                async with httpx.AsyncClient(timeout=8.0) as client:
                    resp = await client.get(frame_url)
                    if (
                        resp.status_code == 200
                        and len(resp.content) > 150
                        and resp.content.startswith(b"\xff\xd8")
                        and resp.content.endswith(b"\xff\xd9")
                    ):
                        return Response(
                            content=resp.content,
                            media_type="image/jpeg",
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
                        )
            except Exception:  # noqa: SIM105
                pass

    return Response(content=TINY_JPEG, media_type="image/jpeg")


@router.get("/cameras/{camera_id}/diagnostics")
async def get_camera_diagnostics(camera_id: str, request: Request) -> dict[str, Any]:
    """Aggregate every live health source for one camera.

    Each source is duck-typed and best-effort: a raising recorder, stream,
    audio, or notification probe degrades only its own section, never the
    response. No raw stream URL, credential, or filesystem path is emitted.
    """
    from lookout.adapters.native_stream_manager import rtsp_diagnostics
    from lookout.adapters.web.app import _base_camera_id, _source_scheme
    from lookout.adapters.web.routes.recordings import _recorder_status

    config = request.app.state.config
    cam = _get_camera(config, camera_id)
    if cam is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None

    status: dict[str, Any] = {}
    try:
        raw_status = await _recorder_status(request)
        if isinstance(raw_status, dict):
            status = raw_status
    except Exception:  # noqa: BLE001 - recorder status is best effort
        status = {}
    raw_entry = status.get(camera_id)
    recorder_entry = dict(raw_entry) if isinstance(raw_entry, dict) else None

    health_entry: dict[str, Any] | None = None
    snapshot = getattr(request.app.state, "runtime_health_snapshot", None)
    if isinstance(snapshot, dict):
        snapshot_cameras = snapshot.get("cameras")
        if isinstance(snapshot_cameras, dict):
            candidate = snapshot_cameras.get(camera_id)
            if isinstance(candidate, dict):
                health_entry = dict(candidate)

    manager = getattr(request.app.state, "native_stream_manager", None)
    base_id = _base_camera_id(camera_id) or camera_id
    stream_health: dict[str, Any] | None = None
    rtsp: dict[str, Any] | None = None
    if manager is not None:
        probe = getattr(manager, "stream_health", None)
        if callable(probe):
            try:
                result = probe(base_id)
                if inspect.isawaitable(result):
                    result = await result
                if isinstance(result, dict):
                    stream_health = dict(result)
            except Exception:  # noqa: BLE001 - stream health is best effort
                stream_health = None
        try:
            rtsp = rtsp_diagnostics(manager)
        except Exception:  # noqa: BLE001 - RTSP diagnostics are best effort
            rtsp = None

    streams = getattr(manager, "streams", None) if manager is not None else None
    source = getattr(cam, "stream_url", None)
    if not source and isinstance(streams, dict):
        source = streams.get(camera_id)
    scheme = _source_scheme(source) if source else None
    if stream_health is not None:
        stream_health["source_scheme"] = scheme

    classifier = getattr(request.app.state, "audio_classifier", None)
    status_fn = getattr(classifier, "status", None)
    audio_status: dict[str, Any] | None = None
    if callable(status_fn):
        try:
            result = status_fn()
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, dict):
                audio_status = result
        except Exception:  # noqa: BLE001 - audio capability is best effort
            audio_status = None
    if audio_status is None:
        audio_status = {"available": False, "reason": "audio_classifier_missing"}

    audio_capability: dict[str, Any] | None = None
    detector = getattr(request.app.state, "audio_capability_detector", None)
    detect = getattr(detector, "detect", None)
    if callable(detect):
        storage = getattr(config, "storage", None) if config is not None else None
        storage_base = (
            getattr(storage, "base_path", None)
            if storage is not None
            else getattr(request.app.state, "media_dir", None)
        ) or getattr(request.app.state, "media_dir", None)
        candidates = resolve_camera_audio_candidates(
            camera_id,
            cam,
            storage_base=storage_base,
            recorder_entry=recorder_entry,
            include_stream=False,
        )
        try:
            result = await asyncio.to_thread(detect, camera_id, candidates)
            if isinstance(result, dict):
                audio_capability = dict(result)
        except Exception:  # noqa: BLE001 - audio capability is best effort
            audio_capability = None

    runtime = getattr(request.app.state, "notification_runtime", None)
    notification_status: dict[str, Any] | None = None
    if runtime is not None:
        try:
            result = runtime.status()
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, dict):
                notification_status = result
        except Exception:  # noqa: BLE001 - notification status is best effort
            notification_status = None

    provider = (getattr(cam, "native_provider", None) or "").lower() or None
    return build_camera_diagnostics(
        camera_id=camera_id,
        camera_name=getattr(cam, "name", None),
        provider=provider,
        enabled=bool(getattr(cam, "enabled", True)),
        recorder_entry=recorder_entry,
        health_entry=health_entry,
        stream_health=stream_health,
        rtsp=rtsp,
        audio_status=audio_status,
        record_audio=resolve_record_audio(cam, config),
        notification_status=notification_status,
        logs_url=f"/api/cameras/{camera_id}/diagnostics/logs",
        audio_enabled=resolve_audio_classification_enabled(cam, config),
        audio_capability=audio_capability,
    )


@router.get("/cameras/{camera_id}/diagnostics/logs")
async def get_camera_diagnostics_logs(
    camera_id: str,
    request: Request,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Return a redacted, camera-scoped tail of the in-process log ring."""
    config = request.app.state.config
    if _get_camera(config, camera_id) is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    buffer = getattr(request.app.state, "diagnostics_log", None)
    if buffer is None:
        entries: list[dict[str, Any]] = []
        capacity = None
    else:
        entries = buffer.entries(
            camera_id=camera_id,
            limit=limit,
            redact=redact_diagnostic_text,
        )
        capacity = getattr(buffer, "capacity", None)
    return {
        "camera_id": camera_id,
        "count": len(entries),
        "entries": entries,
        "capacity": capacity,
    }


@router.get("/cameras/{camera_id}/webrtc")
async def get_camera_webrtc_metadata(camera_id: str, request: Request) -> dict[str, Any]:
    """Retrieve go2rtc WebRTC connection metadata and WebSocket endpoints."""
    config = request.app.state.config
    go2rtc_api = "http://localhost:1984"
    if config is not None and hasattr(config, "go2rtc"):
        go2rtc_api = config.go2rtc.api_url.rstrip("/")

    return {
        "camera_id": camera_id,
        "webrtc_url": f"/api/webrtc/{camera_id}/ws",
        "go2rtc_url": f"{go2rtc_api}/api/ws?src={camera_id}",
    }


class PtzActionRequest(BaseModel):
    action: str = Field(..., description="PTZ action")
    pan: float | None = None
    tilt: float | None = None
    zoom: float | None = None
    speed: float | None = None
    preset: str | None = None
    direction: str | None = None
    amount: float | None = None


class CameraSettingsRequest(BaseModel):
    name: str | None = None
    location: str | None = None
    enabled: bool | None = None
    sensitivity: float | None = None
    mute: bool | None = None
    notifications_enabled: bool | None = None
    notifications_muted: bool | None = None
    notification_min_threat: str | None = None
    notification_event_types: list[str] | None = None
    notify_pass1: bool | None = None
    notify_pass2: bool | None = None
    stream_mode: str | None = None
    ha_enabled: bool | None = None
    ha_entity_name: str | None = None
    ha_unique_id: str | None = None
    ha_device_class: str | None = None
    ha_icon: str | None = None
    ha_event_types: list[str] | None = None
    continuous_recording: bool | None = None
    icon: str | None = Field(default=None, max_length=16)
    detection_mode: Literal["cloud", "local", "both"] | None = None
    detection_interval_seconds: float | None = Field(default=None, ge=0.0, le=300.0)
    detection_cooldown_seconds: float | None = Field(default=None, ge=0.0)
    detection_clip_seconds: float | None = Field(default=None, gt=0.0, le=30.0)
    detection_ai_enabled: bool | None = None
    record_audio: bool | None = None
    audio_classification_enabled: bool | None = None
    notification_categories: list[str] | None = None
    ignored_categories: list[str] | None = None
    ignore_stationary_vehicles: bool | None = None
    quiet_hours: list[QuietHoursWindowConfig] | None = None
    quiet_hours_timezone: str | None = None

    @field_validator("notification_categories", mode="before")
    @classmethod
    def _normalize_notification_categories(cls, value: Any) -> list[str] | None:
        return normalize_notification_categories(value, allow_none=True)

    @field_validator("ignored_categories", mode="before")
    @classmethod
    def _normalize_ignored_categories(cls, value: Any) -> list[str] | None:
        return normalize_notification_categories(value, allow_none=True)

    @field_validator("quiet_hours_timezone")
    @classmethod
    def _normalize_quiet_hours_timezone(cls, value: str | None) -> str | None:
        return normalize_timezone_name(value)


class MotionTagRequest(BaseModel):
    enabled: bool


class PanScanRequest(BaseModel):
    enabled: bool


class PushSettingsRequest(BaseModel):
    key: str
    enabled: bool


class RingMotionProfileRequest(BaseModel):
    """The only writable Ring setting: the motion-sensitivity profile object."""

    motion_sensitivity_profile: dict[str, Any] = Field(..., min_length=1)


def _require_api_key(request: Request) -> None:
    auth = request.headers.get("authorization") or request.headers.get("x-api-key")
    token = None
    if auth:
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else auth.strip()
    configured = getattr(request.app.state, "api_key", None) or os.getenv("LOOKOUT_API_KEY")
    if not token:
        raise HTTPException(status_code=401, detail="API key required") from None
    if configured and not secrets.compare_digest(str(token), str(configured)):
        raise HTTPException(status_code=401, detail="Invalid API key") from None


def _require_optional_api_key(request: Request) -> None:
    configured = getattr(request.app.state, "api_key", None) or os.getenv("LOOKOUT_API_KEY")
    if not configured:
        return
    _require_api_key(request)


def _camera_exists(config: Any, camera_id: str) -> bool:
    if config is None or not hasattr(config, "cameras"):
        return False
    return any(getattr(c, "id", None) == camera_id for c in config.cameras)


def _get_camera(config: Any, camera_id: str) -> Any:
    if config is not None and hasattr(config, "cameras"):
        for c in config.cameras:
            if getattr(c, "id", None) == camera_id:
                return c
    return None


def _refresh_storage_cameras(request: Request, config: Any) -> None:
    """Keep the storage service's per-camera limits in sync with config."""
    storage = getattr(request.app.state, "storage_service", None)
    refresher = getattr(storage, "refresh_cameras", None)
    if callable(refresher):
        with contextlib.suppress(Exception):
            refresher(getattr(config, "cameras", []) or [])


def _manual_capture_service(request: Request) -> ManualCaptureService:
    """Build the per-request manual capture orchestrator from app state."""
    state = request.app.state
    config = getattr(state, "config", None)
    audio_extractor = getattr(state, "media_audio_extractor", None)
    return ManualCaptureService(
        config=config,
        repository=state.repository,
        broadcast_hub=state.broadcast_hub,
        media_dir=Path(state.media_dir),
        recorder=getattr(state, "continuous_recorder", None),
        ptz_service=getattr(state, "ptz_service", None),
        duration_probe=getattr(state, "clip_duration_probe", None),
        audio_probe=getattr(audio_extractor, "probe_audio_duration", None),
        record_audio=lambda cid: resolve_record_audio(cid, config),
    )


def _capture_envelope(result: CaptureResult) -> dict[str, Any]:
    """Return the stable manual-capture response envelope."""
    event = result.event
    try:
        byte_count = result.media_path.stat().st_size
    except OSError:
        byte_count = 0
    media_url = event.media_uri or event.snapshot_uri
    return {
        "status": "ok",
        "capture_type": result.capture_type,
        "source": result.source,
        "window": result.window,
        "media_url": media_url,
        "event": serialize_event(event),
        "result": {
            "path": str(result.media_path),
            "source": result.source,
            "bytes": byte_count,
            "window": result.window,
        },
    }


@router.post("/cameras/{camera_id}/ptz")
@router.post("/v1/cameras/{camera_id}/ptz")
async def camera_ptz(camera_id: str, payload: PtzActionRequest, request: Request) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    cam = _get_camera(config, camera_id)
    if not getattr(cam, "ptz_enabled", False):
        raise HTTPException(status_code=403, detail="PTZ disabled") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    action = (payload.action or "").lower()
    try:
        if action == "move":
            res = await service.move(
                camera_id,
                pan=payload.pan if payload.pan is not None else 0.0,
                tilt=payload.tilt if payload.tilt is not None else 0.0,
                zoom=payload.zoom if payload.zoom is not None else 0.0,
                speed=payload.speed if payload.speed is not None else 0.5,
            )
        elif action == "stop":
            res = await service.stop(camera_id, pan_tilt=True, zoom=True)
        elif action == "step":
            res = await service.step(
                camera_id,
                direction=payload.direction or "left",
                amount=payload.amount if payload.amount is not None else 0.1,
                speed=payload.speed if payload.speed is not None else 0.5,
            )
        elif action == "goto_preset":
            res = await service.goto_preset(
                camera_id,
                preset=payload.preset or "",
                speed=payload.speed if payload.speed is not None else 0.5,
            )
        elif action == "set_preset":
            res = await service.set_preset(camera_id, name=payload.preset or "")
        elif action == "list_presets":
            res = await service.list_presets(camera_id)
        elif action == "get_position":
            res = await service.get_position(camera_id)
        else:
            raise HTTPException(status_code=400, detail="Unknown action") from None
    except HTTPException:
        raise
    except Exception as exc:
        raise http_exception_from(exc) from None
    return {
        "status": "ok",
        "result": res if not hasattr(res, "status_code") else {"status_code": res.status_code},
    }


@router.post("/cameras/{camera_id}/snapshot")
@router.post("/v1/cameras/{camera_id}/snapshot")
async def camera_snapshot(camera_id: str, request: Request) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    try:
        result = await _manual_capture_service(request).capture_snapshot(camera_id)
    except Exception as exc:
        raise http_exception_from(exc) from None
    return _capture_envelope(result)


@router.post("/cameras/{camera_id}/record")
@router.post("/v1/cameras/{camera_id}/record")
async def camera_record(camera_id: str, request: Request) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    duration = body.get("duration") if isinstance(body, dict) else None
    try:
        requested = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        requested = None
    try:
        result = await _manual_capture_service(request).capture_clip(camera_id, requested)
    except Exception as exc:
        raise http_exception_from(exc) from None
    return _capture_envelope(result)


@router.patch("/cameras/{camera_id}/settings")
@router.patch("/v1/cameras/{camera_id}/settings")
async def camera_settings(
    camera_id: str, payload: CameraSettingsRequest, request: Request
) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    camera_before = _get_camera(config, camera_id)
    if payload.continuous_recording is True:
        supported, reason = continuous_recording_support(camera_before)
        if not supported:
            raise HTTPException(
                status_code=400,
                detail=reason or "Continuous recording is unsupported for this camera",
            ) from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    settings = payload.model_dump(exclude_none=True)
    # `exclude_none` drops an explicit null, so re-add the icon tri-state: omitted
    # leaves it unchanged, blank/null clears it, non-blank sets it after trimming.
    if "icon" in payload.model_fields_set:
        settings["icon"] = (payload.icon or "").strip() or None
    # Re-add the detection inherit/auto tri-states: an omitted key leaves the
    # value unchanged, an explicit null clears it back to inherit/auto.
    for field in ("detection_mode", "detection_cooldown_seconds", "detection_clip_seconds"):
        if field in payload.model_fields_set:
            settings[field] = getattr(payload, field)
    # Audio toggles are tri-state too: omitted inherits, null clears to
    # inherit, true/false pins the per-camera override.
    if "record_audio" in payload.model_fields_set:
        settings["record_audio"] = payload.record_audio
    if "audio_classification_enabled" in payload.model_fields_set:
        settings["audio_classification_enabled"] = payload.audio_classification_enabled
    for field in (
        "notification_categories",
        "ignored_categories",
        "quiet_hours",
        "quiet_hours_timezone",
    ):
        if field in payload.model_fields_set:
            settings[field] = getattr(payload, field)
    try:
        cam = await service.update_settings(camera_id, settings)
    except Exception as exc:
        raise http_exception_from(exc) from None

    recorder = getattr(request.app.state, "continuous_recorder", None)
    recorder_fields = {
        "continuous_recording",
        "enabled",
        "detection_mode",
        "detection_interval_seconds",
        "detection_cooldown_seconds",
        "detection_clip_seconds",
        "detection_ai_enabled",
        "record_audio",
    }
    if recorder is not None and recorder_fields & set(settings):
        if hasattr(recorder, "reconcile_camera"):
            try:
                await recorder.reconcile_camera(camera_id)
            except Exception as rec_err:  # noqa: BLE001 - settings still persist
                logger.warning("Continuous recorder update failed for %s: %s", camera_id, rec_err)
        else:
            supported, _reason = continuous_recording_support(cam)
            wants_recording = (
                bool(getattr(cam, "enabled", True))
                and supported
                and getattr(cam, "continuous_recording", None) is not False
            )
            try:
                if wants_recording:
                    await recorder.start_camera(camera_id)
                else:
                    await recorder.stop_camera(camera_id)
            except Exception as rec_err:  # noqa: BLE001 - settings still persist
                logger.warning("Continuous recorder update failed for %s: %s", camera_id, rec_err)

    # Apply HA-specific fields (not handled by ptz_service)
    ha_fields = (
        "ha_enabled",
        "ha_entity_name",
        "ha_unique_id",
        "ha_device_class",
        "ha_icon",
        "ha_event_types",
    )
    for hf in ha_fields:
        if hf in settings:
            setattr(cam, hf, settings[hf])

    config = request.app.state.config
    config_path = getattr(request.app.state, "config_path", None)
    if config_path and config is not None:
        try:
            from lookout.providers.config_io import atomic_write_config

            atomic_write_config(config, config_path)
        except Exception:  # noqa: BLE001
            pass

    _refresh_storage_cameras(request, config)

    # Best-effort HA sync
    ha_sync = getattr(request.app.state, "ha_sync", None)
    if ha_sync is not None:
        try:
            if getattr(cam, "ha_enabled", True):
                res = ha_sync.sync_camera(cam)
                if inspect.isawaitable(res):
                    await res
            else:
                res = ha_sync.remove_camera(camera_id)
                if inspect.isawaitable(res):
                    await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("Home Assistant sync failed for %s: %s", camera_id, exc)

    return {
        "status": "ok",
        "enabled": getattr(cam, "enabled", None),
        "ha_enabled": getattr(cam, "ha_enabled", None),
        "camera": {
            "id": camera_id,
            "enabled": getattr(cam, "enabled", None),
            "notifications_enabled": getattr(cam, "notifications_enabled", True),
            "ha_enabled": getattr(cam, "ha_enabled", None),
            "icon": (getattr(cam, "icon", None) or "").strip()
            or infer_camera_icon(getattr(cam, "name", None) or getattr(cam, "location", None)),
        },
    }


@router.get("/cameras/{camera_id}/motion_tag")
@router.get("/v1/cameras/{camera_id}/motion_tag")
async def camera_motion_tag(camera_id: str, request: Request) -> dict[str, Any]:
    """Read the Wyze cloud motion-tag toggle for a camera.

    A device that does not advertise the ``motion-detection`` capability (or a
    camera with no injected adapter) reports ``supported: false`` with a
    ``null`` value rather than failing the request.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "get_motion_tag"):
        return {"supported": False, "enabled": None}
    try:
        state = await service.get_motion_tag(camera_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    return {
        "supported": bool(getattr(state, "supported", False)),
        "enabled": getattr(state, "enabled", None),
    }


@router.post("/cameras/{camera_id}/motion_tag")
@router.post("/v1/cameras/{camera_id}/motion_tag")
async def camera_motion_tag_set(
    camera_id: str, payload: MotionTagRequest, request: Request
) -> dict[str, Any]:
    """Write the Wyze cloud motion-tag toggle and persist the confirmed value.

    Unsupported devices return ``501`` and never mutate the stored config.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "set_motion_tag"):
        raise HTTPException(
            status_code=501, detail=f"Motion tagging not supported for camera '{camera_id}'"
        ) from None
    try:
        result = await service.set_motion_tag(camera_id, bool(payload.enabled))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    if not getattr(result, "supported", False):
        raise HTTPException(
            status_code=501, detail=f"Motion tagging not supported for camera '{camera_id}'"
        ) from None

    config_path = getattr(request.app.state, "config_path", None)
    if config_path and config is not None:
        try:
            from lookout.providers.config_io import atomic_write_config as _atomic_write_config

            _atomic_write_config(config, config_path)
        except Exception:  # noqa: BLE001 - cloud write already succeeded; best effort
            pass

    return {
        "status": "ok",
        "supported": True,
        "enabled": getattr(result, "enabled", None),
        "result": getattr(result, "raw", {}),
    }


@router.get("/cameras/{camera_id}/pan_scan")
@router.get("/v1/cameras/{camera_id}/pan_scan")
async def camera_pan_scan(camera_id: str, request: Request) -> dict[str, Any]:
    """Read the Wyze cloud Pan Scan toggle for a camera.

    A device that does not advertise the ``camera-pnt`` capability (for example
    a fixed camera) or a camera with no injected adapter reports
    ``supported: false`` with ``null`` values rather than failing the request.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "get_pan_scan"):
        return {"supported": False, "enabled": None, "tracking": None}
    try:
        state = await service.get_pan_scan(camera_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    return {
        "supported": bool(getattr(state, "supported", False)),
        "enabled": getattr(state, "enabled", None),
        "tracking": getattr(state, "tracking", None),
    }


@router.post("/cameras/{camera_id}/pan_scan")
@router.post("/v1/cameras/{camera_id}/pan_scan")
async def camera_pan_scan_set(
    camera_id: str, payload: PanScanRequest, request: Request
) -> dict[str, Any]:
    """Write the Wyze cloud Pan Scan toggle and persist the confirmed value.

    Unsupported devices return ``501`` and never mutate the stored config.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "set_pan_scan"):
        raise HTTPException(
            status_code=501, detail=f"Pan Scan not supported for camera '{camera_id}'"
        ) from None
    try:
        result = await service.set_pan_scan(camera_id, bool(payload.enabled))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    if not getattr(result, "supported", False):
        raise HTTPException(
            status_code=501, detail=f"Pan Scan not supported for camera '{camera_id}'"
        ) from None

    config_path = getattr(request.app.state, "config_path", None)
    if config_path and config is not None:
        try:
            from lookout.providers.config_io import atomic_write_config as _atomic_write_config

            _atomic_write_config(config, config_path)
        except Exception:  # noqa: BLE001 - cloud write already succeeded; best effort
            pass

    return {
        "status": "ok",
        "supported": True,
        "enabled": getattr(result, "enabled", None),
        "result": getattr(result, "raw", {}),
    }


@router.get("/cameras/{camera_id}/sd_coverage")
@router.get("/v1/cameras/{camera_id}/sd_coverage")
async def camera_sd_coverage(
    camera_id: str,
    request: Request,
    start: str | None = Query(None),
    end: str | None = Query(None),
) -> dict[str, Any]:
    """Return read-only SD recording intervals intersecting ``[start, end)``.

    The endpoint never mutates config and never requests media. Unsupported
    cameras answer ``200`` with ``supported: false`` and a machine-readable
    reason; malformed/oversized ranges are ``400`` and a typed adapter failure
    maps to its ``status_code`` (``502``).
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None

    now = datetime.now(tz=UTC)
    end_dt = _parse_sd_coverage_datetime(end, "end") if end is not None else now
    start_dt = (
        _parse_sd_coverage_datetime(start, "start")
        if start is not None
        else end_dt - timedelta(hours=24)
    )
    if start_dt >= end_dt:
        raise HTTPException(status_code=400, detail="'start' must be before 'end'") from None
    if end_dt - start_dt > timedelta(hours=24):
        raise HTTPException(status_code=400, detail="range exceeds 24 hours") from None
    start_epoch = int(start_dt.timestamp())
    end_epoch = int(end_dt.timestamp())
    if start_epoch < 0 or end_epoch > MAX_EPOCH_SECONDS:
        raise HTTPException(
            status_code=400, detail="range is outside the 32-bit epoch window"
        ) from None

    adapter: Any = getattr(request.app.state, "sd_coverage", None)
    if adapter is None or not hasattr(adapter, "get_sd_coverage"):
        return _sd_coverage_payload(
            camera_id,
            supported=False,
            reason="unavailable",
            start=start_dt,
            end=end_dt,
            intervals=[],
        )
    try:
        result = await adapter.get_sd_coverage(camera_id, start_dt, end_dt)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None

    return _sd_coverage_payload(
        camera_id,
        supported=bool(getattr(result, "supported", False)),
        reason=getattr(result, "reason", None),
        start=start_dt,
        end=end_dt,
        intervals=list(getattr(result, "intervals", None) or []),
    )


def _parse_sd_coverage_datetime(value: str, field: str) -> datetime:
    """Parse an ISO-8601 query timestamp into UTC; naive values are UTC."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid '{field}' timestamp") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sd_coverage_payload(
    camera_id: str,
    *,
    supported: bool,
    reason: str | None,
    start: datetime,
    end: datetime,
    intervals: list[Any],
) -> dict[str, Any]:
    return {
        "camera_id": camera_id,
        "supported": supported,
        "reason": reason,
        "start": start.astimezone(UTC).isoformat(),
        "end": end.astimezone(UTC).isoformat(),
        "intervals": [
            {
                "start": interval.start.astimezone(UTC).isoformat(),
                "end": interval.end.astimezone(UTC).isoformat(),
            }
            for interval in intervals
        ],
    }


@router.get("/cameras/{camera_id}/wyze_push_settings")
@router.get("/v1/cameras/{camera_id}/wyze_push_settings")
async def camera_wyze_push_settings(camera_id: str, request: Request) -> dict[str, Any]:
    """Read the Wyze cloud push-notification toggles for a camera.

    Settings the device does not advertise (or whose value cannot be read
    unambiguously) are reported in ``unsupported`` and omitted from ``settings``
    so the UI can keep those rows hidden.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "get_push_settings"):
        return {
            "supported": False,
            "settings": {},
            "unsupported": list(PUSH_SETTING_KEYS),
        }
    try:
        state = await service.get_push_settings(camera_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    return {
        "supported": bool(getattr(state, "supported", False)),
        "settings": dict(getattr(state, "settings", None) or {}),
        "unsupported": list(getattr(state, "unsupported", None) or []),
    }


@router.post("/cameras/{camera_id}/wyze_push_settings")
@router.post("/v1/cameras/{camera_id}/wyze_push_settings")
async def camera_wyze_push_settings_set(
    camera_id: str, payload: PushSettingsRequest, request: Request
) -> dict[str, Any]:
    """Write one Wyze cloud push setting and persist the confirmed value.

    Unknown keys return ``400``; unsupported capabilities return ``501`` and
    never mutate the stored config.
    """
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "set_push_setting"):
        raise HTTPException(
            status_code=501,
            detail=f"Wyze push settings not supported for camera '{camera_id}'",
        ) from None
    try:
        result = await service.set_push_setting(camera_id, payload.key, bool(payload.enabled))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced as an HTTP error below
        raise http_exception_from(exc) from None
    if not getattr(result, "supported", False):
        raise HTTPException(
            status_code=501,
            detail=f"Wyze push setting '{payload.key}' not supported for camera '{camera_id}'",
        ) from None

    config_path = getattr(request.app.state, "config_path", None)
    if config_path and config is not None:
        try:
            from lookout.providers.config_io import atomic_write_config as _atomic_write_config

            _atomic_write_config(config, config_path)
        except Exception:  # noqa: BLE001 - cloud write already succeeded; best effort
            pass

    camera = _get_camera(config, camera_id)
    return {
        "status": "ok",
        "supported": True,
        "key": payload.key,
        "enabled": getattr(result, "enabled", None),
        "settings": dict(getattr(camera, "wyze_push_settings", None) or {}),
        "result": getattr(result, "raw", {}),
    }


def _ring_settings_http_exception(exc: Exception) -> HTTPException:
    """Map typed adapter errors to their safe HTTP status."""
    if isinstance(exc, RingDeviceSettingsAuthError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, RingDeviceSettingsNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, RingDeviceSettingsError):
        return HTTPException(status_code=502, detail=str(exc))
    return HTTPException(status_code=502, detail="Ring device settings request failed")


@router.get("/cameras/{camera_id}/ring_settings")
@router.get("/v1/cameras/{camera_id}/ring_settings")
async def camera_ring_settings(camera_id: str, request: Request) -> dict[str, Any]:
    """Read the composed typed Ring device settings and health snapshot."""
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "get_ring_settings"):
        return {
            "status": "ok",
            "camera_id": camera_id,
            "supported": False,
            "reason": "unsupported",
        }
    try:
        snapshot = await service.get_ring_settings(camera_id)
    except HTTPException:
        raise
    except RingDeviceSettingsError as exc:
        raise _ring_settings_http_exception(exc) from None
    payload = asdict(snapshot)
    payload["status"] = "ok"
    return payload


@router.patch("/cameras/{camera_id}/ring_settings")
@router.patch("/v1/cameras/{camera_id}/ring_settings")
async def camera_ring_settings_patch(
    camera_id: str, payload: RingMotionProfileRequest, request: Request
) -> dict[str, Any]:
    """Write the motion-sensitivity profile through the audited domain service."""
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    service: Any = getattr(request.app.state, "ptz_service", None)
    if service is None or not hasattr(service, "set_ring_motion_profile"):
        raise HTTPException(
            status_code=501,
            detail=f"Ring device settings not supported for camera '{camera_id}'",
        ) from None
    try:
        result = await service.set_ring_motion_profile(
            camera_id, dict(payload.motion_sensitivity_profile)
        )
    except HTTPException:
        raise
    except RingDeviceSettingsError as exc:
        raise _ring_settings_http_exception(exc) from None
    body = asdict(result)
    body["status"] = "ok"
    body["camera_id"] = camera_id
    return body


@router.post("/cameras/{camera_id}/stream/restart")
@router.post("/v1/cameras/{camera_id}/stream/restart")
async def camera_stream_restart(camera_id: str, request: Request) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    return {"status": "ok"}


@router.post("/cameras/{camera_id}/stream/toggle")
@router.post("/v1/cameras/{camera_id}/stream/toggle")
async def camera_stream_toggle(camera_id: str, request: Request) -> dict[str, Any]:
    _require_optional_api_key(request)
    config = request.app.state.config
    if not _camera_exists(config, camera_id):
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found") from None
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    service: Any = getattr(request.app.state, "ptz_service", None)
    cam = _get_camera(config, camera_id)
    if cam is not None and "stream_mode" in body:
        new_mode = body.get("stream_mode", cam.stream_mode)
        if service is not None:
            await service.update_settings(camera_id, {"stream_mode": new_mode})
        else:
            cam.stream_mode = new_mode
        cam = _get_camera(config, camera_id)
    return {"status": "ok", "stream_mode": getattr(cam, "stream_mode", None)}
