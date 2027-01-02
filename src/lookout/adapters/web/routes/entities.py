"""REST API endpoints for entity reference catalog (people, pets, vehicles, things)."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, field_validator

from lookout.adapters.sqlite.members import HouseholdMember, HouseholdMembersRepository
from lookout.adapters.web.entity_catalog import (
    ENTITY_DEFAULT_EMOJI,
    ENTITY_PHOTO_CHUNK_SIZE,
    ENTITY_PHOTO_EXTENSIONS,
    MAX_ENTITY_PHOTO_BYTES,
    add_reference,
    canonical_entity_ref,
    catalog_record,
    delete_entity_references,
    entity_photos_dir,
    generate_reference_crop,
    photo_filename,
    remove_references_by_filename,
    replace_references,
    sanitize_entity_id,
    union_references,
)
from lookout.config.schema import PetConfig, VehicleConfig
from lookout.providers.config_io import atomic_write_config

logger = logging.getLogger(__name__)

# Backwards-compatible aliases for callers of the pre-#286 route module.
ALLOWED_EXTENSIONS: set[str] = set(ENTITY_PHOTO_EXTENSIONS)
MAX_PHOTO_SIZE: int = MAX_ENTITY_PHOTO_BYTES
CHUNK_SIZE: int = ENTITY_PHOTO_CHUNK_SIZE

ENTITY_DEFAULT_EMOJI_MAP: dict[str, str] = dict(ENTITY_DEFAULT_EMOJI)

router = APIRouter(tags=["entities"])


class EntityPayload(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    name: str = Field(..., max_length=120)
    entity_type: Literal["resident", "pet", "vehicle", "thing"] = "resident"
    emoji: str | None = Field(default=None, max_length=16)
    species: str | None = Field(default=None, max_length=80)
    attributes: dict[str, Any] = Field(default_factory=dict)
    enrolled_photos: list[str] = Field(default_factory=list)
    enrolled_faces: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _strip_and_reject_blank_name(cls, value: str) -> str:
        """Trim surrounding whitespace and refuse a blank display name."""
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped


def resolve_entity_emoji(
    entity_type: str,
    attributes: dict[str, Any] | None = None,
    explicit: str | None = None,
) -> str:
    """Resolve a display emoji: explicit value, stored attribute, then type default."""
    if explicit:
        return explicit
    if attributes and attributes.get("emoji"):
        return str(attributes["emoji"])
    return ENTITY_DEFAULT_EMOJI.get(entity_type, "👤")


def _get_entity_photos_dir(request: Request, entity_id: str) -> Path:
    """Return the media directory for an entity's uploaded photos."""
    return entity_photos_dir(getattr(request.app.state, "config", None), entity_id)


def _photo_filename(value: str) -> str:
    """Return the basename of a stored photo reference or filename."""
    return photo_filename(value)


def _photo_ref(entity_id: str, filename: str) -> str:
    """Return the canonical media reference for an entity photo."""
    return canonical_entity_ref(entity_id, filename)


async def _catalog_record(request: Request, entity_id: str) -> dict[str, Any] | None:
    """Resolve an entity from the members repo, runtime catalog, config, or matcher."""
    try:
        return await catalog_record(request.app, entity_id)
    except ValueError:
        return None


