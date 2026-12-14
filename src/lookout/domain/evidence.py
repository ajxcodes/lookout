"""Typed "insufficient evidence" decisions for ingestion (issue #194).

A no-detection result from the local edge detector is not a false positive:
it is an abstention. This module turns that distinction into small pure
predicates so the ingestion gate, the local-candidate pre-filter and their
tests share one definition instead of an inline condition.

The module imports only :mod:`lookout.domain.models` and the standard library,
so the architecture guards keep the domain free of adapter and config imports.
"""

from __future__ import annotations

from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
)

#: Abstain marker used when a camera's AI classification is explicitly disabled.
AI_DISABLED_ABSTAIN_REASON = "ai_disabled_for_camera"

#: Local-edge abstain reasons that mean "motion, but no object evidence".
NO_EVIDENCE_ABSTAIN_REASONS = frozenset({"no_detections", "unmapped_detections"})

#: Canonical subject labels used by Pass 2 precedence (person > pet > vehicle).
PERSON_LABELS = frozenset({"person"})
PET_LABELS = frozenset({"pet", "dog", "cat"})
VEHICLE_LABELS = frozenset({"vehicle", "car", "truck", "bus", "motorcycle"})


def has_object_evidence(metrics: DetectionMetrics | None) -> bool:
    """Return True only when the metrics carry at least one bounding box."""
    if metrics is None:
        return False
    return bool(metrics.bounding_boxes)


def _abstain_reason_for(metadata: object) -> str | None:
    if not isinstance(metadata, dict):
        return None
    reason = metadata.get("abstain_reason")
    return reason if isinstance(reason, str) else None


def has_provider_person_signal(metadata: object) -> bool:
    """Return True when provider metadata carries an explicit person signal.

    Only explicit person evidence counts: a ``person`` tag in ``ai_tags`` or a
    ``detection_type`` of ``person``. Generic motion/sound metadata is not a
    person signal.
    """
    if not isinstance(metadata, dict):
        return False
    detection_type = metadata.get("detection_type")
    if isinstance(detection_type, str) and detection_type.strip().lower() == "person":
        return True
    ai_tags = metadata.get("ai_tags")
    if isinstance(ai_tags, list):
        for tag in ai_tags:
            if isinstance(tag, str) and tag.strip().lower() == "person":
                return True
    return False


def is_unverified_person_fallback(
    category: EventCategory,
    *,
    abstain_reason: str | None,
    metrics: DetectionMetrics | None,
    metadata: object = None,
) -> bool:
    """Return True for a fallback-promoted unknown visitor with no person evidence.

    This captures the no-detection/unmapped local-edge fallback that was promoted
    to ``UNKNOWN_VISITOR`` by operator config but carries no object evidence and no
    provider person signal. Real person detections are excluded because they have
    a person box or an explicit provider person signal.
    """
    if category is not EventCategory.UNKNOWN_VISITOR:
        return False
    if abstain_reason not in NO_EVIDENCE_ABSTAIN_REASONS:
        return False
    if has_object_evidence(metrics):
        return False
    return not has_provider_person_signal(metadata)


def is_no_evidence_vision_result(
    category: EventCategory,
    metrics: DetectionMetrics | None,
    provenance: InferenceProvenance | None,
    confidence_threshold: float,
) -> bool:
    """Return True for a vision result that reported ``false_positive`` with no evidence.

    The gate fires only when the tier named ``false_positive``, returned no
    object boxes, and either flagged an abstain reason or stayed at or below
    the configured confidence threshold. A confident, box-bearing false
    positive is real evidence and must be preserved.
    """
    if category is not EventCategory.FALSE_POSITIVE:
        return False
    if has_object_evidence(metrics):
        return False
    if provenance is None:
        return False
    if getattr(provenance, "abstain_reason", None):
        return True
    return float(getattr(provenance, "confidence", 0.0)) <= float(confidence_threshold)


def is_no_evidence_classification(event: CameraEvent) -> bool:
    """Return True for an abstained event whose local-edge reason means no detections."""
    if event.category is not EventCategory.ABSTAINED:
        return False
    if has_object_evidence(event.metrics):
        return False
    return _abstain_reason_for(event.metadata) in NO_EVIDENCE_ABSTAIN_REASONS


def should_persist_local_candidate(event: CameraEvent, *, ai_enabled: bool) -> bool:
    """Return True when a classified local candidate deserves a row and media.

    AI-disabled cameras keep their unclassified motion event (the documented
    ``detection_ai_enabled: false`` path). An AI-enabled candidate is dropped
    only when classification abstained for a no-detection reason.
    """
    if not ai_enabled:
        return True
    if _abstain_reason_for(event.metadata) == AI_DISABLED_ABSTAIN_REASON:
        return True
    return not is_no_evidence_classification(event)


def qualifying_label_boxes(
    boxes: list[BoundingBox] | None,
    labels: frozenset[str],
    *,
    threshold: float,
) -> list[BoundingBox]:
    """Return boxes whose lowercased label is in ``labels`` at or above ``threshold``."""
    if not boxes:
        return []
    floor = float(threshold)
    return [
        box
        for box in boxes
        if str(getattr(box, "label", "")).lower() in labels
        and float(getattr(box, "confidence", 0.0)) >= floor
    ]


def has_qualifying_person(boxes: list[BoundingBox] | None, *, threshold: float) -> bool:
    """Return True when any person box meets the class confidence threshold."""
    return bool(qualifying_label_boxes(boxes, PERSON_LABELS, threshold=threshold))
