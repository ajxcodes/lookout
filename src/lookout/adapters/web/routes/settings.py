"""REST API endpoints for runtime settings, AI cascade switching, and face gallery."""

import asyncio
import logging
import os
import shutil
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from lookout.adapters.ntfy import SUPPORTED_NOTIFICATION_TARGET_TYPES, redact_destination
from lookout.adapters.web.audio_provisioning import (
    ALLOWED_CLASS_MAP_SUFFIXES,
    ALLOWED_MODEL_SUFFIXES,
    MAX_CLASS_MAP_BYTES,
    MAX_MODEL_BYTES,
    UPLOAD_CHUNK_SIZE,
    AudioModelProvisioner,
    AudioProvisioningError,
    file_sha256,
)
from lookout.adapters.web.entity_catalog import (
    ENTITY_PHOTO_CHUNK_SIZE,
    ENTITY_PHOTO_EXTENSIONS,
    MAX_ENTITY_PHOTO_BYTES,
    add_reference,
    canonical_face_ref,
    catalog_record,
    gallery_dir,
    generate_reference_crop,
    photo_filename,
    remove_references_by_filename,
    sanitize_entity_id,
    union_references,
)
from lookout.config.compat import inspect_config_document
from lookout.config.deep_links import (
    home_assistant_link_base,
    normalize_public_url,
    resolve_deep_link,
)
from lookout.config.schema import (
    AudioClassifierConfig,
    FaceRecognitionConfig,
    NotificationControlsConfig,
    NotificationTargetConfig,
    PhotoRecognitionConfig,
)
from lookout.domain.models import EventCategory
from lookout.domain.timezones import timezone_status
from lookout.media_paths import reference_media_url, resolve_entity_reference
from lookout.providers.config_io import (
    ConfigWriteError,
    atomic_write_config,
    atomic_write_document,
    read_config_document,
)
from lookout.vision_runtime import model_file_status, resolve_model_directory

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"])


class AiModeRequest(BaseModel):
    """Payload to dynamically mutate the runtime AI cascade mode."""

    mode: str = Field(..., description="Target AI mode: auto, local_only, gemini_only, off")


class LinksSettingsRequest(BaseModel):
    """Payload for the shared notification/media link base."""

    public_url: str | None = None
    companion_app_links: bool | None = None


def _links_snapshot(config: Any) -> dict[str, Any]:
    """Return the persisted public URL plus the effective base and its source."""
    base, source = resolve_deep_link(config)
    return {
        "public_url": getattr(config, "public_url", None) if config is not None else None,
        "deep_link_base": base,
        "deep_link_source": source,
        "companion_app_links": bool(
            getattr(config, "companion_app_links", True) if config is not None else True
        ),
        "companion_app_available": home_assistant_link_base(config) is not None,
    }


def _get_gallery_dir(request: Request) -> Path:
    """Resolve face gallery directory from configuration or default fallback."""
    return gallery_dir(getattr(request.app.state, "config", None))


def _media_root(request: Request) -> Path:
    media_dir = getattr(request.app.state, "media_dir", None)
    if media_dir:
        return Path(media_dir)
    config = getattr(request.app.state, "config", None)
    if config is not None and getattr(config, "storage", None) and config.storage.base_path:
        return Path(config.storage.base_path)
    return Path("./data")


def _audio_provisioning_guard(request: Request) -> None:
    """Apply the same optional API-key guard used by the camera settings routes."""
    from lookout.adapters.web.routes.cameras import _require_optional_api_key

    _require_optional_api_key(request)


def _audio_provisioner(request: Request) -> AudioModelProvisioner:
    provisioner = getattr(request.app.state, "audio_provisioner", None)
    if not isinstance(provisioner, AudioModelProvisioner):
        raise HTTPException(status_code=503, detail="Audio model provisioning is unavailable")
    return provisioner


def _audio_config(config: Any) -> AudioClassifierConfig:
    audio_config = getattr(config, "audio_classifier", None)
    if not isinstance(audio_config, AudioClassifierConfig):
        audio_config = AudioClassifierConfig()
        config.audio_classifier = audio_config
    return audio_config


def _audio_categories_payload(audio_config: AudioClassifierConfig) -> dict[str, str | None]:
    return {
        label: (category.value if category is not None else None)
        for label, category in audio_config.sound_label_categories.items()
    }


def _audio_config_snapshot(audio_config: AudioClassifierConfig) -> dict[str, Any]:
    return {
        "enabled": audio_config.enabled,
        "model_path": audio_config.model_path,
        "class_map_path": audio_config.class_map_path,
        "confidence_threshold": audio_config.confidence_threshold,
        "sample_rate": audio_config.sample_rate,
        "sound_label_categories": _audio_categories_payload(audio_config),
    }


def _audio_capability(request: Request) -> dict[str, Any]:
    classifier = getattr(request.app.state, "audio_classifier", None)
    status_fn = getattr(classifier, "status", None)
    status = None
    if callable(status_fn):
        try:
            status = status_fn()
        except Exception:  # noqa: BLE001 - capability reporting is best effort
            status = None
    if not isinstance(status, dict):
        status = {"available": False, "reason": "audio_classifier_missing"}
    return status


