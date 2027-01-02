"""Shared entity reference catalog: the single reference-image write path.

Residents, pets, and vehicles all persist their reference images through this
module. It keeps the members repository (canonical), the runtime config blocks,
the live entity matcher, and the face-recognition gallery in sync, and it is the
only place that adds or removes a reference file.

The repository row is the durable source of truth. Config, matcher, and face
gallery are projections rebuilt at startup and after every mutation.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.members import HouseholdMember, HouseholdMembersRepository
from lookout.config.schema import PetConfig, ResidentConfig, VehicleConfig
from lookout.domain.models import CameraEvent
from lookout.media_paths import (
    reference_crop_path,
    reference_media_url,
    resolve_entity_reference,
    unlink_reference_crop,
)
from lookout.providers.config_io import atomic_write_config

logger = logging.getLogger(__name__)

ENTITY_PHOTO_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
)
MAX_ENTITY_PHOTO_BYTES: int = 15 * 1024 * 1024  # 15MB
ENTITY_PHOTO_CHUNK_SIZE: int = 64 * 1024

ENTITY_DEFAULT_EMOJI: dict[str, str] = {
    "resident": "👤",
    "pet": "🐶",
    "vehicle": "🚗",
    "thing": "📦",
}

MATCHABLE_ENTITY_TYPES = ("resident", "pet", "vehicle")
_INTERNAL_ATTRIBUTE_KEYS = frozenset({"catalog_migrated"})


def sanitize_entity_id(value: str) -> str:
    """Return a safe entity id, rejecting empty/``.``/``..``/separators.

    Legacy ids are preserved as-is rather than re-slugified so migration never
    renames a directory the operator already has.
    """
    raw = str(value or "").strip()
    if not raw or raw in (".", ".."):
        raise ValueError("entity id must not be empty")
    if "/" in raw or "\\" in raw or "\x00" in raw:
        raise ValueError("entity id must not contain path separators")
    return raw


def reference_path(value: Any) -> str:
    """Extract the path string from a legacy/structured reference value."""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        raw = value.get("path")
        return str(raw) if raw is not None else ""
    raw = getattr(value, "path", None)
    if raw is not None:
        return str(raw)
    return str(value or "")


def reference_metadata(value: Any) -> dict[str, Any] | None:
    """Return normalized metadata for a structured reference, else None."""
    if isinstance(value, Mapping):
        path = str(value.get("path") or "").strip()
        if not path:
            return None
        camera_id = value.get("camera_id")
        camera_id_norm = str(camera_id).strip() if camera_id is not None else None
        camera_id_norm = camera_id_norm or None
        kind = str(value.get("kind") or "unknown").strip().lower() or "unknown"
        if kind not in {"color", "day", "ir", "night", "unknown"}:
            kind = "unknown"
        if camera_id_norm is None and kind == "unknown":
            return None
        return {"path": path, "camera_id": camera_id_norm, "kind": kind}
    path_attr = getattr(value, "path", None)
    if path_attr is None or isinstance(value, str):
        return None
    path = str(path_attr).strip()
    if not path:
        return None
    camera_id = getattr(value, "camera_id", None)
    camera_id_norm = str(camera_id).strip() if camera_id is not None else None
    camera_id_norm = camera_id_norm or None
    kind = str(getattr(value, "kind", "unknown") or "unknown").strip().lower() or "unknown"
    if kind not in {"color", "day", "ir", "night", "unknown"}:
        kind = "unknown"
    if camera_id_norm is None and kind == "unknown":
        return None
    return {"path": path, "camera_id": camera_id_norm, "kind": kind}


def photo_filename(value: Any) -> str:
    """Return the basename of a stored reference, rejecting traversal values."""
    clean = reference_path(value).split("?", 1)[0].split("#", 1)[0].strip()
    name = Path(clean).name
    if not name or name in (".", ".."):
        raise ValueError("photo reference must have a valid filename")
    return name


def canonical_entity_ref(entity_id: str, filename: str) -> str:
    """Return the canonical media reference for an entity photo."""
    return f"/media/entities/{sanitize_entity_id(entity_id)}/{photo_filename(filename)}"


def canonical_face_ref(resident_id: str, filename: str) -> str:
    """Return the canonical media reference for a face-gallery photo."""
    return f"/media/faces/{sanitize_entity_id(resident_id)}/{photo_filename(filename)}"


def gallery_dir(config: Any) -> Path:
    """Resolve the face-gallery directory without changing the legacy location."""
    path: Path
    if config is not None and getattr(config, "face_recognition", None):
        configured = getattr(config.face_recognition, "gallery_dir", None)
        if configured:
            path = Path(configured)
        elif getattr(config, "storage", None) and config.storage.base_path:
            path = Path(config.storage.base_path) / "faces"
        else:
            path = Path("./data/faces")
    elif config is not None and getattr(config, "storage", None) and config.storage.base_path:
        path = Path(config.storage.base_path) / "faces"
    else:
        path = Path("./data/faces")
    path.mkdir(parents=True, exist_ok=True)
    return path


def entity_photos_dir(config: Any, entity_id: str) -> Path:
    """Return the media directory for an entity's uploaded photos."""
    safe_id = sanitize_entity_id(entity_id)
    if config is not None and getattr(config, "storage", None) and config.storage.base_path:
        base = Path(config.storage.base_path) / "entities"
    else:
        base = Path("./data/entities")
    directory = base / safe_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _reference_identity(value: Any) -> tuple[str, str | None, str] | None:
    path = reference_path(value).strip()
    if not path:
        return None
    meta = reference_metadata(value)
    if meta is None:
        return (path, None, "unknown")
    camera_id = meta.get("camera_id")
    kind = str(meta.get("kind") or "unknown")
    return (path, str(camera_id) if camera_id else None, kind)