async def hydrate_entity_matcher_from_members(app: Any) -> int:
    """Register persisted pet/vehicle members into the live entity matcher.

    Resident rows are deliberately skipped: their ``enrolled_faces`` are face
    gallery references, and the deterministic face pseudo-embedding must never
    become pet/vehicle photo evidence. Returns the number of registered entries.
    """
    repo: HouseholdMembersRepository | None = getattr(app.state, "members_repo", None)
    svc = getattr(app.state, "event_service", None)
    matcher = getattr(svc, "entity_matcher", None) if svc is not None else None
    if repo is None or matcher is None:
        return 0

    registered = 0
    try:
        members = await repo.list_members()
    except Exception as exc:  # noqa: BLE001 - hydration is best effort
        logger.warning("Could not hydrate entity matcher from members: %s", exc)
        return 0

    for member in members:
        attributes = dict(member.attributes or {})
        emoji = attributes.get("emoji")
        if member.member_type == "vehicle":
            matcher.register_vehicle(
                VehicleConfig(
                    id=member.id,
                    name=member.name,
                    make=attributes.get("make"),
                    model=attributes.get("model"),
                    color=attributes.get("color"),
                    license_plate=attributes.get("license_plate"),
                    enrolled_photos=list(member.enrolled_photos),  # type: ignore[arg-type]
                    emoji=emoji or "🚗",
                )
            )
            registered += 1
        elif member.member_type == "pet":
            matcher.register_pet(
                PetConfig(
                    id=member.id,
                    name=member.name,
                    species=member.species or "dog",
                    breed=attributes.get("breed"),
                    color=attributes.get("color"),
                    enrolled_photos=list(member.enrolled_photos),  # type: ignore[arg-type]
                    emoji=emoji or "🐶",
                )
            )
            registered += 1
    return registered


@router.get("/entities")
async def list_entities(request: Request) -> dict[str, Any]:
    """List all enrolled entities across People, Pets, Vehicles, and Things."""
    entities: list[dict[str, Any]] = []

    # 1. From members repository if present
    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        try:
            members = await repo.list_members()
            for m in members:
                references = union_references(m.enrolled_photos)
                entities.append(
                    {
                        "id": m.id,
                        "name": m.name,
                        "entity_type": m.member_type,
                        "species": m.species,
                        "attributes": {
                            key: value
                            for key, value in (m.attributes or {}).items()
                            if key != "catalog_migrated"
                        },
                        "emoji": resolve_entity_emoji(
                            m.member_type, m.attributes, m.attributes.get("emoji")
                        ),
                        "enrolled_faces": list(references),
                        "enrolled_photos": list(references),
                    }
                )
        except Exception as exc:
            logger.warning("Could not list members from repo: %s", exc)

    # 2. From config if repo empty or not available
    config = getattr(request.app.state, "config", None)
    if config is not None:
        existing_ids = {e["id"] for e in entities}
        for r in getattr(config, "residents", []):
            if r.id not in existing_ids:
                references = list(r.enrolled_faces)
                entities.append(
                    {
                        "id": r.id,
                        "name": r.name,
                        "entity_type": "resident",
                        "attributes": {},
                        "emoji": resolve_entity_emoji("resident", {}, r.emoji),
                        "enrolled_faces": references,
                        "enrolled_photos": list(references),
                    }
                )
                existing_ids.add(r.id)
        for p in getattr(config, "pets", []):
            if p.id not in existing_ids:
                references = list(p.enrolled_photos)
                entities.append(
                    {
                        "id": p.id,
                        "name": p.name,
                        "entity_type": "pet",
                        "species": p.species,
                        "attributes": {
                            "breed": getattr(p, "breed", None),
                            "color": getattr(p, "color", None),
                        },
                        "emoji": resolve_entity_emoji("pet", {}, p.emoji),
                        "enrolled_photos": references,
                        "enrolled_faces": list(references),
                    }
                )
                existing_ids.add(p.id)
        for v in getattr(config, "vehicles", []):
            if v.id not in existing_ids:
                references = list(v.enrolled_photos)
                entities.append(
                    {
                        "id": v.id,
                        "name": v.name,
                        "entity_type": "vehicle",
                        "attributes": {
                            "make": v.make,
                            "model": v.model,
                            "color": v.color,
                            "license_plate": v.license_plate,
                        },
                        "emoji": resolve_entity_emoji("vehicle", {}, v.emoji),
                        "enrolled_photos": references,
                        "enrolled_faces": list(references),
                    }
                )
                existing_ids.add(v.id)

    # 3. Check runtime custom entities
    memory_entities: dict[str, dict[str, Any]] = getattr(request.app.state, "custom_entities", {})
    existing_ids = {e["id"] for e in entities}
    for eid, edata in memory_entities.items():
        if eid not in existing_ids:
            item = dict(edata)
            item["emoji"] = resolve_entity_emoji(
                edata.get("entity_type", "resident"),
                edata.get("attributes"),
                edata.get("emoji"),
            )
            references = union_references(
                edata.get("enrolled_photos") or [], edata.get("enrolled_faces") or []
            )
            item["enrolled_photos"] = references
            item["enrolled_faces"] = list(references)
            entities.append(item)
            existing_ids.add(eid)

    return {"entities": entities}