def _audio_provisioning_snapshot(
    request: Request, audio_config: AudioClassifierConfig
) -> dict[str, Any]:
    provisioner = getattr(request.app.state, "audio_provisioner", None)
    last_validation = getattr(request.app.state, "audio_validation", None)
    payload: dict[str, Any] = {
        "model_dir": None,
        "resolved_model_path": None,
        "resolved_class_map_path": None,
        "model_exists": False,
        "class_map_exists": False,
        "allowed_model_extensions": list(ALLOWED_MODEL_SUFFIXES),
        "allowed_class_map_extensions": list(ALLOWED_CLASS_MAP_SUFFIXES),
        "max_model_bytes": MAX_MODEL_BYTES,
        "max_class_map_bytes": MAX_CLASS_MAP_BYTES,
        "last_validation": last_validation if isinstance(last_validation, dict) else None,
    }
    if not isinstance(provisioner, AudioModelProvisioner):
        return payload
    payload["model_dir"] = str(provisioner.model_dir)
    try:
        resolved_model = provisioner.resolved_path(audio_config.model_path)
        resolved_class_map = provisioner.resolved_path(audio_config.class_map_path)
        payload["resolved_model_path"] = str(resolved_model)
        payload["resolved_class_map_path"] = str(resolved_class_map)
        payload["model_exists"] = resolved_model.is_file()
        payload["class_map_exists"] = resolved_class_map.is_file()
    except (OSError, ValueError):
        pass
    return payload


_TOO_LARGE_REASONS = frozenset({"model_too_large", "class_map_too_large"})


def _audio_error(reason: str, detail: str) -> JSONResponse:
    status_code = 413 if reason in _TOO_LARGE_REASONS else 422
    return JSONResponse(
        status_code=status_code,
        content={
            "valid": False,
            "reason": reason,
            "detail": detail,
            "class_count": None,
            "smoke_label": None,
            "smoke_confidence": None,
        },
    )


def _upload_suffix(upload: UploadFile) -> str:
    return Path(upload.filename or "").suffix.lower()


