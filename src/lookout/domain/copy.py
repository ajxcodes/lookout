"""Neutral, household-agnostic copy shared by every event presentation surface.

This module is the single source of truth for pet-elimination wording. It lives
in the domain layer and imports only :mod:`lookout.domain.models`, so adapters
(ntfy, Home Assistant, the web serializer, the timeline) can reuse it without
creating a domain-to-adapter or domain-to-config cycle.
"""

from __future__ import annotations

from typing import Any

from lookout.domain.models import EventCategory

PET_ELIMINATION_TEXT = "Pet elimination detected"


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

    metadata = getattr(event, "metadata", None)
    if not isinstance(metadata, dict):
        metadata = {}

    pet_name = metadata.get("pet_name")
    if not isinstance(pet_name, str) or not pet_name.strip():
        pet_name = None
        for entity in getattr(event, "matched_entities", None) or []:
            if isinstance(entity, str) and entity.strip():
                pet_name = entity
                break

    resolved_zone = zone_name
    if not isinstance(resolved_zone, str) or not resolved_zone.strip():
        metadata_zone = metadata.get("zone_name")
        resolved_zone = metadata_zone if isinstance(metadata_zone, str) else None

    return describe_pet_elimination(
        pet_name if isinstance(pet_name, str) else None,
        resolved_zone if isinstance(resolved_zone, str) else None,
    )
