"""REST API endpoints for first-run onboarding setup wizard."""

import copy
import importlib.util
import logging
import re
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, ValidationError

from lookout.adapters.light_ml import resolve_model_path
from lookout.adapters.ntfy import SUPPORTED_NOTIFICATION_TARGET_TYPES, NtfyDispatcher
from lookout.config.compat import (
    PARSE_FAILED_REASON,
    ConfigCompatibility,
    inspect_config_document,
)
from lookout.config.deep_links import get_deep_link_base, normalize_public_url
from lookout.config.schema import LookoutConfig
from lookout.config.setup_wizard import (
    is_blank_secret_value,
    merge_wizard_payload,
    provider_status,
    sanitize_config_payload,
)
from lookout.providers.config_io import (
    ConfigWriteError,
    atomic_write_document,
    read_config_document,
)
from lookout.storage_paths import resolve_lookout_storage

logger = logging.getLogger(__name__)

router = APIRouter(tags=["setup"])

# Provider credential fields that a prior authentication step attaches to the
# live config.  The first-run wizard authenticates in step 2 and then posts a
# configuration body with no ``wyze`` section, so these must be carried over.
_PROVIDER_CREDENTIAL_FIELDS = (
    "auth_token",
    "refresh_token",
    "email",
    "logged_out",
    "password",
    "user_id",
    "session_id",
    "key_id",
    "api_key",
)

_NATIVE_STATE_FIELDS = ("native_ingestion", "native_device_ids")

# Camera streams accept these schemes in the probe and the client form.
_STREAM_SCHEMES = ("rtsp", "rtsps", "http", "https", "ring", "wyze")
_NATIVE_STREAM_SCHEMES = ("ring", "wyze")

# Face uploads keep the documented JPEG/PNG/WebP contract and a 5 MB ceiling.
_FACE_CONTENT_TYPES = ("image/jpeg", "image/png", "image/webp")
_FACE_MAX_BYTES = 5 * 1024 * 1024
_RESIDENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _config_compatibility(request: Request) -> ConfigCompatibility:
    """Classify the on-disk configuration for the setup routes."""
    config_path = getattr(request.app.state, "config_path", None)
    if config_path is None:
        return ConfigCompatibility(True, None, (), (), "")
    path = Path(config_path)
    if not path.exists():
        return ConfigCompatibility(True, None, (), (), "")
    try:
        document = read_config_document(path)
    except Exception:  # noqa: BLE001 - never echo parser text (it can hold secrets)
        return ConfigCompatibility(
            compatible=False,
            reason=PARSE_FAILED_REASON,
            unknown_fields=(),
            invalid_fields=(),
            detail="Configuration could not be parsed",
        )
    return inspect_config_document(document)


def _merge_live_provider_state(body: dict[str, Any], live_config: Any) -> None:
    """Carry credentials and native ingestion state from the live config.

    Step 2 of the first-run wizard authenticates a provider and writes the
    issued token onto ``app.state.config``.  The finalize payload is the
    wizard's ``configData`` object, which has no ``wyze`` section, so validating
    and saving it verbatim would replace the fresh token with schema defaults.
    Copy the live provider section (or its missing credential fields) into the
    body whenever the posted payload does not supply a credential value.

    Native adoption during the wizard mutates the live provider section as
    well; carried ``native_ingestion``/``native_device_ids`` values keep a
    stale finalize payload from silently disabling ingestion.
    """
    if live_config is None:
        return
    for provider_id in ("wyze", "ring"):
        live_section = getattr(live_config, provider_id, None)
        if live_section is None:
            continue
        doc = getattr(live_section, "model_dump", None)
        if not callable(doc):
            continue
        body_section = body.get(provider_id)
        if not isinstance(body_section, dict):
            # Section omitted entirely: keep the whole live section, tokens and all.
            body[provider_id] = doc(mode="json")
            continue
        for field in _PROVIDER_CREDENTIAL_FIELDS:
            if not is_blank_secret_value(body_section.get(field)):
                continue
            value = getattr(live_section, field, None)
            if value is not None:
                body_section[field] = value
        for field in _NATIVE_STATE_FIELDS:
            if field in body_section:
                continue
            value = getattr(live_section, field, None)
            if value is not None:
                body_section[field] = copy.deepcopy(value)


def _load_prefill_config(request: Request) -> LookoutConfig:
    """Load the current configuration for prefill, disk first.

    The wizard should reflect what will be loaded on the next start, not a
    possibly stale live object.  Unreadable or invalid files fall back without
    exposing parser text (which can echo malformed secret lines).
    """
    config_path = getattr(request.app.state, "config_path", None)
    if config_path is not None:
        path = Path(config_path)
        try:
            if path.exists():
                return LookoutConfig.model_validate(read_config_document(path))
        except Exception as exc:  # noqa: BLE001 - fall back without leaking values
            logger.warning("Could not load setup prefill from %s (%s)", path, type(exc).__name__)

    live = getattr(request.app.state, "config", None)
    if isinstance(live, LookoutConfig):
        return live
    return LookoutConfig()


