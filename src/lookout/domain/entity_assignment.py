"""Pure domain helpers for operator event-to-entity assignment and review.

An operator can turn a detection into a labelled reference example ("Teach from
Event") or mark an event as a false positive. This module owns the validation
and the in-memory event mutation only; persistence, cropping, catalog writes,
and audit logging stay in the web adapter. It depends solely on the standard
library and :mod:`lookout.domain.models` so the hexagonal boundary guards stay
green.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.story_corrections import (
    NOTE_MAX_LENGTH,
    REVIEWER_MAX_LENGTH,
    normalize_note,
    normalize_reviewer,
)

ASSIGNMENT_KINDS: tuple[str, ...] = ("day", "night", "ir")
FALSE_POSITIVE_REASON_MAX_LENGTH = 200
DEFAULT_FALSE_POSITIVE_REASON = "operator_marked_false_positive"
ASSIGNMENT_ENTITY_TYPES: tuple[str, ...] = ("resident", "pet", "vehicle")

AUDIT_ACTION_ASSIGN_ENTITY = "event_entity_assigned"
AUDIT_ACTION_FALSE_POSITIVE = "event_false_positive_marked"


class EntityAssignmentError(ValueError):
    """An assignment or false-positive request is invalid (mapped to HTTP 400)."""


class AssignmentEntityNotFound(EntityAssignmentError):
    """The target entity is not enrolled (mapped to HTTP 404)."""


def _utc_iso(value: datetime | str | None = None) -> str:
    """Return an aware UTC ISO timestamp for metadata and audit payloads."""
    if isinstance(value, str):
        return value
    moment = value or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def normalize_assignment_kind(value: Any) -> str | None:
    """Return a valid lighting kind, or ``None`` to infer it from the crop."""
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw or raw == "auto":
        return None
    if raw not in ASSIGNMENT_KINDS:
        allowed = ", ".join(ASSIGNMENT_KINDS)
        raise EntityAssignmentError(
            f"Unknown reference kind: {value!r}; expected one of auto, {allowed}"
        )
    return raw


def normalize_false_positive_reason(value: Any) -> str:
    """Return the trimmed false-positive reason, capped at 200 characters."""
    text = str(value or "").strip()[:FALSE_POSITIVE_REASON_MAX_LENGTH]
    return text or DEFAULT_FALSE_POSITIVE_REASON


def validate_bbox(bbox: Any) -> tuple[float, float, float, float]:
    """Return normalized ``(x_min, y_min, x_max, y_max)`` or raise.

    The box must be finite, normalized to ``0..1``, and have positive width and
    height (``0 <= x_min < x_max <= 1`` and the same for ``y``).
    """
    if isinstance(bbox, Mapping):
        raw = (
            bbox.get("x_min"),
            bbox.get("y_min"),
            bbox.get("x_max"),
            bbox.get("y_max"),
        )
    elif isinstance(bbox, BoundingBox):
        raw = (bbox.x_min, bbox.y_min, bbox.x_max, bbox.y_max)
    else:
        raw = (
            getattr(bbox, "x_min", None),
            getattr(bbox, "y_min", None),
            getattr(bbox, "x_max", None),
            getattr(bbox, "y_max", None),
        )
    try:
        values = cast(tuple[Any, Any, Any, Any], raw)
        x_min, y_min, x_max, y_max = (float(value) for value in values)
    except (TypeError, ValueError) as exc:
        raise EntityAssignmentError(
            "Bounding box coordinates must be finite numbers between 0 and 1"
        ) from exc
    if not all(math.isfinite(value) for value in (x_min, y_min, x_max, y_max)):
        raise EntityAssignmentError(
            "Bounding box coordinates must be finite numbers between 0 and 1"
        )
    if not (0.0 <= x_min < x_max <= 1.0 and 0.0 <= y_min < y_max <= 1.0):
        raise EntityAssignmentError(
            "Bounding box must satisfy 0 <= x_min < x_max <= 1 and 0 <= y_min < y_max <= 1"
        )
    return (x_min, y_min, x_max, y_max)


def bbox_payload(bbox: tuple[float, float, float, float]) -> dict[str, float]:
    """Return the JSON-safe mapping for one validated bounding box."""
    x_min, y_min, x_max, y_max = bbox
    return {"x_min": x_min, "y_min": y_min, "x_max": x_max, "y_max": y_max}


def summary_with_assigned_entity(summary: str | None, entity_name: str) -> str:
    """Return a summary naming the assigned entity exactly once."""
    name = str(entity_name or "").strip()
    current = str(summary or "").strip()
    if not name:
        return current
    if name in current:
        return current
    if not current:
        return f"Identified as {name}"
    return f"{current} — identified as {name}"


def _typed_id_field(entity_type: str) -> str | None:
    if entity_type == "resident":
        return "resident_id"
    if entity_type == "pet":
        return "pet_id"
    if entity_type == "vehicle":
        return "vehicle_id"
    return None


def apply_event_assignment(
    event: CameraEvent,
    *,
    entity_id: str,
    entity_name: str,
    entity_type: str,
    camera_id: str,
    kind: str,
    reference: dict[str, Any],
    box_index: int | None,
    bbox: tuple[float, float, float, float] | None,
    reviewer: str,
    note: str,
    assigned_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Mutate ``event`` with one operator assignment and return the metadata block."""
    if event.metadata is None or not isinstance(event.metadata, dict):
        event.metadata = {}
    if event.metrics is None:
        raise EntityAssignmentError("Event has no detection metrics to annotate")

    boxes = list(event.metrics.bounding_boxes or [])
    stale_name: str | None = None
    if box_index is not None and 0 <= box_index < len(boxes):
        selected = boxes[box_index]
        stale_name = selected.entity_name
        boxes[box_index] = BoundingBox(
            label=selected.label,
            confidence=selected.confidence,
            x_min=selected.x_min,
            y_min=selected.y_min,
            x_max=selected.x_max,
            y_max=selected.y_max,
            entity_id=entity_id,
            entity_name=entity_name,
        )
        event.metrics.bounding_boxes = boxes

    matched = list(event.matched_entities or [])
    if stale_name and stale_name != entity_name:
        still_used = any(box.entity_name == stale_name for box in boxes)
        if not still_used:
            matched = [name for name in matched if name != stale_name]
    if entity_name not in matched:
        matched.append(entity_name)
    event.matched_entities = matched
    event.metrics.tracked_entities = list(matched)

    id_field = _typed_id_field(entity_type)
    if id_field is not None:
        setattr(event, id_field, entity_id)

    event.summary = summary_with_assigned_entity(event.summary, entity_name)

    iso = _utc_iso(assigned_at)
    assignment = {
        "event_id": event.id,
        "entity_id": entity_id,
        "entity_name": entity_name,
        "entity_type": entity_type,
        "camera_id": camera_id,
        "kind": kind,
        "reference": reference,
        "bbox_index": box_index,
        "bbox": bbox_payload(bbox) if bbox is not None else None,
        "reviewer": reviewer,
        "note": note,
        "assigned_at": iso,
    }
    event.metadata["operator_assignment"] = assignment
    return assignment