def union_references(*groups: Iterable[Any]) -> list[Any]:
    """Union reference groups preserving order and deduping by identity."""
    ordered: list[Any] = []
    seen: set[tuple[str, str | None, str]] = set()
    for group in groups:
        for item in group or ():
            ident = _reference_identity(item)
            if ident is None or ident in seen:
                continue
            seen.add(ident)
            meta = reference_metadata(item)
            if meta is None:
                if isinstance(item, str):
                    ordered.append(item.strip())
                else:
                    ordered.append(reference_path(item).strip())
            else:
                ordered.append(meta)
    return ordered


def _media_root(app: Any) -> Path:
    state = getattr(app, "state", None)
    media_dir = getattr(state, "media_dir", None) if state is not None else None
    if media_dir:
        return Path(media_dir)
    config = getattr(state, "config", None) if state is not None else None
    if config is not None and getattr(config, "storage", None) and config.storage.base_path:
        return Path(config.storage.base_path)
    return Path("./data")


def _config(app: Any) -> Any:
    state = getattr(app, "state", None)
    return getattr(state, "config", None) if state is not None else None


def _public_attributes(attributes: dict[str, Any] | None) -> dict[str, Any]:
    return {
        key: value
        for key, value in (attributes or {}).items()
        if key not in _INTERNAL_ATTRIBUTE_KEYS
    }


def _entry_refs(entity_type: str, entry: Any) -> list[Any]:
    if entity_type == "resident":
        return list(getattr(entry, "enrolled_faces", []) or [])
    return list(getattr(entry, "enrolled_photos", []) or [])


def _find_config_entry(config: Any, entity_id: str) -> tuple[str, Any] | None:
    if config is None:
        return None
    for resident in getattr(config, "residents", []) or []:
        if resident.id == entity_id:
            return ("resident", resident)
    for pet in getattr(config, "pets", []) or []:
        if pet.id == entity_id:
            return ("pet", pet)
    for vehicle in getattr(config, "vehicles", []) or []:
        if vehicle.id == entity_id:
            return ("vehicle", vehicle)
    return None


def _config_refs_for_id(config: Any, entity_id: str) -> list[str]:
    entry = _find_config_entry(config, entity_id)
    if entry is None:
        return []
    entity_type, record = entry
    return _entry_refs(entity_type, record)


def _matcher(app: Any) -> Any:
    state = getattr(app, "state", None)
    service = getattr(state, "event_service", None) if state is not None else None
    return getattr(service, "entity_matcher", None) if service is not None else None


def _face_adapter(app: Any) -> Any:
    state = getattr(app, "state", None)
    service = getattr(state, "event_service", None) if state is not None else None
    adapter = getattr(service, "face_recognition", None) if service is not None else None
    if adapter is not None:
        return adapter
    return getattr(state, "face_recognition", None) if state is not None else None


def _display_name(entity_id: str) -> str:
    words = [part for part in str(entity_id).replace("_", "-").split("-") if part]
    return " ".join(word.capitalize() for word in words) or str(entity_id)