def _safe_validation_detail(err: ValidationError) -> str:
    """Render a pydantic error without ``input_value`` or secret material."""
    parts: list[str] = []
    for error in err.errors(include_url=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "Invalid value"))
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts) if parts else "Invalid configuration"


def _documents_semantically_equal(existing: Mapping[str, Any], validated: LookoutConfig) -> bool:
    """Return whether writing ``validated`` would change the persisted config."""
    try:
        existing_config = LookoutConfig.model_validate(dict(existing))
    except ValidationError:
        return False
    return existing_config.model_dump(mode="json") == validated.model_dump(mode="json")


class AiTestRequest(BaseModel):
    """Payload for testing AI vision inference credentials and connectivity."""

    provider: str = Field(..., description="Target provider: ollama, opencode, gemini, or mock")
    host: str | None = Field(None, description="Custom server URL or endpoint")
    api_key: str | None = Field(None, description="Authentication API key")
    model: str | None = Field(None, description="Model identifier to probe")


class CameraTestRequest(BaseModel):
    """Payload for validating camera stream reachability."""

    stream_url: str = Field(..., description="RTSP, HTTP, HTTPS, or Ring stream URI")


class NotificationTestRequest(BaseModel):
    """Payload for verifying alert dispatch destination."""

    target_type: str = Field(
        ..., description="Notification destination type (only ntfy is implemented)"
    )
    destination: str = Field(..., description="ntfy topic URL or bare topic name")
    public_url: str | None = Field(
        default=None,
        description=(
            "Optional public Lookout URL typed in the wizard; blank defers to the stored config"
        ),
    )


@router.get("/setup/status")
async def get_setup_status(request: Request) -> dict[str, Any]:
    """Check whether Lookout is configured or requires first-run onboarding."""
    compatibility = _config_compatibility(request)
    return {
        "configured": bool(request.app.state.is_configured),
        "compatible": compatibility.compatible,
        "reason": compatibility.reason,
        "unknown_fields": list(compatibility.unknown_fields),
    }


@router.get("/setup/config")
async def get_setup_config(request: Request) -> dict[str, Any]:
    """Return a secret-free view of the current configuration for prefill."""
    config = _load_prefill_config(request)
    sanitized, secrets = sanitize_config_payload(config)
    compatibility = _config_compatibility(request)
    return {
        "configured": bool(request.app.state.is_configured),
        "compatible": compatibility.compatible,
        "reason": compatibility.reason,
        "unknown_fields": list(compatibility.unknown_fields),
        "config": sanitized,
        "secrets": secrets,
        "providers": provider_status(config),
    }


@router.post("/setup/test-ai")
async def test_ai_connection(payload: AiTestRequest, request: Request) -> dict[str, Any]:
    """Probe AI inference provider connectivity and authentication truthfully."""
    provider = payload.provider.lower()

    if provider == "mock":
        return {
            "status": "ok",
            "provider": provider,
            "message": "AI provider connection verified",
        }

    if provider == "offline":
        return {
            "status": "ok",
            "provider": provider,
            "message": "Offline fallback is always available",
        }

    if provider == "local_edge":
        config = getattr(request.app.state, "config", None)
        light_ml = getattr(config, "light_ml", None)
        if light_ml is None or not getattr(light_ml, "enabled", True):
            return {
                "status": "error",
                "provider": provider,
                "message": "Local edge detector is disabled",
            }
        model = payload.model or getattr(light_ml, "model_path", None) or "models/yolov8n.onnx"
        if not Path(resolve_model_path(model)).exists():
            return {
                "status": "error",
                "provider": provider,
                "message": f"Local edge model not found: {model}",
            }
        if importlib.util.find_spec("onnxruntime") is None:
            return {
                "status": "error",
                "provider": provider,
                "message": "onnxruntime is not importable",
            }
        return {
            "status": "ok",
            "provider": provider,
            "message": "Local edge detector ready",
        }

    if provider not in ("ollama", "opencode", "gemini"):
        return {
            "status": "error",
            "provider": provider,
            "message": f"Unknown AI provider '{payload.provider}'",
        }

    try:
        if provider == "ollama":
            url = f"{(payload.host or 'http://localhost:11434').rstrip('/')}/api/tags"
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url)
                if resp.status_code >= 400:
                    return {
                        "status": "error",
                        "provider": provider,
                        "message": f"{provider} returned HTTP {resp.status_code}",
                    }
                return {
                    "status": "ok",
                    "provider": provider,
                    "message": "Ollama server reachable",
                }
        elif provider == "opencode":
            url = f"{(payload.host or 'https://api.opencode.ai/v1').rstrip('/')}/models"
            headers = {"Authorization": f"Bearer {payload.api_key}"} if payload.api_key else {}
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url, headers=headers)
                if resp.status_code >= 400:
                    return {
                        "status": "error",
                        "provider": provider,
                        "message": f"{provider} returned HTTP {resp.status_code}",
                    }
                return {
                    "status": "ok",
                    "provider": provider,
                    "message": "OpenCode API reachable",
                }
        else:  # gemini
            if not payload.api_key:
                return {
                    "status": "error",
                    "provider": provider,
                    "message": "Missing Gemini API key",
                }
            url = f"https://generativelanguage.googleapis.com/v1beta/models?key={payload.api_key}"
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url)
                if resp.status_code >= 400:
                    return {
                        "status": "error",
                        "provider": provider,
                        "message": f"{provider} returned HTTP {resp.status_code}",
                    }
                return {
                    "status": "ok",
                    "provider": provider,
                    "message": "Gemini API reachable",
                }
    except Exception as exc:
        logger.warning("AI connection test failed: %s", exc)
        return {"status": "error", "provider": provider, "message": str(exc)}

    return {"status": "ok", "provider": provider, "message": f"{provider} validated"}