async def _stream_upload(
    upload: UploadFile,
    target: Path,
    limit: int,
    reason: str,
) -> None:
    """Stream one upload into staging with a running byte count."""
    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > limit:
        raise AudioProvisioningError(reason, f"File exceeds the {limit}-byte limit")
    total = 0
    with target.open("wb") as handle:
        while True:
            chunk = await upload.read(UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise AudioProvisioningError(reason, f"File exceeds the {limit}-byte limit")
            handle.write(chunk)
    os.chmod(target, 0o600)


async def _activate_audio_pair(
    request: Request,
    config: Any,
    audio_config: AudioClassifierConfig,
    provisioner: AudioModelProvisioner,
    model_value: str,
    class_map_value: str,
    validation: Any,
) -> Any:
    """Persist one validated pair, rebind live, and roll back on failure."""
    from lookout.adapters.web.app import rebind_audio_classifier

    previous_model = audio_config.model_path
    previous_class_map = audio_config.class_map_path
    audio_config.model_path = model_value
    audio_config.class_map_path = class_map_value
    try:
        await run_in_threadpool(_persist_config, request, config)
    except HTTPException as exc:
        audio_config.model_path = previous_model
        audio_config.class_map_path = previous_class_map
        return _audio_error("config_write_failed", str(exc.detail))

    try:
        await run_in_threadpool(rebind_audio_classifier, request.app)
    except Exception as exc:  # noqa: BLE001 - activation failure rolls back
        audio_config.model_path = previous_model
        audio_config.class_map_path = previous_class_map
        with suppress(Exception):
            await run_in_threadpool(_persist_config, request, config)
            await run_in_threadpool(rebind_audio_classifier, request.app)
        return _audio_error("model_load_failed", f"The model could not be activated: {exc}")

    status = _audio_capability(request)
    if audio_config.enabled and not status.get("available", False):
        audio_config.model_path = previous_model
        audio_config.class_map_path = previous_class_map
        with suppress(Exception):
            await run_in_threadpool(_persist_config, request, config)
            await run_in_threadpool(rebind_audio_classifier, request.app)
        return _audio_error(
            str(status.get("reason") or "model_load_failed"),
            "The rebound classifier is unavailable",
        )

    record = validation.to_dict()
    record["checked_at"] = datetime.now(UTC).isoformat()
    record["model_path"] = model_value
    record["class_map_path"] = class_map_value
    request.app.state.audio_validation = record
    provisioner.write_last_validation(record)
    return {
        "status": "ok",
        "validation": record,
        "config": _audio_config_snapshot(audio_config),
        "capability": status,
    }


class AudioControlsRequest(BaseModel):
    """Global acoustic controls; model paths are changed only by provisioning."""

    enabled: bool | None = None
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    sound_label_categories: dict[str, EventCategory | None] | None = None


class AudioModelSelectRequest(BaseModel):
    """Select a pair of existing basenames from the model directory."""

    model_file: str = Field(..., description="Existing model basename inside the model directory")
    class_map_file: str = Field(
        ..., description="Existing class-map basename inside the model directory"
    )


@router.get("/settings/audio")
async def get_audio_settings(request: Request) -> dict[str, Any]:
    """Report the configured acoustic classifier and its real capability state."""
    config = getattr(request.app.state, "config", None)
    audio_config = getattr(config, "audio_classifier", None)
    if not isinstance(audio_config, AudioClassifierConfig):
        audio_config = AudioClassifierConfig()
    status = _audio_capability(request)
    return {
        "config": _audio_config_snapshot(audio_config),
        "status": status,
        "provisioning": _audio_provisioning_snapshot(request, audio_config),
    }


@router.put("/settings/audio")
async def update_audio_controls(payload: AudioControlsRequest, request: Request) -> dict[str, Any]:
    """Persist global acoustic controls and rebind the classifier live."""
    from lookout.adapters.web.app import rebind_audio_classifier

    _audio_provisioning_guard(request)
    config = _require_config(request)
    audio_config = _audio_config(config)
    previous = (
        audio_config.enabled,
        audio_config.confidence_threshold,
        dict(audio_config.sound_label_categories),
    )
    if payload.enabled is not None:
        audio_config.enabled = payload.enabled
    if payload.confidence_threshold is not None:
        audio_config.confidence_threshold = payload.confidence_threshold
    if payload.sound_label_categories is not None:
        audio_config.sound_label_categories = dict(payload.sound_label_categories)
    try:
        await run_in_threadpool(_persist_config, request, config)
    except HTTPException:
        (
            audio_config.enabled,
            audio_config.confidence_threshold,
            previous_categories,
        ) = previous
        audio_config.sound_label_categories = previous_categories
        raise
    await run_in_threadpool(rebind_audio_classifier, request.app)
    return {
        "status": "ok",
        "config": _audio_config_snapshot(audio_config),
        "capability": _audio_capability(request),
    }


@router.post("/settings/audio/model/validate")
async def validate_audio_model(
    request: Request,
    model: Annotated[UploadFile | None, File()] = None,
    class_map: Annotated[UploadFile | None, File()] = None,
) -> Any:
    """Dry-run the pair validation; never mutates config or installed files."""
    _audio_provisioning_guard(request)
    config = _require_config(request)
    audio_config = _audio_config(config)
    provisioner = _audio_provisioner(request)
    factory = getattr(request.app.state, "audio_model_factory", None)

    if model is None and class_map is None:
        validation = await run_in_threadpool(
            provisioner.validate,
            audio_config.model_path,
            audio_config.class_map_path,
            sample_rate=audio_config.sample_rate,
            model_factory=factory,
        )
        return JSONResponse(
            status_code=200 if validation.valid else 422,
            content=validation.to_dict(),
        )
    if model is None or class_map is None:
        return _audio_error(
            "class_map_not_found" if model is not None else "model_not_found",
            "Both a model and a class map are required",
        )
    if _upload_suffix(model) not in ALLOWED_MODEL_SUFFIXES:
        return _audio_error("model_format_unsupported", "Only .onnx YAMNet models are supported")
    if _upload_suffix(class_map) not in ALLOWED_CLASS_MAP_SUFFIXES:
        return _audio_error("class_map_invalid", "Class maps must be .csv files")

    staging = provisioner.new_staging()
    try:
        staged_model = staging / "model.onnx"
        staged_class_map = staging / "class_map.csv"
        try:
            await _stream_upload(model, staged_model, MAX_MODEL_BYTES, "model_too_large")
            await _stream_upload(
                class_map, staged_class_map, MAX_CLASS_MAP_BYTES, "class_map_too_large"
            )
        except AudioProvisioningError as exc:
            return _audio_error(exc.reason, exc.detail)
        validation = await run_in_threadpool(
            provisioner.validate,
            staged_model,
            staged_class_map,
            sample_rate=audio_config.sample_rate,
            model_factory=factory,
        )
        return JSONResponse(
            status_code=200 if validation.valid else 422,
            content=validation.to_dict(),
        )
    finally:
        provisioner.cleanup(staging)


@router.post("/settings/audio/model")
async def upload_audio_model(
    request: Request,
    model: Annotated[UploadFile, File(...)],
    class_map: Annotated[UploadFile | None, File()] = None,
) -> Any:
    """Validate, install, activate, and persist one ONNX model plus class map."""
    _audio_provisioning_guard(request)
    config = _require_config(request)
    audio_config = _audio_config(config)
    provisioner = _audio_provisioner(request)
    if _upload_suffix(model) not in ALLOWED_MODEL_SUFFIXES:
        return _audio_error("model_format_unsupported", "Only .onnx YAMNet models are supported")
    if class_map is None:
        return _audio_error("class_map_not_found", "A class map CSV file is required")
    if _upload_suffix(class_map) not in ALLOWED_CLASS_MAP_SUFFIXES:
        return _audio_error("class_map_invalid", "Class maps must be .csv files")

    lock = getattr(request.app.state, "audio_provisioning_lock", None)
    if isinstance(lock, asyncio.Lock):
        async with lock:
            return await _handle_audio_upload(
                request, config, audio_config, provisioner, model, class_map
            )
    return await _handle_audio_upload(request, config, audio_config, provisioner, model, class_map)


async def _handle_audio_upload(
    request: Request,
    config: Any,
    audio_config: AudioClassifierConfig,
    provisioner: AudioModelProvisioner,
    model: UploadFile,
    class_map: UploadFile,
) -> Any:
    staging = provisioner.new_staging()
    try:
        staged_model = staging / "model.onnx"
        staged_class_map = staging / "class_map.csv"
        try:
            await _stream_upload(model, staged_model, MAX_MODEL_BYTES, "model_too_large")
            await _stream_upload(
                class_map, staged_class_map, MAX_CLASS_MAP_BYTES, "class_map_too_large"
            )
        except AudioProvisioningError as exc:
            return _audio_error(exc.reason, exc.detail)
        validation = await run_in_threadpool(
            provisioner.validate,
            staged_model,
            staged_class_map,
            sample_rate=audio_config.sample_rate,
            model_factory=getattr(request.app.state, "audio_model_factory", None),
        )
        if not validation.valid:
            return JSONResponse(status_code=422, content=validation.to_dict())
        try:
            hashes = {
                "model": await run_in_threadpool(file_sha256, staged_model),
                "class_map": await run_in_threadpool(file_sha256, staged_class_map),
            }
            model_value, class_map_value = provisioner.install(
                staged_model, staged_class_map, hashes
            )
        except AudioProvisioningError as exc:
            return _audio_error(exc.reason, exc.detail)
        return await _activate_audio_pair(
            request,
            config,
            audio_config,
            provisioner,
            model_value,
            class_map_value,
            validation,
        )
    finally:
        provisioner.cleanup(staging)


@router.post("/settings/audio/model/select")
async def select_audio_model(payload: AudioModelSelectRequest, request: Request) -> Any:
    """Select an existing model/class-map pair, validating before persisting it."""
    _audio_provisioning_guard(request)
    config = _require_config(request)
    audio_config = _audio_config(config)
    provisioner = _audio_provisioner(request)
    try:
        model_path, class_map_path = await run_in_threadpool(
            provisioner.select, payload.model_file, payload.class_map_file
        )
    except AudioProvisioningError as exc:
        return _audio_error(exc.reason, exc.detail)
    validation = await run_in_threadpool(
        provisioner.validate,
        model_path,
        class_map_path,
        sample_rate=audio_config.sample_rate,
        model_factory=getattr(request.app.state, "audio_model_factory", None),
    )
    if not validation.valid:
        return JSONResponse(status_code=422, content=validation.to_dict())
    return await _activate_audio_pair(
        request,
        config,
        audio_config,
        provisioner,
        provisioner.config_value(model_path.name),
        provisioner.config_value(class_map_path.name),
        validation,
    )


def _adapter_status(adapter: Any) -> dict[str, Any] | None:
    status_fn = getattr(adapter, "status", None)
    if not callable(status_fn):
        return None
    try:
        snapshot = status_fn()
    except Exception:  # noqa: BLE001 - capability reporting is best effort
        return None
    return snapshot if isinstance(snapshot, dict) else None


@router.get("/settings/vision")
async def get_vision_settings(request: Request) -> dict[str, Any]:
    """Report identity model provisioning and active face/photo backends."""
    config = getattr(request.app.state, "config", None)
    face_config = getattr(config, "face_recognition", None) if config is not None else None
    if not isinstance(face_config, FaceRecognitionConfig):
        face_config = FaceRecognitionConfig()
    photo_config = getattr(config, "photo_recognition", None) if config is not None else None
    if not isinstance(photo_config, PhotoRecognitionConfig):
        photo_config = PhotoRecognitionConfig()

    face_status = _adapter_status(getattr(request.app.state, "face_recognition", None))
    if face_status is None:
        face_status = {"available": False, "reason": "face_adapter_missing"}
    photo_status = _adapter_status(getattr(request.app.state, "photo_matcher", None))
    if photo_status is None:
        photo_status = {"available": False, "reason": "photo_matcher_missing"}

    detector_status = model_file_status(face_config.detector_model_path)
    embedding_status = model_file_status(face_config.embedding_model_path)
    photo_model_status = model_file_status(photo_config.model_path)
    return {
        "config": {
            "face_recognition": face_config.model_dump(mode="json"),
            "photo_recognition": photo_config.model_dump(mode="json"),
        },
        "face": face_status,
        "photo": photo_status,
        "provisioning": {
            "model_dir": str(resolve_model_directory()),
            "face": {
                "detector_model_path": detector_status["configured"],
                "detector_resolved_path": detector_status["resolved"],
                "detector_exists": detector_status["exists"],
                "embedding_model_path": embedding_status["configured"],
                "embedding_resolved_path": embedding_status["resolved"],
                "embedding_exists": embedding_status["exists"],
            },
            "photo": {
                "model_path": photo_model_status["configured"],
                "resolved_path": photo_model_status["resolved"],
                "exists": photo_model_status["exists"],
            },
        },
    }


def _vision_health_snapshot(request: Request) -> dict[str, Any] | None:
    """Return the cascade adapter's health snapshot without ever raising."""
    vision_adapter = getattr(request.app.state, "vision_adapter", None)
    health = getattr(vision_adapter, "health", None)
    if not callable(health):
        return None
    try:
        snapshot = health()
    except Exception:  # noqa: BLE001 - settings telemetry is best effort
        return None
    return snapshot if isinstance(snapshot, dict) else None


@router.get("/settings/ai-mode")
async def get_ai_mode(request: Request) -> dict[str, Any]:
    """Retrieve active runtime AI cascade inference mode and tier statuses."""
    vision_adapter = getattr(request.app.state, "vision_adapter", None)
    if vision_adapter is not None and hasattr(vision_adapter, "get_runtime_mode"):
        active_mode = vision_adapter.get_runtime_mode()
    else:
        active_mode = "auto"
    health = _vision_health_snapshot(request)
    return {
        "active_mode": active_mode,
        "primary_tier": health.get("primary_tier") if health else None,
        "escalation": health.get("escalation") if health else {},
        "tiers": health.get("tiers") if health else {},
    }


@router.post("/settings/ai-mode")
async def set_ai_mode(payload: AiModeRequest, request: Request) -> dict[str, Any]:
    """Dynamically switch runtime AI cascade inference mode without server restart."""
    vision_adapter = getattr(request.app.state, "vision_adapter", None)
    if vision_adapter is not None and hasattr(vision_adapter, "set_runtime_mode"):
        try:
            vision_adapter.set_runtime_mode(payload.mode)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
    return {"active_mode": payload.mode.lower(), "status": "updated"}


@router.get("/settings/links")
async def get_links_settings(request: Request) -> dict[str, Any]:
    """Return the configured public URL and the effective notification link base."""
    return _links_snapshot(getattr(request.app.state, "config", None))


@router.put("/settings/links")
async def update_links_settings(payload: LinksSettingsRequest, request: Request) -> dict[str, Any]:
    """Persist link settings and rebind the notification dispatcher atomically."""
    config = getattr(request.app.state, "config", None)
    if config is None:
        raise HTTPException(status_code=404, detail="Not configured")

    try:
        value = normalize_public_url(payload.public_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    fields_set = payload.model_fields_set
    public_provided = "public_url" in fields_set or payload.public_url is not None
    companion_provided = "companion_app_links" in fields_set
    companion_value = (
        bool(payload.companion_app_links) if payload.companion_app_links is not None else True
    )

    config_path = getattr(request.app.state, "config_path", None)
    if config_path is None:
        raise HTTPException(status_code=409, detail="Configuration path unavailable")
    path = Path(config_path)

    preserved: list[str] = []
    if path.exists():
        try:
            existing = read_config_document(path)
        except ConfigWriteError as err:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Existing configuration at {path} could not be read; refusing to overwrite"
                ),
            ) from err
        candidate = dict(existing)
        if public_provided:
            candidate["public_url"] = value
        if companion_provided:
            candidate["companion_app_links"] = companion_value
        compatibility = inspect_config_document(candidate)
        if compatibility.unknown_fields:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Configuration at {path} was written by a newer Lookout "
                    f"(unknown field(s): {', '.join(compatibility.unknown_fields)}). "
                    "Refusing to overwrite; upgrade Lookout instead of rewriting it."
                ),
            )
        if not compatibility.compatible:
            reason = compatibility.reason or "config_invalid"
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Configuration at {path} failed validation ({reason}); refusing to overwrite"
                ),
            )
        preserved = [key for key in existing if key not in {"public_url", "companion_app_links"}]
    else:
        candidate = config.model_dump(mode="json")
        if public_provided:
            candidate["public_url"] = value
        if companion_provided:
            candidate["companion_app_links"] = companion_value

    atomic_write_document(candidate, path, preserved_blocks=preserved)
    if public_provided:
        config.public_url = value
    if companion_provided:
        config.companion_app_links = companion_value

    from lookout.adapters.web.app import rebind_notification

    rebind_notification(request.app)
    return {"status": "ok", **_links_snapshot(config)}