async def catalog_record(app: Any, entity_id: str) -> dict[str, Any] | None:
    """Resolve one entity from the members repo, runtime catalog, config, or matcher."""
    config = _config(app)
    repo: HouseholdMembersRepository | None = getattr(app.state, "members_repo", None)

    if repo is not None:
        try:
            member = await repo.get_by_id(entity_id)
        except Exception as exc:  # noqa: BLE001 - catalog lookup is best effort
            logger.warning("Could not read member '%s': %s", entity_id, exc)
            member = None
        if member is not None:
            attributes = _public_attributes(member.attributes)
            references = union_references(
                member.enrolled_photos, _config_refs_for_id(config, entity_id)
            )
            return {
                "id": member.id,
                "name": member.name,
                "entity_type": member.member_type,
                "species": member.species,
                "attributes": attributes,
                "emoji": attributes.get("emoji"),
                "enrolled_photos": references,
                "enrolled_faces": list(references),
            }

    custom_entities: dict[str, dict[str, Any]] = getattr(app.state, "custom_entities", {}) or {}
    if entity_id in custom_entities:
        record = dict(custom_entities[entity_id])
        custom_attributes = _public_attributes(record.get("attributes"))
        record["attributes"] = custom_attributes
        record["emoji"] = record.get("emoji") or custom_attributes.get("emoji")
        references = union_references(
            record.get("enrolled_photos") or [],
            record.get("enrolled_faces") or [],
            _config_refs_for_id(config, entity_id),
        )
        record["enrolled_photos"] = references
        record["enrolled_faces"] = list(references)
        return record

    if config is not None:
        entry = _find_config_entry(config, entity_id)
        if entry is not None:
            entity_type, item = entry
            config_attributes: dict[str, Any] = {"emoji": getattr(item, "emoji", None)}
            if entity_type == "pet":
                config_attributes.update(
                    {"breed": getattr(item, "breed", None), "color": getattr(item, "color", None)}
                )
            elif entity_type == "vehicle":
                config_attributes.update(
                    {
                        "make": getattr(item, "make", None),
                        "model": getattr(item, "model", None),
                        "color": getattr(item, "color", None),
                        "license_plate": getattr(item, "license_plate", None),
                    }
                )
            references = _entry_refs(entity_type, item)
            return {
                "id": item.id,
                "name": item.name,
                "entity_type": entity_type,
                "species": getattr(item, "species", None) if entity_type == "pet" else None,
                "attributes": _public_attributes(config_attributes),
                "emoji": getattr(item, "emoji", None),
                "enrolled_photos": list(references),
                "enrolled_faces": list(references),
            }

    matcher = _matcher(app)
    if matcher is not None:
        for entity_type, catalog in (
            ("resident", getattr(matcher, "residents", []) or []),
            ("pet", getattr(matcher, "pets", []) or []),
            ("vehicle", getattr(matcher, "vehicles", []) or []),
        ):
            for item in catalog:
                if item.id == entity_id:
                    references = _entry_refs(entity_type, item)
                    return {
                        "id": item.id,
                        "name": item.name,
                        "entity_type": entity_type,
                        "species": getattr(item, "species", None) if entity_type == "pet" else None,
                        "attributes": _public_attributes({"emoji": getattr(item, "emoji", None)}),
                        "emoji": getattr(item, "emoji", None),
                        "enrolled_photos": list(references),
                        "enrolled_faces": list(references),
                    }
    return None


def _upsert_config(
    config: Any,
    member: HouseholdMember,
    references: list[str],
    attributes: dict[str, Any],
) -> None:
    """Project the member row into the runtime config block, preserving fields."""
    emoji = (
        str(attributes.get("emoji") or "")
        or ENTITY_DEFAULT_EMOJI.get(member.member_type, "👤")
        or "👤"
    )

    if member.member_type == "resident":
        for resident in getattr(config, "residents", []) or []:
            if resident.id == member.id:
                resident.name = member.name
                resident.enrolled_faces = list(references)
                if attributes.get("emoji"):
                    resident.emoji = str(attributes["emoji"])
                return
        config.residents.append(
            ResidentConfig(
                id=member.id,
                name=member.name,
                notification_targets=list(member.notification_targets),
                enrolled_faces=list(references),
                emoji=emoji,
            )
        )
        return

    if member.member_type == "pet":
        for pet in getattr(config, "pets", []) or []:
            if pet.id == member.id:
                pet.name = member.name
                pet.enrolled_photos = list(references)
                if member.species:
                    pet.species = member.species
                if attributes.get("breed") is not None:
                    pet.breed = attributes.get("breed")
                if attributes.get("color") is not None:
                    pet.color = attributes.get("color")
                if attributes.get("emoji"):
                    pet.emoji = str(attributes["emoji"])
                return
        config.pets.append(
            PetConfig(
                id=member.id,
                name=member.name,
                species=member.species or str(attributes.get("species") or "dog"),
                breed=attributes.get("breed"),
                color=attributes.get("color"),
                enrolled_photos=list(references),
                emoji=emoji,
            )
        )
        return

    if member.member_type == "vehicle":
        for vehicle in getattr(config, "vehicles", []) or []:
            if vehicle.id == member.id:
                vehicle.name = member.name
                vehicle.enrolled_photos = list(references)
                for key in ("make", "model", "color", "license_plate"):
                    if attributes.get(key) is not None:
                        setattr(vehicle, key, attributes.get(key))
                if attributes.get("emoji"):
                    vehicle.emoji = str(attributes["emoji"])
                return
        config.vehicles.append(
            VehicleConfig(
                id=member.id,
                name=member.name,
                make=attributes.get("make"),
                model=attributes.get("model"),
                color=attributes.get("color"),
                license_plate=attributes.get("license_plate"),
                enrolled_photos=list(references),
                emoji=emoji,
            )
        )