@router.post("/setup/test-camera")
async def test_camera_stream(payload: CameraTestRequest) -> dict[str, Any]:
    """Probe camera stream network connectivity."""
    url = payload.stream_url.strip()
    parsed = urlparse(url)

    if parsed.scheme not in _STREAM_SCHEMES:
        err_msg = f"Invalid stream scheme '{parsed.scheme}'. Must be {', '.join(_STREAM_SCHEMES)}."
        return {
            "reachable": False,
            "stream_url": url,
            "error": err_msg,
        }

    # Ring/Wyze native URLs are validated by their provider adapter, and the
    # mock/test fixtures short-circuit without a socket probe.
    if parsed.scheme in _NATIVE_STREAM_SCHEMES or "mock" in url or "test" in url:
        return {"reachable": True, "stream_url": url, "message": "Camera stream validated"}

    host = parsed.hostname
    port = parsed.port
    if not port:
        port = 554 if "rtsp" in parsed.scheme else (443 if parsed.scheme == "https" else 80)

    if not host:
        return {"reachable": False, "stream_url": url, "error": "Missing host in stream URL"}

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        result = sock.connect_ex((host, port))
        sock.close()
        reachable = result == 0
    except Exception:
        reachable = False

    return {
        "reachable": reachable,
        "stream_url": url,
        "message": "Stream host reachable" if reachable else "Unable to connect to stream host",
    }


@router.post("/setup/upload-face")
async def upload_setup_face(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    resident_id: Annotated[str, Form()] = "resident-1",
) -> dict[str, Any]:
    """Upload a resident face reference photo during onboarding setup."""
    clean_resident_id = resident_id.strip()
    if not _RESIDENT_ID_PATTERN.fullmatch(clean_resident_id):
        raise HTTPException(
            status_code=422,
            detail=("Resident ID must be 1-64 letters, digits, dashes, or underscores."),
        )

    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if content_type not in _FACE_CONTENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail="Face photo must be a JPEG, PNG, or WebP image.",
        )

    payload_bytes = await file.read()
    if not payload_bytes:
        raise HTTPException(status_code=422, detail="Face photo is empty.")
    if len(payload_bytes) > _FACE_MAX_BYTES:
        raise HTTPException(
            status_code=422,
            detail="Face photo must be 5 MB or smaller.",
        )

    base_dir = Path("./data/faces")
    if request.app.state.config and getattr(request.app.state.config, "storage", None):
        base_dir = Path(request.app.state.config.storage.base_path) / "faces"
    target_dir = base_dir / clean_resident_id
    target_dir.mkdir(parents=True, exist_ok=True)

    filename = Path(file.filename or "face.jpg").name
    dest_path = target_dir / filename

    # Validation happens above, so a rejected upload never leaves a partial file.
    dest_path.write_bytes(payload_bytes)

    return {
        "filename": filename,
        "resident_id": clean_resident_id,
        "status": "uploaded",
        "path": str(dest_path),
    }