@router.get("/settings/faces")
async def list_faces(request: Request) -> dict[str, Any]:
    """List resident face images as a view over the unified entity catalog."""
    gallery = _get_gallery_dir(request)
    media_root = _media_root(request)
    faces: list[dict[str, Any]] = []
    seen: set[Any] = set()

    def _append(resident_id: str, filename: str, path_value: str, url: str | None) -> None:
        key: Any = url or (resident_id, filename)
        if key in seen:
            return
        seen.add(key)
        faces.append(
            {
                "resident_id": resident_id,
                "filename": filename,
                "path": path_value,
                "url": url,
            }
        )

    repo = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        try:
            members = await repo.list_members(member_type="resident")
        except Exception as exc:  # noqa: BLE001 - catalog listing is best effort
            logger.warning("Could not list resident members for face gallery: %s", exc)
            members = []
        for member in members:
            for reference in union_references(member.enrolled_photos):
                try:
                    filename = photo_filename(reference)
                except ValueError:
                    continue
                resolved = resolve_entity_reference(media_root, member.id, reference)
                _append(
                    member.id,
                    filename,
                    str(resolved) if resolved is not None else reference,
                    reference_media_url(media_root, member.id, reference),
                )

    config = request.app.state.config
    if config is not None:
        for resident in getattr(config, "residents", []):
            for reference in union_references(resident.enrolled_faces):
                try:
                    filename = photo_filename(reference)
                except ValueError:
                    continue
                resolved = resolve_entity_reference(media_root, resident.id, reference)
                _append(
                    resident.id,
                    filename,
                    str(resolved) if resolved is not None else reference,
                    reference_media_url(media_root, resident.id, reference),
                )

    valid_exts = {ext.lstrip(".") for ext in ENTITY_PHOTO_EXTENSIONS}
    for p in gallery.rglob("*"):
        if not p.is_file() or p.suffix.lower().lstrip(".") not in valid_exts:
            continue
        resident_id = p.parent.name if p.parent != gallery else "unassigned"
        try:
            relative = p.resolve().relative_to(media_root.resolve())
            reference = f"/media/{relative.as_posix()}"
        except (OSError, RuntimeError, ValueError):
            reference = canonical_face_ref(resident_id, p.name)
        _append(
            resident_id,
            p.name,
            str(p),
            reference_media_url(media_root, resident_id, reference),
        )

    residents = (
        [r.model_dump() for r in config.residents]
        if config and hasattr(config, "residents")
        else []
    )
    pets = [p.model_dump() for p in config.pets] if config and hasattr(config, "pets") else []

    return {
        "faces": faces,
        "residents": residents,
        "pets": pets,
    }


