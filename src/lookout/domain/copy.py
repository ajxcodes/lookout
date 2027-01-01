"""Neutral, household-agnostic copy shared by every event presentation surface.

This module is the single source of truth for pet-elimination wording. It lives
in the domain layer and imports only :mod:`lookout.domain.models`, so adapters
(ntfy, Home Assistant, the web serializer, the timeline) can reuse it without
creating a domain-to-adapter or domain-to-config cycle.
"""

from __future__ import annotations

from typing import Any

from lookout.domain.models import EventCategory
from lookout.domain.object_labels import (
    ANIMAL_LABELS,
    PACKAGE_LABELS,
    PERSON_LABELS,
    PET_LABELS,
    VEHICLE_LABELS,
    specific_sublabel,
)

PET_ELIMINATION_TEXT = "Pet elimination detected"
UNVERIFIED_MOTION_SUMMARY_PREFIX = "Unverified motion"


def unverified_motion_summary(camera_id: str) -> str:
    """Return a non-person-asserting summary for an unverified motion fallback.

    The summary must not assert a detected or identified person; it marks the
    event as provider-reported motion that lacked person evidence.
    """
    return (
        f"{UNVERIFIED_MOTION_SUMMARY_PREFIX} on camera {camera_id} "
        "(provider alert, no person detected)"
    )


# Detection labels classify catalog evidence without consulting entity names.
_LEGACY_LABEL_TYPES: dict[str, str] = {
    "animal": "pet",
    "human": "resident",
    "resident": "resident",
    "face": "resident",
    "delivery": "courier",
    "courier": "courier",
}


def entity_type_for_label(label: str | None) -> str | None:
    """Map a detection label to its catalog entity type, or ``None``."""
    if not isinstance(label, str):
        return None
    lowered = label.strip().lower()
    if not lowered:
        return None
    if lowered in VEHICLE_LABELS:
        return "vehicle"
    if lowered in PET_LABELS or lowered in ANIMAL_LABELS:
        return "pet"
    if lowered in PACKAGE_LABELS:
        return "courier"
    if lowered in PERSON_LABELS:
        return "resident"
    return _LEGACY_LABEL_TYPES.get(lowered)


_CATEGORY_SUBJECT_TYPES: dict[str, str] = {
    EventCategory.VERIFIED_RESIDENT.value: "resident",
    EventCategory.UNKNOWN_VISITOR.value: "resident",
    EventCategory.KNOWN_PET.value: "pet",
    EventCategory.PET_ELIMINATION.value: "pet",
    EventCategory.VEHICLE.value: "vehicle",
}

_UNKNOWN_SUBJECT_PHRASES: dict[str, str] = {
    "resident": "unknown person",
    "pet": "unknown pet",
    "vehicle": "unknown vehicle",
}


def _subject_type_for_category(category: Any) -> str | None:
    value = getattr(category, "value", category)
    if not isinstance(value, str):
        return None
    return _CATEGORY_SUBJECT_TYPES.get(value.lower())


def _subject_type_for_boxes(boxes: list[Any]) -> str | None:
    for candidate in ("resident", "pet", "vehicle"):
        if any(entity_type_for_label(getattr(box, "label", None)) == candidate for box in boxes):
            return candidate
    return None


def event_subject_names(boxes: list[Any], category: Any) -> list[str]:
    """Return catalog-typed names for the event's subject class, deduped in order.

    A named box of another class (for example a person in a vehicle event) is
    never selected: the subject class comes from the category.
    """
    subject_type = _subject_type_for_category(category)
    if subject_type is None:
        return []
    names: list[str] = []
    for box in boxes:
        if entity_type_for_label(getattr(box, "label", None)) != subject_type:
            continue
        name = getattr(box, "entity_name", None)
        if isinstance(name, str) and name.strip() and name not in names:
            names.append(name)
    return names


def unknown_subject_phrase(boxes: list[Any], category: Any) -> str | None:
    """Return the neutral phrase for unnamed subject-class detections.

    ``None`` means the event has no detection box of its subject class (for
    example a face-only event), so the caller may keep its existing copy.
    """
    value = getattr(category, "value", category)
    if isinstance(value, str) and value.lower() in ("animal_wildlife", "package_event"):
        return None
    subject_type = _subject_type_for_category(category)
    if subject_type is None:
        subject_type = _subject_type_for_boxes(boxes)
    if subject_type is None:
        return None
    if not any(entity_type_for_label(getattr(box, "label", None)) == subject_type for box in boxes):
        return None
    return _UNKNOWN_SUBJECT_PHRASES[subject_type]


def subject_sublabel(boxes: list[Any], category: Any) -> str | None:
    """Return the first specific sub-label matching the event's subject type.

    Generic canonical labels (``vehicle``, ``pet``, ``package``, ``object``) are
    ignored so callers only append real COCO detail such as ``car`` or ``dog``.
    """
    value = getattr(category, "value", category)
    if not isinstance(value, str):
        return None
    subject_type = {
        "vehicle": "vehicle",
        "known_pet": "pet",
        "pet_elimination": "pet",
        "animal_wildlife": "pet",
        "package_event": "courier",
        "unknown_visitor": "resident",
        "verified_resident": "resident",
    }.get(value.lower())
    if subject_type is None:
        return None
    for box in boxes:
        label = getattr(box, "label", None)
        if entity_type_for_label(label) != subject_type:
            continue
        if not isinstance(label, str):
            continue
        sublabel = specific_sublabel(label)
        if sublabel is not None:
            return sublabel
    return None


def neutral_subject_phrase_for_category(category: Any) -> str | None:
    """Return the neutral subject phrase implied by a category alone.

    Unlike :func:`unknown_subject_phrase`, this does not require a detection box
    of the subject class. It neutralises a re-classification that has no boxes to
    type, so an unnamed pet is never described as "known".
    """
    subject_type = _subject_type_for_category(category)
    if subject_type is None:
        return None
    return _UNKNOWN_SUBJECT_PHRASES[subject_type]


