"""REST API endpoints for storage status telemetry, configuration, and manual eviction."""

import dataclasses
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from lookout.adapters.storage_service import StorageService
from lookout.adapters.web.routes.cameras import _require_optional_api_key
from lookout.config.schema import CameraRetentionConfig, StorageConfig

logger = logging.getLogger(__name__)

router = APIRouter(tags=["storage"])


class StorageConfigUpdate(BaseModel):
    """Schema for partial or full updates to storage configuration."""

    max_storage_gb: float | None = Field(default=None, gt=0.0)
    max_storage_percent: float | None = Field(default=None, gt=0.0, le=100.0)
    retention_mode: str | None = Field(
        default=None, pattern="^(fifo_oldest_first|events_priority)$"
    )
    preserve_bookmarked: bool | None = None
    cleanup_interval_seconds: float | None = Field(default=None, gt=0.0)
    low_watermark_percent: float | None = Field(default=None, gt=0.0, le=100.0)
    warning_threshold_percent: float | None = Field(default=None, gt=0.0, le=100.0)
    archive_enabled: bool | None = None
    archive_path: str | None = None
    archive_max_storage_gb: float | None = Field(default=None, gt=0.0)
    archive_max_storage_percent: float | None = Field(default=None, gt=0.0, le=100.0)


class CameraRetentionUpdate(BaseModel):
    """Partial per-camera retention override; explicit ``null`` clears a field."""

    model_config = ConfigDict(extra="forbid")

    continuous_retention_days: int | None = Field(default=None, ge=1, le=3650)
    export_retention_hours: int | None = Field(default=None, ge=1, le=8760)
    max_storage_gb: float | None = Field(default=None, gt=0.0)
    max_segments: int | None = Field(default=None, ge=1)
    max_exports: int | None = Field(default=None, ge=1)
    max_event_clips: int | None = Field(default=None, ge=1)


class StorageCleanRequest(BaseModel):
    """Optional payload for manual storage cleanup triggering."""

    target_bytes: int | None = None


def _storage_service(request: Request) -> StorageService:
    """Return the app's storage service, building a best-effort fallback."""
    service: StorageService | None = getattr(request.app.state, "storage_service", None)
    if service is not None:
        return service
    config = getattr(request.app.state, "config", None)
    storage_config = config.storage if config and hasattr(config, "storage") else StorageConfig()
    cameras = getattr(config, "cameras", []) if config is not None else []
    service = StorageService(
        config=storage_config,
        repository=request.app.state.repository,
        cameras=cameras,
    )
    request.app.state.storage_service = service
    return service


def _config(request: Request) -> Any:
    return getattr(request.app.state, "config", None)


def _camera_config(request: Request, camera_id: str) -> Any | None:
    config = _config(request)
    for camera in getattr(config, "cameras", []) or []:
        if str(getattr(camera, "id", "")) == camera_id:
            return camera
    return None


@router.get("/storage/status")
async def get_storage_status(request: Request) -> dict[str, Any]:
    """Retrieve full dual-tier storage status, quota limits, and runway telemetry."""
    service = _storage_service(request)
    status = service.get_storage_status()
    return dataclasses.asdict(status)


@router.get("/storage/cameras")
async def get_camera_storage(request: Request) -> dict[str, Any]:
    """Return total and per-camera usage, limits, quota state, and forecast."""
    service = _storage_service(request)
    usages = await service.get_camera_usages()
    now = datetime.now(UTC)
    return {
        "generated_at": now.isoformat(),
        "total": {
            "cameras": len(usages),
            "bytes": sum(usage.total_bytes for usage in usages),
            "files": sum(usage.file_count for usage in usages),
        },
        "cameras": [usage.to_dict() for usage in usages],
        "unattributed_exports": service.get_unattributed_exports(),
    }


@router.get("/storage/cameras/{camera_id}")
async def get_camera_storage_one(camera_id: str, request: Request) -> dict[str, Any]:
    """Return one camera's storage inventory or 404."""
    service = _storage_service(request)
    usage = await service.get_camera_usage(camera_id)
    if usage is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
    return usage.to_dict()