@router.post("/settings/faces/upload")
async def upload_face(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    resident_id: Annotated[str, Form()] = "unassigned",
) -> dict[str, Any]:
    """Upload a resident face reference and persist it into the entity catalog."""
    try:
        safe_id = sanitize_entity_id(resident_id)
        filename = photo_filename(Path(file.filename or "face.jpg").name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    suffix = Path(filename).suffix.lower()
    if suffix not in ENTITY_PHOTO_EXTENSIONS:
        allowed = ", ".join(sorted(ENTITY_PHOTO_EXTENSIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{suffix}'. Allowed extensions: {allowed}",
        )

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_ENTITY_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="File too large. Max size is 15MB.")
    if file.size is not None and file.size > MAX_ENTITY_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="File too large. Max size is 15MB.")

    gallery = _get_gallery_dir(request)
    target_dir = gallery / safe_id
    target_dir.mkdir(parents=True, exist_ok=True)
    dest_path = target_dir / filename

    total_size = 0
    try:
        with dest_path.open("wb") as buffer:
            while chunk := await file.read(ENTITY_PHOTO_CHUNK_SIZE):
                total_size += len(chunk)
                if total_size > MAX_ENTITY_PHOTO_BYTES:
                    raise HTTPException(status_code=413, detail="File too large. Max size is 15MB.")
                buffer.write(chunk)
    except HTTPException:
        dest_path.unlink(missing_ok=True)
        raise

    media_root = _media_root(request)
    try:
        relative = dest_path.resolve().relative_to(media_root.resolve())
        reference = f"/media/{relative.as_posix()}"
    except (OSError, RuntimeError, ValueError):
        media_target = media_root / "faces" / safe_id / filename
        media_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dest_path, media_target)
        reference = canonical_face_ref(safe_id, filename)

    record = await catalog_record(request.app, safe_id)
    display_name = str(record.get("name")) if record is not None else safe_id
    enrolled = await add_reference(
        request.app,
        safe_id,
        reference,
        name=display_name,
        entity_type="resident",
    )
    await generate_reference_crop(
        request.app,
        safe_id,
        reference,
        dest_path,
        "resident",
    )

    return {
        "filename": filename,
        "resident_id": safe_id,
        "status": "uploaded",
        "path": str(dest_path),
        "url": reference_media_url(media_root, safe_id, reference),
        "enrolled_photos": enrolled,
    }