@router.post("/entities")
async def create_or_update_entity(payload: EntityPayload, request: Request) -> dict[str, Any]:
    """Create or update an entity reference profile."""
    if not hasattr(request.app.state, "custom_entities"):
        request.app.state.custom_entities = {}

    try:
        entity_id = sanitize_entity_id(payload.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    stored_attributes = dict(payload.attributes)
    if payload.emoji is not None:
        stored_attributes["emoji"] = payload.emoji
    resolved_emoji = resolve_entity_emoji(payload.entity_type, stored_attributes, payload.emoji)
    stored_attributes.setdefault("emoji", resolved_emoji)

    submitted = union_references(payload.enrolled_photos, payload.enrolled_faces)

    if payload.entity_type == "thing":
        entity_dict = {
            "id": entity_id,
            "name": payload.name,
            "entity_type": payload.entity_type,
            "species": payload.species,
            "attributes": stored_attributes,
            "emoji": resolved_emoji,
            "enrolled_photos": submitted,
            "enrolled_faces": submitted,
        }
        request.app.state.custom_entities[entity_id] = entity_dict
        repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
        if repo is not None:
            try:
                await repo.save(
                    HouseholdMember(
                        id=entity_id,
                        name=payload.name,
                        member_type=payload.entity_type,
                        species=payload.species,
                        enrolled_photos=submitted,
                        attributes=stored_attributes,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - persistence is best effort
                logger.warning("Failed to save member to repo: %s", exc)
        return {"status": "ok", "entity": entity_dict, "id": entity_id}

    try:
        await replace_references(
            request.app,
            entity_id,
            submitted,
            name=payload.name,
            entity_type=payload.entity_type,
            species=payload.species,
            attributes=stored_attributes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    record = await catalog_record(request.app, entity_id)
    return {
        "status": "ok",
        "entity": record or {"id": entity_id},
        "id": entity_id,
    }


@router.get("/entities/{entity_id}")
async def get_entity(entity_id: str, request: Request) -> dict[str, Any]:
    """Retrieve details of a single entity."""
    res = await list_entities(request)
    for ent in res.get("entities", []):
        if ent["id"] == entity_id:
            return cast(dict[str, Any], ent)
    raise HTTPException(status_code=404, detail=f"Entity '{entity_id}' not found")


@router.delete("/entities/{entity_id}")
async def delete_entity(entity_id: str, request: Request) -> dict[str, Any]:
    """Delete an entity profile and every managed reference file it owned."""
    try:
        safe_id = sanitize_entity_id(entity_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with contextlib.suppress(ValueError):
        await delete_entity_references(request.app, safe_id)

    if (
        hasattr(request.app.state, "custom_entities")
        and safe_id in request.app.state.custom_entities
    ):
        del request.app.state.custom_entities[safe_id]

    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        await repo.delete(safe_id)

    config = getattr(request.app.state, "config", None)
    if config is not None:
        config.residents = [r for r in config.residents if r.id != safe_id]
        config.pets = [p for p in config.pets if p.id != safe_id]
        config.vehicles = [v for v in config.vehicles if v.id != safe_id]
        if getattr(request.app.state, "config_path_explicit", False):
            try:
                atomic_write_config(config, request.app.state.config_path)
            except Exception as exc:  # noqa: BLE001 - members repo is durable
                logger.warning("Could not persist entity deletion to config: %s", exc)

    svc = getattr(request.app.state, "event_service", None)
    matcher = getattr(svc, "entity_matcher", None) if svc is not None else None
    if matcher is not None:
        for unregister in (
            getattr(matcher, "unregister_resident", None),
            getattr(matcher, "unregister_pet", None),
            getattr(matcher, "unregister_vehicle", None),
        ):
            if callable(unregister):
                unregister(safe_id)

    face_adapter = getattr(svc, "face_recognition", None) if svc is not None else None
    if face_adapter is None:
        face_adapter = getattr(request.app.state, "face_recognition", None)
    remove_resident = getattr(face_adapter, "remove_resident", None) if face_adapter else None
    if callable(remove_resident):
        remove_resident(safe_id)

    return {"status": "ok", "deleted": True, "id": safe_id}


@router.post("/entities/{entity_id}/photos")
async def upload_entity_photo(
    entity_id: str,
    request: Request,
    file: Annotated[UploadFile, File(...)],
    name: Annotated[str | None, Form()] = None,
    entity_type: Annotated[str | None, Form()] = None,
    camera_id: Annotated[str | None, Form()] = None,
    kind: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Upload a reference photo, creating the resident when the id is unknown."""
    try:
        safe_id = sanitize_entity_id(entity_id)
        filename = photo_filename(Path(file.filename or "photo.jpg").name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    suffix = Path(filename).suffix.lower()
    if suffix not in ENTITY_PHOTO_EXTENSIONS:
        allowed = ", ".join(sorted(ENTITY_PHOTO_EXTENSIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{suffix}'. Allowed extensions: {allowed}",
        )

    if entity_type is not None and entity_type not in ("resident", "pet", "vehicle"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported entity type '{entity_type}'. "
                "Only resident, pet, and vehicle have a reference catalog."
            ),
        )

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_ENTITY_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="File too large. Max size is 15MB.")
    if file.size is not None and file.size > MAX_ENTITY_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="File too large. Max size is 15MB.")

    record = await catalog_record(request.app, safe_id)
    resolved_type = entity_type or (
        str(record.get("entity_type")) if record is not None else "resident"
    )
    if resolved_type not in ("resident", "pet", "vehicle"):
        resolved_type = "resident"
    resolved_name = name or (str(record.get("name")) if record is not None else None)

    target_dir = entity_photos_dir(getattr(request.app.state, "config", None), safe_id)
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

    reference_path_value = canonical_entity_ref(safe_id, filename)
    camera_id_norm = camera_id.strip() if isinstance(camera_id, str) and camera_id.strip() else None
    kind_norm = kind.strip().lower() if isinstance(kind, str) and kind.strip() else None
    if kind_norm not in {None, "color", "day", "ir", "night", "unknown"}:
        kind_norm = "unknown"
    if camera_id_norm or kind_norm:
        reference: str | dict[str, Any] = {
            "path": reference_path_value,
            "camera_id": camera_id_norm,
            "kind": kind_norm or "unknown",
        }
    else:
        reference = reference_path_value
    try:
        photos = await add_reference(
            request.app,
            safe_id,
            reference,
            name=resolved_name,
            entity_type=resolved_type,
        )
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise

    await generate_reference_crop(
        request.app,
        safe_id,
        reference_path_value,
        dest_path,
        resolved_type,
    )

    return {
        "status": "ok",
        "filename": filename,
        "path": reference_path_value,
        "enrolled_photos": photos,
    }


@router.delete("/entities/{entity_id}/photos/{filename}")
async def delete_entity_photo(
    entity_id: str,
    filename: str,
    request: Request,
) -> dict[str, Any]:
    """Delete a reference photo and update every catalog projection."""
    try:
        safe_id = sanitize_entity_id(entity_id)
        safe_filename = photo_filename(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    removed, photos = await remove_references_by_filename(request.app, safe_id, safe_filename)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"Photo '{safe_filename}' not found for entity '{safe_id}'",
        )
    return {
        "status": "ok",
        "deleted": True,
        "filename": safe_filename,
        "enrolled_photos": photos,
    }