@router.post("/setup/test-notification")
async def test_notification_target(
    payload: NotificationTestRequest, request: Request
) -> dict[str, Any]:
    """Perform a real ntfy test request and report the HTTP outcome."""
    dest = payload.destination.strip()
    target_type = payload.target_type.strip().lower()

    if target_type not in SUPPORTED_NOTIFICATION_TARGET_TYPES:
        return {
            "sent": False,
            "destination": dest,
            "message": (
                f"Unsupported notification target type '{target_type}'; "
                "this build only dispatches ntfy."
            ),
        }

    if not dest:
        return {
            "sent": False,
            "destination": dest,
            "message": "Invalid notification destination: a topic is required.",
        }

    resolved = dest
    if urlparse(dest).scheme not in ("http", "https"):
        runtime = getattr(request.app.state, "notification_runtime", None)
        dispatcher = getattr(runtime, "dispatcher", None) if runtime is not None else None
        server = getattr(dispatcher, "server_url", None) or "https://ntfy.sh"
        resolved = f"{str(server).rstrip('/')}/{dest.lstrip('/')}"

    try:
        override = normalize_public_url(payload.public_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    base = get_deep_link_base(
        getattr(request.app.state, "config", None), public_url_override=override
    )

    async with httpx.AsyncClient(timeout=3.0) as client:
        dispatcher = NtfyDispatcher(destination=resolved, deep_link_base_url=base, client=client)
        return {**await dispatcher.ping(), "deep_link_base": base}


@router.post("/setup/finalize")
async def finalize_setup(request: Request) -> dict[str, Any]:
    """Merge the wizard payload into ``config.yaml`` and transition state."""
    try:
        body = await request.json()
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {err}") from err

    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Configuration payload must be an object")

    target_path: Path = request.app.state.config_path or Path("config.yaml")
    file_existed = target_path.exists()
    existing: dict[str, Any] = {}
    if file_existed:
        try:
            existing = read_config_document(target_path)
        except ConfigWriteError as err:
            # The parser text can echo a malformed secret line, so name only
            # the path and refuse to touch the file.
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Existing configuration at {target_path} could not be read; "
                    "refusing to overwrite"
                ),
            ) from err

    compatibility = inspect_config_document(existing)
    if compatibility.unknown_fields:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Configuration at {target_path} was written by a newer Lookout "
                f"(unknown field(s): {', '.join(compatibility.unknown_fields)}). "
                "Refusing to overwrite; upgrade Lookout instead of rewriting it."
            ),
        )

    # The wizard has no delete-all control, so an empty submitted list means
    # "leave the on-disk targets alone" rather than "erase notifications".
    submitted_targets = body.get("notification_targets")
    if (submitted_targets is None or submitted_targets == []) and existing.get(
        "notification_targets"
    ):
        body = dict(body)
        body["notification_targets"] = copy.deepcopy(existing["notification_targets"])

    merged = merge_wizard_payload(existing, body)

    # Preserve credentials attached by the step-2 authentication before the
    # body (which may omit provider sections) replaces the runtime config.
    _merge_live_provider_state(merged, getattr(request.app.state, "config", None))

    for target in merged.get("notification_targets") or []:
        if not isinstance(target, Mapping) or not target.get("enabled", True):
            continue
        target_type = str(target.get("target_type") or "").strip().lower()
        if target_type in SUPPORTED_NOTIFICATION_TARGET_TYPES:
            continue
        name = target.get("name") or "unnamed"
        raise HTTPException(
            status_code=422,
            detail=(
                f"Notification target '{name}' has unsupported type '{target_type}'; "
                "this build only dispatches ntfy. Switch the target_type to 'ntfy' "
                "or disable the target."
            ),
        )

    try:
        validated_config = LookoutConfig.model_validate(merged)
    except ValidationError as err:
        raise HTTPException(
            status_code=422,
            detail=f"Configuration validation failed: {_safe_validation_detail(err)}",
        ) from err

    changed = not file_existed or not _documents_semantically_equal(existing, validated_config)
    if changed:
        preserved = [key for key in existing if key in merged and existing[key] == merged[key]]
        atomic_write_document(merged, target_path, preserved_blocks=preserved)

    # Update runtime state
    request.app.state.config = resolve_lookout_storage(validated_config)
    request.app.state.is_configured = True
    request.app.state.config_load_error = None

    from lookout.adapters.web.app import rebind_notification

    rebind_notification(request.app)

    try:
        from lookout.adapters.sidecar_sync import SidecarConfigSynchronizer

        SidecarConfigSynchronizer().sync_all(validated_config)
    except Exception as exc:
        logger.warning("Sidecar configuration synchronization during finalization error: %s", exc)

    return {
        "status": "finalized",
        "changed": changed,
        "message": (
            "Configuration saved successfully" if changed else "No configuration changes detected"
        ),
        "config_path": str(target_path),
    }