@router.delete("/settings/faces/{resident_id}/{filename}")
async def delete_face(
    resident_id: str,
    filename: str,
    request: Request,
) -> dict[str, Any]:
    """Delete an enrolled resident face reference from the catalog and disk."""
    try:
        safe_id = sanitize_entity_id(resident_id)
        safe_filename = photo_filename(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    removed, _photos = await remove_references_by_filename(request.app, safe_id, safe_filename)
    deleted = removed

    if not deleted:
        gallery = _get_gallery_dir(request)
        for path in (
            gallery / safe_id / safe_filename,
            gallery / safe_filename,
        ):
            if path.exists() and path.is_file():
                path.unlink()
                deleted = True
                break

    if not deleted:
        raise HTTPException(status_code=404, detail=f"Face file '{filename}' not found")

    return {"deleted": True, "filename": safe_filename, "resident_id": safe_id}


# ---------------------------------------------------------------------------
# Notification targets and global controls (issue #264)
# ---------------------------------------------------------------------------


class NotificationTargetPayload(BaseModel):
    """Create/edit payload for one notification target."""

    name: str | None = Field(default=None, description="Target name; immutable once created")
    target_type: str = Field(..., description="Target type (this build dispatches ntfy)")
    destination: str | None = Field(
        default=None, description="Destination endpoint; omit to keep the stored secret"
    )
    min_threat_level: str = Field(default="LOW", description="Minimum severity for this target")
    enabled: bool = Field(default=True, description="Whether this target receives dispatches")
    max_per_hour: int | None = Field(default=None, ge=0)
    cooldown_seconds: float | None = Field(default=None, ge=0.0)


class NotificationTargetUpdatePayload(BaseModel):
    """Partial edit payload; omitted destination keeps the stored secret."""

    name: str | None = Field(default=None, description="Must match the path when supplied")
    target_type: str | None = Field(default=None, description="Target type (ntfy)")
    destination: str | None = Field(default=None, description="Replacement destination")
    min_threat_level: str | None = Field(default=None, description="Minimum severity")
    enabled: bool | None = Field(default=None, description="Whether the target is active")
    max_per_hour: int | None = Field(default=None, ge=0)
    cooldown_seconds: float | None = Field(default=None, ge=0.0)


def _require_config(request: Request) -> Any:
    config = getattr(request.app.state, "config", None)
    if config is None:
        raise HTTPException(status_code=404, detail="Not configured")
    return config


def _persist_config(request: Request, config: Any) -> None:
    config_path = getattr(request.app.state, "config_path", None)
    if config_path is None:
        raise HTTPException(status_code=409, detail="Configuration path unavailable")
    try:
        atomic_write_config(config, config_path)
    except ConfigWriteError as err:
        raise HTTPException(status_code=422, detail=str(err)) from err


def _rebind(request: Request) -> None:
    from lookout.adapters.web.app import rebind_notification

    rebind_notification(request.app)


def _sanitized_validation_detail(err: ValidationError) -> str:
    """Render a validation error without echoing the submitted destination."""
    parts: list[str] = []
    for item in err.errors():
        location = ".".join(str(part) for part in item.get("loc") or ())
        message = str(item.get("msg") or "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts) or "Invalid notification settings"


def _controls_payload(config: Any) -> dict[str, Any]:
    controls = getattr(config, "notifications", None)
    if isinstance(controls, NotificationControlsConfig):
        data = controls.model_dump(mode="json")
    else:
        data = {
            "quiet_hours": [],
            "timezone": None,
            "max_per_hour": 0,
            "cooldown_seconds": 0.0,
            "event_types": None,
            "min_confidence": 0.0,
        }
    data["quiet_hours"] = [
        {
            "start": window.get("start"),
            "end": window.get("end"),
            "days": list(window.get("days") or []),
        }
        for window in (data.get("quiet_hours") or [])
    ]
    data["event_types"] = list(data.get("event_types") or [])
    return data


def _runtime_target_state(runtime: Any, name: str) -> Any:
    target_for = getattr(runtime, "target_for", None)
    if not callable(target_for):
        return None
    return target_for(name)


def _target_payload(config: Any, target: Any, runtime: Any) -> dict[str, Any]:
    controls = getattr(config, "notifications", None)
    target_state = _runtime_target_state(runtime, target.name)
    global_max = int(getattr(controls, "max_per_hour", 0) or 0)
    global_cooldown = float(getattr(controls, "cooldown_seconds", 0.0) or 0.0)
    max_per_hour = (
        target.max_per_hour if getattr(target, "max_per_hour", None) is not None else global_max
    )
    cooldown_seconds = (
        target.cooldown_seconds
        if getattr(target, "cooldown_seconds", None) is not None
        else global_cooldown
    )
    payload: dict[str, Any] = {
        "name": target.name,
        "target_type": target.target_type,
        "destination": redact_destination(getattr(target, "destination", None)),
        "destination_configured": bool(getattr(target, "destination", None)),
        "min_threat_level": target.min_threat_level.name,
        "enabled": bool(getattr(target, "enabled", True)),
        "max_per_hour": max_per_hour,
        "cooldown_seconds": cooldown_seconds,
        "last_attempt_at": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_status_code": None,
        "last_error": None,
        "suppressed_total": 0,
        "suppressed_by_reason": {},
    }
    if target_state is not None:
        payload.update(
            {
                "last_attempt_at": target_state.last_attempt_at.isoformat()
                if target_state.last_attempt_at
                else None,
                "last_success_at": target_state.last_success_at.isoformat()
                if target_state.last_success_at
                else None,
                "last_failure_at": target_state.last_failure_at.isoformat()
                if target_state.last_failure_at
                else None,
                "last_status_code": target_state.last_status_code,
                "last_error": target_state.last_error,
                "suppressed_total": target_state.suppressed_total,
                "suppressed_by_reason": dict(target_state.suppressed_by_reason),
            }
        )
    return payload


def _notification_targets_snapshot(request: Request) -> dict[str, Any]:
    config = _require_config(request)
    runtime = getattr(request.app.state, "notification_runtime", None)
    targets = [
        _target_payload(config, target, runtime)
        for target in getattr(config, "notification_targets", [])
    ]
    return {
        "targets": targets,
        "controls": _controls_payload(config),
        "status": runtime.status() if runtime is not None else None,
        "timezone_status": timezone_status(config),
    }


@router.get("/settings/notification-targets")
async def get_notification_targets(request: Request) -> dict[str, Any]:
    """Return every configured target (secrets redacted) plus global controls."""
    return _notification_targets_snapshot(request)


@router.post("/settings/notification-targets")
async def create_notification_target(
    payload: NotificationTargetPayload, request: Request
) -> dict[str, Any]:
    """Append one notification target, persist it, and rebind the runtime."""
    config = _require_config(request)
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Target name must not be blank")
    if any(target.name == name for target in config.notification_targets):
        raise HTTPException(status_code=409, detail=f"Notification target '{name}' already exists")
    if not (payload.destination or "").strip():
        raise HTTPException(status_code=422, detail="Target destination must not be blank")

    data = payload.model_dump()
    data["name"] = name
    data["target_type"] = payload.target_type.strip().lower()
    try:
        target = NotificationTargetConfig(**data)
    except ValidationError as err:
        raise HTTPException(status_code=422, detail=_sanitized_validation_detail(err)) from err
    if target.target_type not in SUPPORTED_NOTIFICATION_TARGET_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unsupported notification target type '{target.target_type}'; "
                "this build only dispatches ntfy."
            ),
        )

    config.notification_targets.append(target)
    _persist_config(request, config)
    _rebind(request)
    runtime = getattr(request.app.state, "notification_runtime", None)
    return {
        "status": "ok",
        "target": _target_payload(config, target, runtime),
    }


