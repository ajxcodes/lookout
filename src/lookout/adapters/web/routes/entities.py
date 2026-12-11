"""REST API endpoints for entity reference catalog (people, pets, vehicles, things)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, field_validator

from lookout.adapters.sqlite.members import HouseholdMember, HouseholdMembersRepository
from lookout.config.schema import PetConfig, VehicleConfig

logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
MAX_PHOTO_SIZE: int = 15 * 1024 * 1024  # 15MB
CHUNK_SIZE: int = 64 * 1024  # 64KB

ENTITY_DEFAULT_EMOJI: dict[str, str] = {
    "resident": "👤",
    "pet": "🐶",
    "vehicle": "🚗",
    "thing": "📦",
}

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
    config = getattr(request.app.state, "config", None)
    base_dir = Path("./data/entities")
    if config is not None and getattr(config, "storage", None) and config.storage.base_path:
        base_dir = Path(config.storage.base_path) / "entities"
    entity_dir = base_dir / entity_id
    entity_dir.mkdir(parents=True, exist_ok=True)
    return entity_dir


def _photo_filename(value: str) -> str:
    """Return the basename of a stored photo reference or filename."""
    clean = str(value).split("?", 1)[0].split("#", 1)[0]
    return Path(clean).name


def _photo_ref(entity_id: str, filename: str) -> str:
    """Return the canonical media reference for an entity photo."""
    return f"/media/entities/{entity_id}/{_photo_filename(filename)}"


async def _catalog_record(request: Request, entity_id: str) -> dict[str, Any] | None:
    """Resolve an entity from the members repo, runtime catalog, config, or matcher."""
    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        try:
            member = await repo.get_by_id(entity_id)
        except Exception as exc:  # noqa: BLE001 - catalog lookup is best effort
            logger.warning("Could not read member '%s': %s", entity_id, exc)
            member = None
        if member is not None:
            attributes = dict(member.attributes or {})
            return {
                "id": member.id,
                "name": member.name,
                "entity_type": member.member_type,
                "species": member.species,
                "attributes": attributes,
                "emoji": attributes.get("emoji"),
                "enrolled_photos": list(member.enrolled_faces),
                "enrolled_faces": list(member.enrolled_faces),
            }

    custom_entities: dict[str, dict[str, Any]] = getattr(request.app.state, "custom_entities", {})
    if entity_id in custom_entities:
        record = dict(custom_entities[entity_id])
        record["attributes"] = dict(record.get("attributes") or {})
        record["enrolled_photos"] = list(
            record.get("enrolled_photos") or record.get("enrolled_faces") or []
        )
        return record

    config = getattr(request.app.state, "config", None)
    if config is not None:
        for pet in getattr(config, "pets", []):
            if pet.id == entity_id:
                return {
                    "id": pet.id,
                    "name": pet.name,
                    "entity_type": "pet",
                    "species": pet.species,
                    "attributes": {
                        "breed": pet.breed,
                        "color": pet.color,
                    },
                    "emoji": pet.emoji,
                    "enrolled_photos": list(pet.enrolled_photos),
                    "enrolled_faces": [],
                }
        for vehicle in getattr(config, "vehicles", []):
            if vehicle.id == entity_id:
                return {
                    "id": vehicle.id,
                    "name": vehicle.name,
                    "entity_type": "vehicle",
                    "attributes": {
                        "make": vehicle.make,
                        "model": vehicle.model,
                        "color": vehicle.color,
                        "license_plate": vehicle.license_plate,
                    },
                    "emoji": vehicle.emoji,
                    "enrolled_photos": list(vehicle.enrolled_photos),
                    "enrolled_faces": [],
                }

    svc = getattr(request.app.state, "event_service", None)
    matcher = getattr(svc, "entity_matcher", None) if svc is not None else None
    if matcher is not None:
        for pet in getattr(matcher, "pets", []):
            if pet.id == entity_id:
                return {
                    "id": pet.id,
                    "name": pet.name,
                    "entity_type": "pet",
                    "species": pet.species,
                    "attributes": {"breed": pet.breed, "color": pet.color},
                    "emoji": pet.emoji,
                    "enrolled_photos": list(pet.enrolled_photos),
                    "enrolled_faces": [],
                }
        for vehicle in getattr(matcher, "vehicles", []):
            if vehicle.id == entity_id:
                return {
                    "id": vehicle.id,
                    "name": vehicle.name,
                    "entity_type": "vehicle",
                    "attributes": {
                        "make": vehicle.make,
                        "model": vehicle.model,
                        "color": vehicle.color,
                        "license_plate": vehicle.license_plate,
                    },
                    "emoji": vehicle.emoji,
                    "enrolled_photos": list(vehicle.enrolled_photos),
                    "enrolled_faces": [],
                }
    return None


def _mutated_photo_list(photos: list[str], ref: str, *, remove: bool) -> list[str]:
    """Append or remove one canonical reference, deduplicating by filename."""
    filename = _photo_filename(ref)
    kept = [str(photo) for photo in photos if _photo_filename(str(photo)) != filename]
    return kept if remove else [*kept, ref]


async def _persist_photo_ref(
    request: Request, entity_id: str, filename: str, *, remove: bool
) -> list[str] | None:
    """Mirror a photo upload/delete into every catalog surface for a pet/vehicle."""
    record = await _catalog_record(request, entity_id)
    if record is None or record.get("entity_type") not in ("pet", "vehicle"):
        return None
    ref = _photo_ref(entity_id, filename)

    custom_entities: dict[str, dict[str, Any]] = getattr(request.app.state, "custom_entities", {})
    if entity_id in custom_entities:
        current = list(
            custom_entities[entity_id].get("enrolled_photos")
            or custom_entities[entity_id].get("enrolled_faces")
            or []
        )
        custom_entities[entity_id]["enrolled_photos"] = _mutated_photo_list(
            current, ref, remove=remove
        )

    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        try:
            member = await repo.get_by_id(entity_id)
            if member is None and not remove:
                attributes = dict(record.get("attributes") or {})
                emoji = record.get("emoji")
                if emoji and "emoji" not in attributes:
                    attributes["emoji"] = emoji
                member = HouseholdMember(
                    id=entity_id,
                    name=str(record.get("name") or entity_id),
                    member_type=str(record.get("entity_type")),
                    species=record.get("species"),
                    attributes=attributes,
                )
            if member is not None:
                member.enrolled_faces = _mutated_photo_list(
                    list(member.enrolled_faces), ref, remove=remove
                )
                await repo.save(member)
        except Exception as exc:  # noqa: BLE001 - persistence is best effort
            logger.warning("Could not persist photo reference for '%s': %s", entity_id, exc)

    config = getattr(request.app.state, "config", None)
    if config is not None:
        for pet in getattr(config, "pets", []):
            if pet.id == entity_id:
                pet.enrolled_photos = _mutated_photo_list(
                    list(pet.enrolled_photos), ref, remove=remove
                )
        for vehicle in getattr(config, "vehicles", []):
            if vehicle.id == entity_id:
                vehicle.enrolled_photos = _mutated_photo_list(
                    list(vehicle.enrolled_photos), ref, remove=remove
                )

    svc = getattr(request.app.state, "event_service", None)
    matcher = getattr(svc, "entity_matcher", None) if svc is not None else None
    if matcher is not None:
        for pet in getattr(matcher, "pets", []):
            if pet.id == entity_id:
                pet.enrolled_photos = _mutated_photo_list(
                    list(pet.enrolled_photos), ref, remove=remove
                )
        for vehicle in getattr(matcher, "vehicles", []):
            if vehicle.id == entity_id:
                vehicle.enrolled_photos = _mutated_photo_list(
                    list(vehicle.enrolled_photos), ref, remove=remove
                )

    updated = await _catalog_record(request, entity_id)
    if updated is None:
        return None
    return list(updated.get("enrolled_photos") or [])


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
                    enrolled_photos=list(member.enrolled_faces),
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
                    enrolled_photos=list(member.enrolled_faces),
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
                entities.append(
                    {
                        "id": m.id,
                        "name": m.name,
                        "entity_type": m.member_type,
                        "species": m.species,
                        "attributes": m.attributes,
                        "emoji": resolve_entity_emoji(
                            m.member_type, m.attributes, m.attributes.get("emoji")
                        ),
                        "enrolled_faces": m.enrolled_faces,
                        "enrolled_photos": m.enrolled_faces,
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
                entities.append(
                    {
                        "id": r.id,
                        "name": r.name,
                        "entity_type": "resident",
                        "attributes": {},
                        "emoji": resolve_entity_emoji("resident", {}, r.emoji),
                        "enrolled_faces": r.enrolled_faces,
                        "enrolled_photos": r.enrolled_faces,
                    }
                )
                existing_ids.add(r.id)
        for p in getattr(config, "pets", []):
            if p.id not in existing_ids:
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
                        "enrolled_photos": getattr(p, "enrolled_photos", []),
                        "enrolled_faces": [],
                    }
                )
                existing_ids.add(p.id)
        for v in getattr(config, "vehicles", []):
            if v.id not in existing_ids:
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
                        "enrolled_photos": v.enrolled_photos,
                        "enrolled_faces": [],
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
            entities.append(item)
            existing_ids.add(eid)

    return {"entities": entities}


@router.post("/entities")
async def create_or_update_entity(payload: EntityPayload, request: Request) -> dict[str, Any]:
    """Create or update an entity reference profile."""
    if not hasattr(request.app.state, "custom_entities"):
        request.app.state.custom_entities = {}

    stored_attributes = dict(payload.attributes)
    if payload.emoji is not None:
        stored_attributes["emoji"] = payload.emoji
    resolved_emoji = resolve_entity_emoji(payload.entity_type, stored_attributes, payload.emoji)

    entity_dict = {
        "id": payload.id,
        "name": payload.name,
        "entity_type": payload.entity_type,
        "species": payload.species,
        "attributes": stored_attributes,
        "emoji": resolved_emoji,
        "enrolled_photos": payload.enrolled_photos or payload.enrolled_faces,
        "enrolled_faces": payload.enrolled_faces,
    }
    request.app.state.custom_entities[payload.id] = entity_dict

    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        try:
            member = HouseholdMember(
                id=payload.id,
                name=payload.name,
                member_type=payload.entity_type,
                species=payload.species,
                enrolled_faces=payload.enrolled_photos or payload.enrolled_faces,
                attributes=stored_attributes,
            )
            await repo.save(member)
        except Exception as exc:
            logger.warning("Failed to save member to repo: %s", exc)

    # Sync into domain entity matcher if present
    svc = getattr(request.app.state, "event_service", None)
    if svc is not None and getattr(svc, "entity_matcher", None) is not None:
        matcher = svc.entity_matcher
        if payload.entity_type == "vehicle":
            from lookout.config.schema import VehicleConfig

            matcher.register_vehicle(
                VehicleConfig(
                    id=payload.id,
                    name=payload.name,
                    make=payload.attributes.get("make"),
                    model=payload.attributes.get("model"),
                    color=payload.attributes.get("color"),
                    license_plate=payload.attributes.get("license_plate"),
                    enrolled_photos=payload.enrolled_photos,
                    emoji=resolved_emoji,
                )
            )
        elif payload.entity_type == "pet":
            from lookout.config.schema import PetConfig

            matcher.register_pet(
                PetConfig(
                    id=payload.id,
                    name=payload.name,
                    species=payload.species or "dog",
                    breed=payload.attributes.get("breed"),
                    color=payload.attributes.get("color"),
                    enrolled_photos=payload.enrolled_photos,
                    emoji=resolved_emoji,
                )
            )
        elif payload.entity_type == "resident":
            from lookout.config.schema import ResidentConfig

            matcher.register_resident(
                ResidentConfig(
                    id=payload.id,
                    name=payload.name,
                    enrolled_faces=payload.enrolled_faces or payload.enrolled_photos,
                    emoji=resolved_emoji,
                )
            )

    return {"status": "ok", "entity": entity_dict, "id": payload.id}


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
    """Delete an entity profile."""
    if (
        hasattr(request.app.state, "custom_entities")
        and entity_id in request.app.state.custom_entities
    ):
        del request.app.state.custom_entities[entity_id]

    repo: HouseholdMembersRepository | None = getattr(request.app.state, "members_repo", None)
    if repo is not None:
        await repo.delete(entity_id)

    config = getattr(request.app.state, "config", None)
    if config is not None:
        config.residents = [r for r in config.residents if r.id != entity_id]
        config.pets = [p for p in config.pets if p.id != entity_id]
        config.vehicles = [v for v in config.vehicles if v.id != entity_id]

    return {"status": "ok", "deleted": True, "id": entity_id}


@router.post("/entities/{entity_id}/photos")
async def upload_entity_photo(
    entity_id: str,
    request: Request,
    file: Annotated[UploadFile, File(...)],
) -> dict[str, Any]:
    """Upload a reference photo for an entity."""
    filename = Path(file.filename or "photo.jpg").name
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{suffix}'. Allowed extensions: {allowed}",
        )

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_PHOTO_SIZE:
        raise HTTPException(
            status_code=413,
            detail="File too large. Max size is 15MB.",
        )
    if file.size is not None and file.size > MAX_PHOTO_SIZE:
        raise HTTPException(
            status_code=413,
            detail="File too large. Max size is 15MB.",
        )

    target_dir = _get_entity_photos_dir(request, entity_id)
    dest_path = target_dir / filename

    total_size = 0
    try:
        with dest_path.open("wb") as buffer:
            while chunk := await file.read(CHUNK_SIZE):
                total_size += len(chunk)
                if total_size > MAX_PHOTO_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail="File too large. Max size is 15MB.",
                    )
                buffer.write(chunk)
    except HTTPException:
        if dest_path.exists():
            dest_path.unlink(missing_ok=True)
        raise

    photos = await _persist_photo_ref(request, entity_id, filename, remove=False)

    return {
        "status": "ok",
        "filename": filename,
        "path": _photo_ref(entity_id, filename),
        "enrolled_photos": photos or [],
    }


@router.delete("/entities/{entity_id}/photos/{filename}")
async def delete_entity_photo(
    entity_id: str,
    filename: str,
    request: Request,
) -> dict[str, Any]:
    """Delete a reference photo for an entity."""
    safe_filename = Path(filename).name
    target_dir = _get_entity_photos_dir(request, entity_id)
    target_file = target_dir / safe_filename
    if target_file.exists():
        target_file.unlink()
        photos = await _persist_photo_ref(request, entity_id, safe_filename, remove=True)
        return {
            "status": "ok",
            "deleted": True,
            "filename": safe_filename,
            "enrolled_photos": photos or [],
        }
    raise HTTPException(
        status_code=404, detail=f"Photo '{safe_filename}' not found for entity '{entity_id}'"
    )