@router.patch("/storage/cameras/{camera_id}")
async def update_camera_retention(
    camera_id: str, payload: CameraRetentionUpdate, request: Request
) -> dict[str, Any]:
    """Validate, persist, and apply a partial per-camera retention override."""
    _require_optional_api_key(request)
    config = _config(request)
    camera = _camera_config(request, camera_id)
    if camera is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")

    update = payload.model_dump(exclude_unset=True)
    current = (
        camera.retention.model_dump() if getattr(camera, "retention", None) is not None else {}
    )
    merged = {**current, **update}
    try:
        new_retention = CameraRetentionConfig(**merged)
    except Exception as exc:  # noqa: BLE001 - normalized into a 422
        raise HTTPException(status_code=422, detail=f"Invalid camera retention: {exc}") from exc

    storage_config = getattr(config, "storage", None) or StorageConfig()
    continuous = getattr(config, "continuous_recording", None)
    global_caps = [float(storage_config.max_storage_gb)]
    if continuous is not None:
        global_caps.append(float(getattr(continuous, "max_storage_gb", 0.0) or 0.0))
    global_caps = [cap for cap in global_caps if cap > 0]
    if (
        new_retention.max_storage_gb is not None
        and global_caps
        and new_retention.max_storage_gb > min(global_caps)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "max_storage_gb cannot exceed the smaller of the configured "
                f"storage cap ({min(global_caps)} GB)"
            ),
        )

    previous = getattr(camera, "retention", None)
    empty = all(value is None for value in new_retention.model_dump().values())
    camera.retention = None if empty else new_retention

    config_path = getattr(request.app.state, "config_path", None)
    if config_path:
        from lookout.providers.config_io import atomic_write_config

        try:
            atomic_write_config(config, config_path)
        except Exception as exc:  # noqa: BLE001 - roll back and surface the failure
            camera.retention = previous
            raise HTTPException(
                status_code=500, detail=f"Failed to persist camera retention: {exc}"
            ) from exc

    service = _storage_service(request)
    service.refresh_cameras(getattr(config, "cameras", []) or [])
    service.enforce_camera_quota(camera_id)
    usage = await service.get_camera_usage(camera_id)
    body = usage.to_dict() if usage is not None else {}
    body["retention"] = camera.retention.model_dump() if camera.retention is not None else None
    return body


@router.get("/storage/config")
async def get_storage_config(request: Request) -> dict[str, Any]:
    """Retrieve active storage configuration parameters."""
    config = getattr(request.app.state, "config", None)
    if config and hasattr(config, "storage"):
        storage_val: StorageConfig = config.storage
        return storage_val.model_dump()
    service: StorageService | None = getattr(request.app.state, "storage_service", None)
    if service:
        return service.config.model_dump()
    return StorageConfig().model_dump()


@router.post("/storage/config")
async def update_storage_config(payload: StorageConfigUpdate, request: Request) -> dict[str, Any]:
    """Dynamically update storage quota limits and retention settings."""
    app_config = getattr(request.app.state, "config", None)
    service: StorageService | None = getattr(request.app.state, "storage_service", None)

    current_data = (
        app_config.storage.model_dump()
        if (app_config and hasattr(app_config, "storage"))
        else (service.config.model_dump() if service else StorageConfig().model_dump())
    )

    update_dict = payload.model_dump(exclude_unset=True)
    current_data.update(update_dict)

    try:
        new_storage_config = StorageConfig(**current_data)
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail=f"Invalid storage configuration: {exc}"
        ) from exc

    if app_config and hasattr(app_config, "storage"):
        app_config.storage = new_storage_config
    if service:
        service.config = new_storage_config
    else:
        service = _storage_service(request)
        service.config = new_storage_config
    service.refresh_cameras(getattr(app_config, "cameras", []) if app_config is not None else [])
    service.invalidate_camera_usage()

    return new_storage_config.model_dump()


@router.post("/storage/clean")
async def trigger_storage_clean(
    request: Request, payload: StorageCleanRequest | None = None
) -> dict[str, Any]:
    """Manually invoke FIFO eviction down to target safe buffer across tiers."""
    service = _storage_service(request)
    target_bytes = payload.target_bytes if payload else None
    result = await service.execute_fifo_eviction(target_bytes=target_bytes)
    return dataclasses.asdict(result)