def _event_boxes(event: Any) -> list[Any]:
    metrics = getattr(event, "metrics", None)
    boxes = getattr(metrics, "bounding_boxes", None) if metrics is not None else None
    return list(boxes) if isinstance(boxes, list) else []


def _event_entities(event: Any) -> list[str]:
    entities = getattr(event, "matched_entities", None)
    if not isinstance(entities, list):
        return []
    return [entity for entity in entities if isinstance(entity, str) and entity.strip()]


def _event_metadata(event: Any) -> dict[str, Any]:
    metadata = getattr(event, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def matched_entity_types(event: Any) -> dict[str, str]:
    """Return display name -> catalog type for the event's matched evidence.

    Types are derived from annotated boxes (label and catalog id), then from the
    event-level ids. A name with no typed evidence is omitted: a missing key
    means "unknown" and the UI renders a neutral badge instead of guessing.
    """
    types: dict[str, str] = {}
    pet_id = getattr(event, "pet_id", None)
    vehicle_id = getattr(event, "vehicle_id", None)
    resident_id = getattr(event, "resident_id", None)

    for box in _event_boxes(event):
        name = getattr(box, "entity_name", None)
        if not isinstance(name, str) or not name.strip():
            continue
        entity_type = entity_type_for_label(getattr(box, "label", None))
        box_id = getattr(box, "entity_id", None)
        if entity_type is None and box_id:
            if pet_id is not None and box_id == pet_id:
                entity_type = "pet"
            elif vehicle_id is not None and box_id == vehicle_id:
                entity_type = "vehicle"
            elif resident_id is not None and box_id == resident_id:
                entity_type = "resident"
        if entity_type is not None:
            types.setdefault(name, entity_type)

    entities = _event_entities(event)
    if len(entities) == 1:
        sole = entities[0]
        if sole not in types:
            if pet_id:
                types[sole] = "pet"
            elif vehicle_id:
                types[sole] = "vehicle"
            elif resident_id:
                types[sole] = "resident"

    return types


def pet_name_from_evidence(event: Any) -> str | None:
    """Return the first catalog-typed pet name, or ``None``.

    Only a box typed as a pet (or carrying the event's ``pet_id``) supplies a
    name; a vehicle or resident listed first is never selected.
    """
    pet_id = getattr(event, "pet_id", None)
    for box in _event_boxes(event):
        name = getattr(box, "entity_name", None)
        if not isinstance(name, str) or not name.strip():
            continue
        if entity_type_for_label(getattr(box, "label", None)) == "pet":
            return name
        box_id = getattr(box, "entity_id", None)
        if pet_id is not None and box_id == pet_id:
            return name
    return None


def pet_name_for_event(event: Any) -> str | None:
    """Return the pet display name implied by typed evidence, never by brand.

    Precedence: a pet-typed box, then stored ``metadata["pet_name"]`` unless the
    typed evidence classifies that name as a non-pet, then a sole legacy matched
    entity with no type evidence at all (the pre-existing single-entity contract).
    """
    evidence = pet_name_from_evidence(event)
    if evidence is not None:
        return evidence

    types = matched_entity_types(event)
    metadata_name = _event_metadata(event).get("pet_name")
    if (
        isinstance(metadata_name, str)
        and metadata_name.strip()
        and types.get(metadata_name) in (None, "pet")
    ):
        return metadata_name

    entities = _event_entities(event)
    if len(entities) == 1:
        sole = entities[0]
        if types.get(sole) == "pet":
            return sole
        if sole not in types:
            return sole
    return None


def describe_pet_elimination(pet_name: str | None = None, zone_name: str | None = None) -> str:
    """Build neutral pet-elimination copy from an optional pet and zone name."""
    pet = (pet_name or "").strip()
    zone = (zone_name or "").strip()
    if pet and zone:
        return f"{PET_ELIMINATION_TEXT} — {pet} in {zone}"
    if pet:
        return f"{PET_ELIMINATION_TEXT} — {pet}"
    if zone:
        return f"{PET_ELIMINATION_TEXT} — zone {zone}"
    return PET_ELIMINATION_TEXT


def resolve_zone_name(config: Any, zone_id: str | None) -> str | None:
    """Return the configured display name for ``zone_id``, or ``None``.

    Names are only ever read from configuration; a missing zone is never
    synthesized from the raw id.
    """
    if config is None or not zone_id:
        return None
    for zone in getattr(config, "zones", None) or []:
        if getattr(zone, "id", None) == zone_id:
            name = getattr(zone, "name", None)
            if isinstance(name, str) and name.strip():
                return name
            return None
    return None


def describe_event(event: Any, zone_name: str | None = None) -> str:
    """Return the display summary for an event, normalizing pet elimination copy.

    Pet-elimination events always render the neutral copy, even when the stored
    summary predates this module. Every other category is returned unchanged.
    """
    category = getattr(event, "category", None)
    category_value = getattr(category, "value", category)
    if category != EventCategory.PET_ELIMINATION and category_value != "pet_elimination":
        return str(getattr(event, "summary", "") or "")

    metadata = _event_metadata(event)
    pet_name = pet_name_for_event(event)

    resolved_zone = zone_name
    if not isinstance(resolved_zone, str) or not resolved_zone.strip():
        metadata_zone = metadata.get("zone_name")
        resolved_zone = metadata_zone if isinstance(metadata_zone, str) else None

    return describe_pet_elimination(
        pet_name if isinstance(pet_name, str) else None,
        resolved_zone if isinstance(resolved_zone, str) else None,
    )