def _mirror_custom_entities(
    app: Any,
    member: HouseholdMember,
    references: list[str],
    attributes: dict[str, Any],
) -> None:
    custom_entities = getattr(app.state, "custom_entities", None)
    if not isinstance(custom_entities, dict):
        return
    record = dict(custom_entities.get(member.id) or {})
    record.update(
        {
            "id": member.id,
            "name": member.name,
            "entity_type": member.member_type,
            "species": member.species,
            "attributes": dict(attributes),
            "emoji": attributes.get("emoji") or ENTITY_DEFAULT_EMOJI.get(member.member_type),
            "enrolled_photos": list(references),
            "enrolled_faces": list(references),
        }
    )
    custom_entities[member.id] = record


def _register_matcher(
    app: Any,
    member: HouseholdMember,
    references: list[str],
    attributes: dict[str, Any],
) -> None:
    matcher = _matcher(app)
    if matcher is None:
        return
    emoji = (
        str(attributes.get("emoji") or "") or ENTITY_DEFAULT_EMOJI.get(member.member_type) or "👤"
    )
    if member.member_type == "resident":
        matcher.register_resident(
            ResidentConfig(
                id=member.id,
                name=member.name,
                notification_targets=list(member.notification_targets),
                enrolled_faces=list(references),
                emoji=emoji,
            )
        )
    elif member.member_type == "pet":
        matcher.register_pet(
            PetConfig(
                id=member.id,
                name=member.name,
                species=member.species or "dog",
                breed=attributes.get("breed"),
                color=attributes.get("color"),
                enrolled_photos=list(references),
                emoji=emoji,
            )
        )
    elif member.member_type == "vehicle":
        matcher.register_vehicle(
            VehicleConfig(
                id=member.id,
                name=member.name,
                make=attributes.get("make"),
                model=attributes.get("model"),
                color=attributes.get("color"),
                license_plate=attributes.get("license_plate"),
                enrolled_photos=list(references),
                emoji=emoji,
            )
        )


def _apply_face_adapter(app: Any, member: HouseholdMember, references: list[str]) -> None:
    if member.member_type != "resident":
        return
    adapter = _face_adapter(app)
    replace = getattr(adapter, "replace_resident_faces", None) if adapter is not None else None
    if callable(replace):
        replace(member.id, list(references))


def _persist_config(app: Any) -> None:
    if not getattr(app.state, "config_path_explicit", False):
        return
    config = _config(app)
    config_path = getattr(app.state, "config_path", None)
    if config is None or config_path is None:
        return
    try:
        atomic_write_config(config, config_path)
    except Exception as exc:  # noqa: BLE001 - members repo is the durable source
        logger.warning("Could not persist entity references to config: %s", exc)


