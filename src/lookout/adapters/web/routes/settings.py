"""REST API endpoints for runtime settings, AI cascade switching, and face gallery."""

import logging
import shutil
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from lookout.config.compat import inspect_config_document
from lookout.config.deep_links import normalize_public_url, resolve_deep_link
from lookout.providers.config_io import (
    ConfigWriteError,
    atomic_write_document,
    read_config_document,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"])


class AiModeRequest(BaseModel):
    """Payload to dynamically mutate the runtime AI cascade mode."""

    mode: str = Field(..., description="Target AI mode: auto, local_only, gemini_only, off")


class LinksSettingsRequest(BaseModel):
    """Payload for the shared notification/media link base."""

    public_url: str | None = None


def _links_snapshot(config: Any) -> dict[str, Any]:
    """Return the persisted public URL plus the effective base and its source."""
    base, source = resolve_deep_link(config)
    return {
        "public_url": getattr(config, "public_url", None) if config is not None else None,
        "deep_link_base": base,
        "deep_link_source": source,
    }


def _get_gallery_dir(request: Request) -> Path:
    """Resolve face gallery directory from configuration or default fallback."""
    config = request.app.state.config
    if config is not None:
        if getattr(config, "face_recognition", None) and config.face_recognition.gallery_dir:
            path = Path(config.face_recognition.gallery_dir)
        elif getattr(config, "storage", None) and config.storage.base_path:
            path = Path(config.storage.base_path) / "faces"
        else:
            path = Path("./data/faces")
    else:
        path = Path("./data/faces")
    path.mkdir(parents=True, exist_ok=True)
    return path


@router.get("/settings/ai-mode")
async def get_ai_mode(request: Request) -> dict[str, Any]:
    """Retrieve active runtime AI cascade inference mode."""
    vision_adapter = getattr(request.app.state, "vision_adapter", None)
    if vision_adapter is not None and hasattr(vision_adapter, "get_runtime_mode"):
        active_mode = vision_adapter.get_runtime_mode()
    else:
        active_mode = "auto"
    return {"active_mode": active_mode}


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
    """Persist only ``public_url`` and rebind the notification dispatcher."""
    config = getattr(request.app.state, "config", None)
    if config is None:
        raise HTTPException(status_code=404, detail="Not configured")

    try:
        value = normalize_public_url(payload.public_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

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
        candidate["public_url"] = value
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
        preserved = [key for key in existing if key != "public_url"]
    else:
        candidate = config.model_dump(mode="json")
        candidate["public_url"] = value

    atomic_write_document(candidate, path, preserved_blocks=preserved)
    config.public_url = value

    from lookout.adapters.web.app import rebind_notification

    rebind_notification(request.app)
    return {"status": "ok", **_links_snapshot(config)}


@router.get("/settings/faces")
async def list_faces(request: Request) -> dict[str, Any]:
    """List enrolled resident face images and household member profiles."""
    gallery_dir = _get_gallery_dir(request)
    faces: list[dict[str, str]] = []

    valid_exts = {".jpg", ".jpeg", ".png", ".webp"}
    for p in gallery_dir.rglob("*"):
        if p.is_file() and p.suffix.lower() in valid_exts:
            resident_id = p.parent.name if p.parent != gallery_dir else "unassigned"
            faces.append(
                {
                    "resident_id": resident_id,
                    "filename": p.name,
                    "path": str(p),
                }
            )

    config = request.app.state.config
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
    """Upload a resident face reference photo to the face gallery."""
    gallery_dir = _get_gallery_dir(request)
    target_dir = gallery_dir / resident_id
    target_dir.mkdir(parents=True, exist_ok=True)

    filename = Path(file.filename or "face.jpg").name
    dest_path = target_dir / filename

    with open(dest_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    return {
        "filename": filename,
        "resident_id": resident_id,
        "status": "uploaded",
        "path": str(dest_path),
    }


@router.delete("/settings/faces/{resident_id}/{filename}")
async def delete_face(
    resident_id: str,
    filename: str,
    request: Request,
) -> dict[str, Any]:
    """Delete an enrolled resident face reference photo."""
    gallery_dir = _get_gallery_dir(request)
    safe_filename = Path(filename).name

    candidates = [
        gallery_dir / resident_id / safe_filename,
        gallery_dir / safe_filename,
    ]

    deleted = False
    for path in candidates:
        if path.exists() and path.is_file():
            path.unlink()
            deleted = True
            break

    if not deleted:
        raise HTTPException(status_code=404, detail=f"Face file '{filename}' not found")

    return {"deleted": True, "filename": safe_filename, "resident_id": resident_id}
