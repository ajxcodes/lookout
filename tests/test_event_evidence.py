"""Typed no-evidence decisions: ingestion gate, candidate matrix, ignored predicate."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from lookout.domain.event_filters import FILTERS_BY_KEY, is_ignored_event
from lookout.domain.evidence import (
    AI_DISABLED_ABSTAIN_REASON,
    NO_EVIDENCE_ABSTAIN_REASONS,
    is_no_evidence_classification,
    is_unverified_person_fallback,
    should_persist_local_candidate,
)
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)


def _event(
    category: EventCategory,
    *,
    abstain_reason: str | None = None,
    boxes: list[BoundingBox] | None = None,
    metadata: Any = None,
) -> CameraEvent:
    payload: dict[str, Any] = {}
    if abstain_reason is not None:
        payload["abstain_reason"] = abstain_reason
    return CameraEvent(
        id=f"e-{category.value}-{abstain_reason or 'none'}",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=ThreatLevel.INFO,
        summary="test",
        metrics=DetectionMetrics(confidence=0.5, bounding_boxes=list(boxes or [])),
        metadata=payload if metadata is None else metadata,
    )


def _box() -> BoundingBox:
    return BoundingBox(label="person", confidence=0.9, x_min=0.1, y_min=0.1, x_max=0.5, y_max=0.9)


def test_no_evidence_classification_requires_the_local_edge_reasons() -> None:
    """TR-5: only the two local-edge abstain reasons mean no object evidence."""
    for reason in sorted(NO_EVIDENCE_ABSTAIN_REASONS):
        assert is_no_evidence_classification(
            _event(EventCategory.ABSTAINED, abstain_reason=reason)
        ), reason

    assert not is_no_evidence_classification(
        _event(EventCategory.ABSTAINED, abstain_reason="no_classification_signal")
    )
    assert not is_no_evidence_classification(
        _event(EventCategory.ABSTAINED, abstain_reason=AI_DISABLED_ABSTAIN_REASON)
    )
    assert not is_no_evidence_classification(
        _event(EventCategory.ABSTAINED, abstain_reason="no_detections", boxes=[_box()])
    )
    assert not is_no_evidence_classification(
        _event(EventCategory.UNKNOWN_VISITOR, abstain_reason="no_detections")
    )


def test_should_persist_local_candidate_matrix() -> None:
    """TR-6: the candidate disposition matrix is explicit for every path."""
    no_detections = _event(EventCategory.ABSTAINED, abstain_reason="no_detections")
    assert should_persist_local_candidate(no_detections, ai_enabled=False) is True
    assert should_persist_local_candidate(no_detections, ai_enabled=True) is False

    ai_disabled = _event(EventCategory.ABSTAINED, abstain_reason=AI_DISABLED_ABSTAIN_REASON)
    assert should_persist_local_candidate(ai_disabled, ai_enabled=True) is True

    visitor = _event(EventCategory.UNKNOWN_VISITOR)
    assert should_persist_local_candidate(visitor, ai_enabled=True) is True


def test_is_ignored_event_matches_the_ignored_chip() -> None:
    """TR-7: the ignored predicate is the chip predicate, and tolerates metadata=None."""
    events = [
        _event(EventCategory.FALSE_POSITIVE),
        _event(EventCategory.ABSTAINED),
        _event(EventCategory.KNOWN_PET),
        _event(EventCategory.UNKNOWN_VISITOR),
    ]
    for event in events:
        event.metadata = None  # type: ignore[assignment]
        assert is_ignored_event(event) is FILTERS_BY_KEY["ignored"].matches_event(event)

    assert is_ignored_event(events[0]) is True
    for event in events[1:]:
        assert is_ignored_event(event) is False


def test_is_unverified_person_fallback_requires_no_person_signal() -> None:
    """TR-1: only no-evidence unknown-visitor fallbacks with no person signal qualify."""
    empty = DetectionMetrics(confidence=0.5, bounding_boxes=[])
    assert is_unverified_person_fallback(
        EventCategory.UNKNOWN_VISITOR,
        abstain_reason="no_detections",
        metrics=empty,
        metadata={},
    )

    # Provider person tag is an explicit person signal.
    assert not is_unverified_person_fallback(
        EventCategory.UNKNOWN_VISITOR,
        abstain_reason="no_detections",
        metrics=empty,
        metadata={"ai_tags": ["person"]},
    )
    # Local person/object box is evidence.
    assert not is_unverified_person_fallback(
        EventCategory.UNKNOWN_VISITOR,
        abstain_reason="no_detections",
        metrics=DetectionMetrics(confidence=0.9, bounding_boxes=[_box()]),
        metadata={},
    )
    # Non no-evidence reason does not qualify.
    assert not is_unverified_person_fallback(
        EventCategory.UNKNOWN_VISITOR,
        abstain_reason="no_classification_signal",
        metrics=empty,
        metadata={},
    )
    # ABSTAINED is the default no-detection path, not an unverified person fallback.
    assert not is_unverified_person_fallback(
        EventCategory.ABSTAINED,
        abstain_reason="no_detections",
        metrics=empty,
        metadata={},
    )