async def replace_references(
    app: Any,
    entity_id: str,
    references: list[Any],
    *,
    name: str | None = None,
    entity_type: str = "resident",
    species: str | None = None,
    attributes: dict[str, Any] | None = None,
    persist_config: bool = True,
) -> list[Any]:
    """Replace every reference for one entity across all catalog projections."""
    safe_id = sanitize_entity_id(entity_id)
    config = _config(app)
    repo: HouseholdMembersRepository | None = getattr(app.state, "members_repo", None)

    if entity_type not in MATCHABLE_ENTITY_TYPES:
        raise ValueError(f"entity type '{entity_type}' has no reference catalog")

    previous_member: HouseholdMember | None = None
    if repo is not None:
        try:
            previous_member = await repo.get_by_id(safe_id)
        except Exception as exc:  # noqa: BLE001 - lookup fallback is best effort
            logger.warning("Could not read member '%s': %s", safe_id, exc)

    config_entry = _find_config_entry(config, safe_id)
    inherited_type, inherited = config_entry if config_entry is not None else (entity_type, None)
    effective_type = entity_type or inherited_type
    if previous_member is not None and previous_member.member_type in MATCHABLE_ENTITY_TYPES:
        effective_type = previous_member.member_type

    inherited_refs = _entry_refs(inherited_type, inherited) if inherited is not None else []
    merged_attributes = _public_attributes(
        previous_member.attributes if previous_member is not None else None
    )
    merged_attributes.update(_public_attributes(attributes))
    if previous_member is not None and previous_member.attributes.get("emoji"):
        merged_attributes.setdefault("emoji", previous_member.attributes.get("emoji"))
    if inherited is not None and getattr(inherited, "emoji", None):
        merged_attributes.setdefault("emoji", inherited.emoji)

    resolved_name = (
        name
        or (previous_member.name if previous_member is not None else None)
        or (getattr(inherited, "name", None) if inherited is not None else None)
        or _display_name(safe_id)
    )
    resolved_species = (
        species
        if species is not None
        else (previous_member.species if previous_member is not None else None)
        or (getattr(inherited, "species", None) if inherited is not None else None)
    )

    canonical = union_references(references)
    if previous_member is None and not canonical:
        canonical = union_references(inherited_refs)

    member = previous_member or HouseholdMember(
        id=safe_id,
        name=resolved_name,
        member_type=effective_type,
        species=resolved_species,
        attributes=dict(merged_attributes),
    )
    previous_snapshot = (
        HouseholdMember(
            id=previous_member.id,
            name=previous_member.name,
            member_type=previous_member.member_type,
            species=previous_member.species,
            enrolled_photos=list(previous_member.enrolled_photos),
            notification_targets=list(previous_member.notification_targets),
            attributes=dict(previous_member.attributes),
            created_at=previous_member.created_at,
            updated_at=previous_member.updated_at,
        )
        if previous_member is not None
        else None
    )
    config_snapshot = None
    if config is not None:
        config_snapshot = (
            [resident.model_copy(deep=True) for resident in getattr(config, "residents", [])],
            [pet.model_copy(deep=True) for pet in getattr(config, "pets", [])],
            [vehicle.model_copy(deep=True) for vehicle in getattr(config, "vehicles", [])],
        )

    try:
        member.name = resolved_name
        member.member_type = effective_type
        member.species = resolved_species
        member.enrolled_photos = list(canonical)
        member.attributes = dict(merged_attributes)
        member.attributes["catalog_migrated"] = True

        if repo is not None:
            await repo.save(member)
        if config is not None:
            _upsert_config(config, member, canonical, merged_attributes)
        _mirror_custom_entities(app, member, canonical, merged_attributes)
        _register_matcher(app, member, canonical, merged_attributes)
        _apply_face_adapter(app, member, canonical)
        if persist_config:
            _persist_config(app)
    except Exception:
        logger.exception("Could not update reference catalog for '%s'", safe_id)
        if repo is not None:
            try:
                if previous_snapshot is not None:
                    await repo.save(previous_snapshot)
                else:
                    await repo.delete(safe_id)
            except Exception:  # noqa: BLE001 - rollback is best effort
                logger.warning("Could not roll back member '%s'", safe_id)
        if config is not None and config_snapshot is not None:
            residents, pets, vehicles = config_snapshot
            config.residents = residents
            config.pets = pets
            config.vehicles = vehicles
        raise

    return list(canonical)


def _unlink_if_inside(path: Path, media_root: Path) -> bool:
    try:
        root = media_root.resolve()
        target = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if target != root and root not in target.parents:
        return False
    if not target.is_file():
        return False
    try:
        target.unlink()
        return True
    except OSError:
        return False


async def generate_reference_crop(
    app: Any,
    entity_id: str,
    reference: str | dict[str, Any] | None,
    source_path: str | Path,
    entity_type: str,
) -> bool:
    """Generate and atomically install an auto-crop sidecar for a reference.

    The original upload is never modified. Returns ``True`` only when a crop
    sidecar was written; any unavailable cropper, missing subject, or failure
    removes a stale sidecar and returns ``False`` without raising.
    """
    media_root = _media_root(app)
    try:
        safe_id = sanitize_entity_id(entity_id)
    except ValueError:
        return False
    crop_path = reference_crop_path(media_root, safe_id, reference)

    def _remove_stale() -> None:
        with contextlib.suppress(Exception):
            unlink_reference_crop(media_root, safe_id, reference)

    if crop_path is None:
        return False

    cropper = getattr(getattr(app, "state", None), "reference_cropper", None)
    crop_fn = getattr(cropper, "crop_for_entity", None)
    if cropper is None or not callable(crop_fn) or not bool(getattr(cropper, "available", False)):
        _remove_stale()
        return False
    try:
        image_bytes = Path(source_path).read_bytes()
    except OSError:
        _remove_stale()
        return False

    try:
        crop_bytes = await asyncio.to_thread(crop_fn, image_bytes, entity_type)
    except Exception:  # noqa: BLE001 - crop failure falls back to original
        logger.debug("Reference auto-crop failed for %s", safe_id, exc_info=True)
        _remove_stale()
        return False
    if not isinstance(crop_bytes, (bytes, bytearray)) or not crop_bytes:
        _remove_stale()
        return False

    tmp_path: str | None = None
    try:
        crop_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(crop_path.parent), prefix=f".{crop_path.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "wb") as handle:
            handle.write(bytes(crop_bytes))
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, crop_path)
        tmp_path = None
        return True
    except Exception:  # noqa: BLE001 - upload flow must never fail on cropping
        logger.debug("Could not write reference crop for %s", safe_id, exc_info=True)
        _remove_stale()
        return False
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