@router.put("/settings/notification-targets/{name}")
async def update_notification_target(
    name: str, payload: NotificationTargetUpdatePayload, request: Request
) -> dict[str, Any]:
    """Edit the named target; an omitted destination keeps the stored secret."""
    config = _require_config(request)
    index = next(
        (i for i, target in enumerate(config.notification_targets) if target.name == name),
        None,
    )
    if index is None:
        raise HTTPException(status_code=404, detail=f"Notification target '{name}' not found")
    if payload.name is not None and payload.name.strip() != name:
        raise HTTPException(status_code=422, detail="Notification target names are immutable")

    current = config.notification_targets[index]
    data = current.model_dump()
    provided = payload.model_dump(exclude_unset=True)
    for key in (
        "target_type",
        "min_threat_level",
        "enabled",
        "max_per_hour",
        "cooldown_seconds",
    ):
        if key in provided:
            value = provided[key]
            if value is None and key in ("target_type", "min_threat_level", "enabled"):
                continue
            if key == "target_type" and value is not None:
                value = str(value).strip().lower()
            data[key] = value
    if "destination" in provided and provided["destination"] is not None:
        data["destination"] = provided["destination"]
    data["name"] = name
    try:
        updated = NotificationTargetConfig(**data)
    except ValidationError as err:
        raise HTTPException(status_code=422, detail=_sanitized_validation_detail(err)) from err
    if updated.target_type not in SUPPORTED_NOTIFICATION_TARGET_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unsupported notification target type '{updated.target_type}'; "
                "this build only dispatches ntfy."
            ),
        )

    config.notification_targets[index] = updated
    _persist_config(request, config)
    _rebind(request)
    runtime = getattr(request.app.state, "notification_runtime", None)
    return {"status": "ok", "target": _target_payload(config, updated, runtime)}