def apply_false_positive_mark(
    event: CameraEvent,
    *,
    reason: str,
    reviewer: str,
    note: str,
    marked_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Mark ``event`` false positive and return the stored metadata block."""
    if event.metadata is None or not isinstance(event.metadata, dict):
        event.metadata = {}
    event.category = EventCategory.FALSE_POSITIVE
    event.threat_level = ThreatLevel.INFO
    iso = _utc_iso(marked_at)
    payload = {
        "reason": reason,
        "reviewer": reviewer,
        "note": note,
        "marked_at": iso,
    }
    event.metadata["false_positive"] = payload
    return payload


__all__ = [
    "ASSIGNMENT_ENTITY_TYPES",
    "ASSIGNMENT_KINDS",
    "AUDIT_ACTION_ASSIGN_ENTITY",
    "AUDIT_ACTION_FALSE_POSITIVE",
    "DEFAULT_FALSE_POSITIVE_REASON",
    "FALSE_POSITIVE_REASON_MAX_LENGTH",
    "NOTE_MAX_LENGTH",
    "REVIEWER_MAX_LENGTH",
    "AssignmentEntityNotFound",
    "EntityAssignmentError",
    "apply_event_assignment",
    "apply_false_positive_mark",
    "bbox_payload",
    "normalize_assignment_kind",
    "normalize_false_positive_reason",
    "normalize_note",
    "normalize_reviewer",
    "summary_with_assigned_entity",
    "validate_bbox",
]