async def add_reference(
    app: Any,
    entity_id: str,
    reference: str | dict[str, Any],
    *,
    name: str | None = None,
    entity_type: str = "resident",
) -> list[Any]:
    """Add one reference, deduping by basename and unlinking a superseded file."""
    safe_id = sanitize_entity_id(entity_id)
    record = await catalog_record(app, safe_id)
    current = list(record.get("enrolled_photos") or []) if record is not None else []
    filename = photo_filename(reference)
    meta = reference_metadata(reference)
    ref_path = reference_path(reference).strip()
    stored_reference: str | dict[str, Any] = meta if meta is not None else ref_path

    superseded = [
        existing
        for existing in current
        if _safe_filename(existing) == filename and reference_path(existing).strip() != ref_path
    ]
    kept = [existing for existing in current if _safe_filename(existing) != filename]
    resolved_type = (
        str(record.get("entity_type")) if record is not None else entity_type
    ) or entity_type
    if resolved_type not in MATCHABLE_ENTITY_TYPES:
        raise ValueError(f"entity type '{resolved_type}' has no reference catalog")
    resolved_name = name or (str(record.get("name")) if record is not None else None)
    resolved_species = record.get("species") if record is not None else None
    resolved_attributes = dict(record.get("attributes") or {}) if record is not None else {}

    updated = await replace_references(
        app,
        safe_id,
        [*kept, stored_reference],
        name=resolved_name,
        entity_type=resolved_type,
        species=resolved_species,
        attributes=resolved_attributes,
    )

    media_root = _media_root(app)
    new_path = resolve_entity_reference(media_root, safe_id, ref_path)
    for old_reference in superseded:
        old_path = resolve_entity_reference(media_root, safe_id, reference_path(old_reference))
        if old_path is None:
            continue
        if new_path is not None and old_path.resolve() == new_path.resolve():
            continue
        _unlink_if_inside(old_path, media_root)
        unlink_reference_crop(media_root, safe_id, reference_path(old_reference))
    return updated


def _safe_filename(reference: str) -> str:
    try:
        return photo_filename(reference)
    except ValueError:
        return ""


async def remove_references_by_filename(
    app: Any, entity_id: str, filename: str
) -> tuple[bool, list[str]]:
    """Remove every reference with ``filename`` and delete its managed files."""
    safe_id = sanitize_entity_id(entity_id)
    safe_filename = photo_filename(filename)
    record = await catalog_record(app, safe_id)
    if record is None:
        return (False, [])

    current = list(record.get("enrolled_photos") or [])
    removed_refs = [ref for ref in current if _safe_filename(ref) == safe_filename]
    kept = [ref for ref in current if _safe_filename(ref) != safe_filename]

    if removed_refs:
        updated = await replace_references(
            app,
            safe_id,
            kept,
            name=str(record.get("name") or "") or None,
            entity_type=str(record.get("entity_type") or "resident"),
            species=record.get("species"),
            attributes=dict(record.get("attributes") or {}),
        )
    else:
        updated = current

    media_root = _media_root(app)
    deleted = False
    for reference in removed_refs:
        resolved = resolve_entity_reference(media_root, safe_id, reference)
        if resolved is not None and _unlink_if_inside(resolved, media_root):
            deleted = True
        unlink_reference_crop(media_root, safe_id, reference)

    for directory in (
        media_root / "entities" / safe_id,
        media_root / "faces" / safe_id,
    ):
        candidate = directory / safe_filename
        if _unlink_if_inside(candidate, media_root):
            deleted = True

    return (bool(removed_refs) or deleted, list(updated))


