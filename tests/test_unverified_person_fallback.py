"""Unverified person-fallback semantics (issue #319)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from lookout.adapters.memory import InMemoryEventRepository
from lookout.domain.evidence import is_no_evidence_classification, should_persist_local_candidate
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService


class _StubVision:
    def __init__(
        self,
        category: EventCategory,
        *,
        abstain_reason: str | None = None,
        boxes: list[BoundingBox] | None = None,
        confidence: float = 0.5,
    ) -> None:
        self._category = category
        self._abstain_reason = abstain_reason
        self._boxes = list(boxes or [])
        self._confidence = confidence

    async def analyze_scene(self, _image: bytes):  # type: ignore[no-untyped-def]
        metrics = DetectionMetrics(confidence=self._confidence, bounding_boxes=list(self._boxes))
        prov = InferenceProvenance(
            provider="local_edge",
            model_name="stub",
            latency_ms=1.0,
            confidence=self._confidence,
            abstain_reason=self._abstain_reason,
        )
        return self._category, metrics, prov


class _StubRepo:
    async def save(self, event):  # type: ignore[no-untyped-def]
        return event

    async def get_by_id(self, _event_id):  # type: ignore[no-untyped-def]
        return None


def _person_box() -> BoundingBox:
    return BoundingBox(label="person", confidence=0.91, x_min=0.1, y_min=0.1, x_max=0.4, y_max=0.8)


@pytest.mark.asyncio
async def test_default_no_detection_motion_stays_abstained_and_unverified() -> None:
    """TR-2: default fallback keeps no-detection motion as abstained, not unknown visitor."""
    service = EventProcessingService(
        repository=_StubRepo(),
        vision_inference=_StubVision(EventCategory.ABSTAINED, abstain_reason="no_detections"),
    )

    event = await service.classify_raw_event(
        "cam1",
        {"image": b"frame", "metadata": {"kind": "motion", "detection_type": "motion"}},
    )

    assert event.category == EventCategory.ABSTAINED
    assert event.category is not EventCategory.UNKNOWN_VISITOR
    assert "unknown person" not in (event.summary or "").lower()
    assert event.metadata.get("abstain_reason") == "no_detections"
    # No-detection abstentions are not notification-eligible and are dropped by the local gate.
    assert service.should_notify(event, pass_num=1) is False
    assert is_no_evidence_classification(event) is True
    assert should_persist_local_candidate(event, ai_enabled=True) is False


@pytest.mark.asyncio
async def test_provider_person_alert_with_local_person_box_notifies_as_unknown_visitor() -> None:
    """TR-3: a real local person box remains a notifiable unknown visitor."""
    service = EventProcessingService(
        repository=_StubRepo(),
        vision_inference=_StubVision(
            EventCategory.UNKNOWN_VISITOR,
            abstain_reason=None,
            boxes=[_person_box()],
            confidence=0.91,
        ),
    )

    event = await service.classify_raw_event(
        "cam1",
        {"image": b"frame", "metadata": {"kind": "motion", "detection_type": "person"}},
    )

    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.metadata.get("unverified") is not True
    assert "unverified" not in (event.summary or "").lower()
    assert "unknown person" in (event.summary or "").lower()
    assert service.should_notify(event, pass_num=1) is True


@pytest.mark.asyncio
async def test_aggressive_fallback_no_detection_is_marked_unverified_without_person_summary() -> (
    None
):
    """TR-4: aggressive fallback is surfaced as unverified motion, not a person detection."""
    service = EventProcessingService(
        repository=_StubRepo(),
        vision_inference=_StubVision(
            EventCategory.UNKNOWN_VISITOR,
            abstain_reason="no_detections",
            boxes=[],
            confidence=0.5,
        ),
    )

    event = await service.classify_raw_event(
        "cam1",
        {"image": b"frame", "metadata": {"kind": "motion", "detection_type": "motion"}},
    )

    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.metadata.get("unverified") is True
    assert event.metadata.get("unverified_reason") == "no_person_signal_no_detections"
    assert event.metadata.get("abstain_reason") == "no_detections"
    assert "unverified" in (event.summary or "").lower()
    assert "unknown person" not in (event.summary or "").lower()
    assert "detected unknown person" not in (event.summary or "").lower()
    # Safety option: operator opted into surfacing; it is not suppressed as ABSTAINED no-evidence.
    assert is_no_evidence_classification(event) is False
    assert service.should_notify(event, pass_num=1) is True


@pytest.mark.asyncio
async def test_provider_person_signal_without_local_box_not_marked_unverified() -> None:
    """AC4: provider person tag without local box is a person signal, not unverified fallback."""
    service = EventProcessingService(
        repository=_StubRepo(),
        vision_inference=_StubVision(
            EventCategory.UNKNOWN_VISITOR,
            abstain_reason="no_detections",
            boxes=[],
            confidence=0.5,
        ),
    )

    event = await service.classify_raw_event(
        "cam1",
        {
            "image": b"frame",
            "metadata": {"kind": "motion", "detection_type": "motion", "ai_tags": ["person"]},
        },
    )

    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.metadata.get("unverified") is not True
    assert "unverified" not in (event.summary or "").lower()
    assert "unknown person" in (event.summary or "").lower()
    assert service.should_notify(event, pass_num=1) is True


@pytest.mark.asyncio
async def test_pass2_person_evidence_clears_stale_unverified_fallback() -> None:
    """Regression: pass2 person evidence without category change clears stale unverified state."""
    repo = InMemoryEventRepository()
    event = CameraEvent(
        id="evt-319-pass2",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Unverified motion on camera cam1 (provider alert, no person detected)",
        metrics=DetectionMetrics(confidence=0.5, bounding_boxes=[]),
        provenance=[
            InferenceProvenance(
                provider="local_edge",
                model_name="yolov8n-onnx",
                latency_ms=1.0,
                confidence=0.5,
                abstain_reason="no_detections",
            )
        ],
        metadata={
            "abstain_reason": "no_detections",
            "unverified": True,
            "unverified_reason": "no_person_signal_no_detections",
        },
    )
    await repo.save(event)

    service = EventProcessingService(
        repository=repo,
        vision_inference=_StubVision(
            EventCategory.UNKNOWN_VISITOR,
            abstain_reason=None,
            boxes=[_person_box()],
            confidence=0.91,
        ),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.UNKNOWN_VISITOR
    assert enriched.metadata.get("unverified") is not True
    assert enriched.metadata.get("unverified_reason") != "no_person_signal_no_detections"
    assert "unverified" not in (enriched.summary or "").lower()
    assert "no person detected" not in (enriched.summary or "").lower()
    assert "unknown person" in (enriched.summary or "").lower()
    assert any((b.label or "").lower() == "person" for b in (enriched.metrics.bounding_boxes or []))
