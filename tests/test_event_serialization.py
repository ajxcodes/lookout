"""TR-5/TR-6: typed catalog evidence drives serialized event presentation."""

from __future__ import annotations

from datetime import UTC, datetime

from lookout.adapters.web.serialization import serialize_event
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)


def _event(**kwargs: object) -> CameraEvent:
    return CameraEvent(
        id="evt-202",
        camera_id="side-yard",
        timestamp=datetime.now(UTC),
        category=EventCategory.PET_ELIMINATION,
        threat_level=ThreatLevel.INFO,
        summary="legacy copy",
        **kwargs,
    )


def test_serialize_event_exposes_typed_matched_entities() -> None:
    """TR-5: a vehicle listed first is never summarized as the elimination pet."""
    event = _event(
        matched_entities=["Blue Car", "Biscuit"],
        metadata={"zone_name": "Side Yard", "pet_name": "Blue Car"},
        metrics=DetectionMetrics(
            confidence=0.9,
            bounding_boxes=[
                BoundingBox(
                    label="vehicle",
                    confidence=0.9,
                    x_min=0.1,
                    y_min=0.1,
                    x_max=0.4,
                    y_max=0.4,
                    entity_name="Blue Car",
                ),
                BoundingBox(
                    label="dog",
                    confidence=0.9,
                    x_min=0.5,
                    y_min=0.1,
                    x_max=0.8,
                    y_max=0.4,
                    entity_name="Biscuit",
                ),
            ],
        ),
    )

    payload = serialize_event(event)

    assert payload["matched_entity_types"] == {"Blue Car": "vehicle", "Biscuit": "pet"}
    assert payload["summary"] == "Pet elimination detected — Biscuit in Side Yard"
    # Stale household metadata is overridden by the typed evidence.
    assert "Blue Car" not in payload["summary"]


def test_pet_elimination_summary_keeps_legacy_single_entity_name() -> None:
    """TR-6: the pre-catalog single-entity contract from #193 is preserved."""
    event = _event(matched_entities=["Mochi"])

    payload = serialize_event(event)

    assert payload["summary"] == "Pet elimination detected — Mochi"