async def delete_entity_references(app: Any, entity_id: str) -> bool:
    """Remove every managed reference file for an entity being deleted."""
    safe_id = sanitize_entity_id(entity_id)
    record = await catalog_record(app, safe_id)
    filenames = sorted(
        {
            _safe_filename(reference)
            for reference in (record.get("enrolled_photos") if record is not None else []) or []
        }
        - {""}
    )
    deleted = False
    for filename in filenames:
        removed, _updated = await remove_references_by_filename(app, safe_id, filename)
        deleted = deleted or removed

    media_root = _media_root(app)
    for directory in (
        media_root / "entities" / safe_id,
        media_root / "faces" / safe_id,
        media_root / "crops" / "entities" / safe_id,
        media_root / "crops" / "faces" / safe_id,
    ):
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if _unlink_if_inside(path, media_root):
                deleted = True
        with contextlib.suppress(OSError):
            directory.rmdir()
    return deleted


async def build_reference_index(app: Any) -> dict[str, Any]:
    """Build the entity id/name -> reference-photo index for an event payload."""
    media_root = _media_root(app)
    by_id: dict[str, dict[str, Any]] = {}
    by_name: dict[str, str] = {}

    def _add(
        entity_id: str,
        name: str,
        entity_type: str,
        references: Iterable[str],
        species: str | None = None,
    ) -> None:
        if not entity_id:
            return
        existing = by_id.get(entity_id)
        merged = union_references(
            (existing.get("photos") or []) if existing is not None else [],
            references,
        )
        by_id[entity_id] = {
            "id": entity_id,
            "name": name or (existing.get("name") if existing is not None else entity_id),
            "entity_type": entity_type
            or (existing.get("entity_type") if existing is not None else None),
            "species": species,
            "photos": merged,
            "photo": existing.get("photo") if existing is not None else None,
        }
        if name:
            by_name.setdefault(name, entity_id)

    repo: HouseholdMembersRepository | None = getattr(app.state, "members_repo", None)
    if repo is not None:
        try:
            for member in await repo.list_members():
                _add(
                    member.id,
                    member.name,
                    member.member_type,
                    union_references(
                        member.enrolled_photos, _config_refs_for_id(_config(app), member.id)
                    ),
                    member.species,
                )
        except Exception as exc:  # noqa: BLE001 - the index is best effort
            logger.warning("Could not read members for reference index: %s", exc)

    config = _config(app)
    if config is not None:
        for resident in getattr(config, "residents", []) or []:
            _add(
                resident.id,
                resident.name,
                "resident",
                union_references(resident.enrolled_faces),
            )
        for pet in getattr(config, "pets", []) or []:
            _add(
                pet.id,
                pet.name,
                "pet",
                union_references(pet.enrolled_photos),
                pet.species,
            )
        for vehicle in getattr(config, "vehicles", []) or []:
            _add(vehicle.id, vehicle.name, "vehicle", union_references(vehicle.enrolled_photos))

    custom_entities: dict[str, dict[str, Any]] = getattr(app.state, "custom_entities", {}) or {}
    for entity_id, record in custom_entities.items():
        _add(
            entity_id,
            str(record.get("name") or entity_id),
            str(record.get("entity_type") or "resident"),
            union_references(
                record.get("enrolled_photos") or [],
                record.get("enrolled_faces") or [],
            ),
        )

    matcher = _matcher(app)
    if matcher is not None:
        for resident in getattr(matcher, "residents", []) or []:
            _add(resident.id, resident.name, "resident", union_references(resident.enrolled_faces))
        for pet in getattr(matcher, "pets", []) or []:
            _add(
                pet.id,
                pet.name,
                "pet",
                union_references(pet.enrolled_photos),
                pet.species,
            )
        for vehicle in getattr(matcher, "vehicles", []) or []:
            _add(vehicle.id, vehicle.name, "vehicle", union_references(vehicle.enrolled_photos))

    for record in by_id.values():
        photo: str | None = None
        for reference in record["photos"]:
            candidate = reference_media_url(media_root, record["id"], reference)
            if candidate:
                photo = candidate
                break
        record["photo"] = photo

    return {"by_id": by_id, "by_name": by_name}