@router.delete("/settings/notification-targets/{name}")
async def delete_notification_target(name: str, request: Request) -> dict[str, Any]:
    """Remove a target unless a resident still references it."""
    config = _require_config(request)
    index = next(
        (i for i, target in enumerate(config.notification_targets) if target.name == name),
        None,
    )
    if index is None:
        raise HTTPException(status_code=404, detail=f"Notification target '{name}' not found")
    for resident in getattr(config, "residents", []) or []:
        if name in (getattr(resident, "notification_targets", None) or []):
            raise HTTPException(
                status_code=409,
                detail=(f"Resident '{resident.id}' still references notification target '{name}'"),
            )

    del config.notification_targets[index]
    _persist_config(request, config)
    _rebind(request)
    return {"status": "removed", "name": name}


@router.post("/settings/notification-targets/{name}/test")
async def test_notification_target(name: str, request: Request) -> dict[str, Any]:
    """Send one real test notification through the target and record the result."""
    runtime = getattr(request.app.state, "notification_runtime", None)
    target = runtime.target_for(name) if runtime is not None else None
    if target is None:
        raise HTTPException(status_code=404, detail=f"Notification target '{name}' not found")
    if runtime is None:  # pragma: no cover - target implies a runtime
        raise HTTPException(status_code=404, detail="Notification runtime unavailable")
    target_type = str(target.target_type or "").strip().lower()
    if target_type not in SUPPORTED_NOTIFICATION_TARGET_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Notification target type '{target_type or 'unknown'}' is unsupported",
        )
    if target.dispatcher is None:
        raise HTTPException(status_code=422, detail="Notification target is not configured")

    result = await target.dispatcher.ping()
    runtime.record_test_result(name, result)
    return {
        "sent": bool(result.get("sent")),
        "status_code": result.get("status_code"),
        "destination": redact_destination(target.destination),
        "message": result.get("message"),
        "last_attempt_at": target.last_attempt_at.isoformat() if target.last_attempt_at else None,
        "last_success_at": target.last_success_at.isoformat() if target.last_success_at else None,
        "last_failure_at": target.last_failure_at.isoformat() if target.last_failure_at else None,
        "last_error": target.last_error,
    }


@router.put("/settings/notification-controls")
async def update_notification_controls(
    payload: NotificationControlsConfig, request: Request
) -> dict[str, Any]:
    """Replace the global quiet-hours, rate, and filter controls."""
    config = _require_config(request)
    config.notifications = payload
    _persist_config(request, config)
    _rebind(request)
    return _controls_payload(config)