def references_for_event(
    event: CameraEvent,
    index: dict[str, Any],
    *,
    photo_hints: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return one matched-reference entry per matched entity name.

    ``photo_hints`` maps an entity id to the verified reference the matcher
    actually scored, so the 64px thumbnail is that exact file instead of the
    catalog index's first photo.
    """
    by_id: dict[str, dict[str, Any]] = index.get("by_id") or {}
    by_name: dict[str, str] = index.get("by_name") or {}
    hints = photo_hints or {}
    annotated: dict[str, str] = {}
    for box in event.metrics.bounding_boxes:
        if box.entity_name and box.entity_id:
            annotated.setdefault(box.entity_name, box.entity_id)

    references: list[dict[str, Any]] = []
    for matched_name in event.matched_entities:
        entity_id = annotated.get(matched_name)
        if entity_id is None and len(event.matched_entities) == 1:
            for candidate in (event.resident_id, event.pet_id, event.vehicle_id):
                if candidate:
                    entity_id = candidate
                    break
        if entity_id is None:
            entity_id = by_name.get(matched_name)
        record = by_id.get(entity_id) if entity_id else None
        photo = hints.get(entity_id) if entity_id else None
        if photo is None and record:
            photo = record.get("photo")
        references.append(
            {
                "name": matched_name,
                "entity_type": record.get("entity_type") if record else None,
                "entity_id": entity_id,
                "photo": photo,
            }
        )
    return references


def _scan_gallery(config: Any, media_root: Path) -> dict[str, list[str]]:
    """Map every on-disk face-gallery file to a servable catalog reference."""
    gallery = gallery_dir(config)
    discovered: dict[str, list[str]] = {}
    try:
        root = media_root.resolve()
    except (OSError, RuntimeError, ValueError):
        root = media_root

    for path in sorted(gallery.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in ENTITY_PHOTO_EXTENSIONS:
            continue
        resident_id = "unassigned" if path.parent == gallery else path.parent.name
        try:
            sanitize_entity_id(resident_id)
            filename = photo_filename(path.name)
        except ValueError:
            continue

        if resident_id == "unassigned":
            target = gallery / "unassigned" / filename
            if path.resolve() != target.resolve():
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.move(str(path), str(target))
            reference = canonical_face_ref("unassigned", filename)
        else:
            try:
                relative = path.resolve().relative_to(root)
                reference = f"/media/{relative.as_posix()}"
            except ValueError:
                target = media_root / "faces" / resident_id / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.copy2(path, target)
                reference = canonical_face_ref(resident_id, filename)
        discovered.setdefault(resident_id, []).append(reference)
    return discovered


async def hydrate_catalog_references(app: Any) -> int:
    """Reconcile config, members, matcher, face gallery, and migration files."""
    repo: HouseholdMembersRepository | None = getattr(app.state, "members_repo", None)
    if repo is None:
        return 0
    config = _config(app)
    media_root = _media_root(app)
    touched = 0

    try:
        members = {member.id: member for member in await repo.list_members()}
    except Exception as exc:  # noqa: BLE001 - startup hydration is best effort
        logger.warning("Could not read members for catalog hydration: %s", exc)
        return 0

    if config is not None:
        for entity_type, entries in (
            ("resident", getattr(config, "residents", []) or []),
            ("pet", getattr(config, "pets", []) or []),
            ("vehicle", getattr(config, "vehicles", []) or []),
        ):
            for entry in entries:
                references = _entry_refs(entity_type, entry)
                member = members.get(entry.id)
                if member is None:
                    await replace_references(
                        app,
                        entry.id,
                        references,
                        name=entry.name,
                        entity_type=entity_type,
                        species=getattr(entry, "species", None),
                        attributes={},
                        persist_config=False,
                    )
                    touched += 1
                elif not member.attributes.get("catalog_migrated"):
                    await replace_references(
                        app,
                        entry.id,
                        union_references(member.enrolled_photos, references),
                        name=member.name or entry.name,
                        entity_type=entity_type,
                        species=member.species or getattr(entry, "species", None),
                        attributes=_public_attributes(member.attributes),
                        persist_config=False,
                    )
                    touched += 1

    try:
        refreshed = await repo.list_members()
    except Exception as exc:  # noqa: BLE001 - startup hydration is best effort
        logger.warning("Could not re-read members for catalog hydration: %s", exc)
        return touched

    for member in refreshed:
        if member.member_type not in MATCHABLE_ENTITY_TYPES:
            continue
        await replace_references(
            app,
            member.id,
            list(member.enrolled_photos),
            name=member.name,
            entity_type=member.member_type,
            species=member.species,
            attributes=_public_attributes(member.attributes),
            persist_config=False,
        )
        touched += 1

    for resident_id, references in _scan_gallery(config, media_root).items():
        record = await catalog_record(app, resident_id)
        current = list(record.get("enrolled_photos") or []) if record is not None else []
        merged = union_references(current, references)
        if record is None or merged != current:
            await replace_references(
                app,
                resident_id,
                merged,
                name=(str(record.get("name")) if record is not None else None)
                or _display_name(resident_id),
                entity_type="resident",
                species=record.get("species") if record is not None else None,
                attributes=dict(record.get("attributes") or {}) if record is not None else {},
                persist_config=False,
            )
            touched += 1

    return touched
