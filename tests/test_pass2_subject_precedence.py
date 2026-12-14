"""Pass 2 subject-precedence: person > pet > vehicle (issue #316)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from lookout.adapters.memory import InMemoryEventRepository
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
    """VLM stub that proposes a fixed category for any frame."""

    def __init__(self, category: EventCategory, confidence: float = 0.9) -> None:
        self.category = category
        self.confidence = confidence

    async def analyze_scene(
        self, _image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        return (
            self.category,
            DetectionMetrics(confidence=self.confidence),
            InferenceProvenance(
                provider="stub",
                model_name="stub-vlm",
                latency_ms=1.0,
                confidence=self.confidence,
            ),
        )


def _event(
    *,
    category: EventCategory = EventCategory.UNKNOWN_VISITOR,
    summary: str = "Detected unknown person on camera cam1",
    boxes: list[BoundingBox] | None = None,
    resident_id: str | None = None,
    matched_entities: list[str] | None = None,
    threat_level: ThreatLevel = ThreatLevel.MEDIUM,
) -> CameraEvent:
    return CameraEvent(
        id="evt-316",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=threat_level,
        summary=summary,
        metrics=DetectionMetrics(bounding_boxes=list(boxes or [])),
        matched_entities=list(matched_entities or []),
        resident_id=resident_id,
    )


@pytest.mark.asyncio
async def test_person_box_blocks_vlm_vehicle_demotion() -> None:
    """TR-2: qualifying person + vehicle boxes; VLM vehicle proposal is blocked."""
    repository = InMemoryEventRepository()
    event = _event(
        boxes=[
            BoundingBox("person", 0.80, 0.1, 0.1, 0.3, 0.8),
            BoundingBox("car", 0.75, 0.5, 0.2, 0.9, 0.7),
        ]
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.UNKNOWN_VISITOR
    assert "unknown person" in enriched.summary.lower()
    assert "unknown vehicle" not in enriched.summary.lower()
    conflicts = (enriched.metadata or {}).get("pass2_conflicts") or []
    assert conflicts[0]["reason"] == "person_subject_precedence"
    assert conflicts[0]["source"] == "vision_cascade"
    assert conflicts[0]["proposed_category"] == "vehicle"


@pytest.mark.asyncio
async def test_person_and_vehicle_boxes_backyard_fixture_keeps_person() -> None:
    """TR-3 / AC2: 20:06-class backyard case stays person, not unknown vehicle."""
    repository = InMemoryEventRepository()
    event = _event(
        category=EventCategory.UNKNOWN_VISITOR,
        summary="Detected unknown person on camera cam1",
        boxes=[
            BoundingBox("person", 0.766, 0.1, 0.1, 0.3, 0.8),
            BoundingBox("vehicle", 0.654, 0.5, 0.2, 0.9, 0.7),
        ],
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.UNKNOWN_VISITOR
    assert "unknown person" in enriched.summary.lower()
    assert "unknown vehicle" not in enriched.summary.lower()
    # No vehicle demotion: category unchanged and conflict recorded.
    assert enriched.category != EventCategory.VEHICLE
    pass2 = (enriched.metadata or {}).get("pass2") or {}
    conflicts = (enriched.metadata or {}).get("pass2_conflicts") or []
    assert conflicts  # conflict recorded
    assert pass2.get("conflicts") == conflicts
    assert "category" not in (pass2.get("changes") or [])


@pytest.mark.asyncio
async def test_vehicle_only_clip_still_classifies_as_vehicle() -> None:
    """TR-4 / AC3: vehicle-only clip classifies as vehicle."""
    repository = InMemoryEventRepository()
    event = _event(
        category=EventCategory.UNKNOWN_VISITOR,
        summary="Detected activity on camera cam1",
        boxes=[BoundingBox("car", 0.88, 0.2, 0.2, 0.8, 0.8)],
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.VEHICLE
    assert "unknown vehicle" in enriched.summary.lower()
    conflicts = (enriched.metadata or {}).get("pass2_conflicts") or []
    assert not any(c.get("reason") == "person_subject_precedence" for c in conflicts)


@pytest.mark.asyncio
async def test_person_only_clip_stays_person() -> None:
    """TR-5 / AC3: person-only UNKNOWN_VISITOR stays; VERIFIED_RESIDENT not demoted."""
    # unknown_visitor + person-only box + VLM proposes vehicle -> stays unknown_visitor
    repository = InMemoryEventRepository()
    event = _event(
        category=EventCategory.UNKNOWN_VISITOR,
        summary="Detected unknown person on camera cam1",
        boxes=[BoundingBox("person", 0.91, 0.1, 0.1, 0.4, 0.9)],
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.UNKNOWN_VISITOR

    # verified_resident with resident_id is not demoted and resident_id preserved
    repo2 = InMemoryEventRepository()
    resident_event = _event(
        category=EventCategory.VERIFIED_RESIDENT,
        summary="Detected Resident on camera cam1",
        boxes=[BoundingBox("person", 0.95, 0.1, 0.1, 0.4, 0.9)],
        resident_id="resident-1",
        matched_entities=["Resident"],
        threat_level=ThreatLevel.INFO,
    )
    await repo2.save(resident_event)
    service2 = EventProcessingService(
        repository=repo2,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched2 = await service2.enrich_event_from_media(
        resident_event.id, [b"\xff\xd8frame\xff\xd9"]
    )

    assert enriched2 is not None
    assert enriched2.category == EventCategory.VERIFIED_RESIDENT
    assert enriched2.resident_id == "resident-1"


@pytest.mark.asyncio
async def test_below_threshold_person_box_does_not_block_vehicle() -> None:
    """TR-6 / AC5: below-threshold person box (0.451) does not block vehicle."""
    repository = InMemoryEventRepository()
    event = _event(
        category=EventCategory.UNKNOWN_VISITOR,
        summary="Detected activity on camera cam1",
        boxes=[
            BoundingBox("person", 0.451, 0.1, 0.1, 0.2, 0.3),  # below 0.5 threshold
            BoundingBox("car", 0.80, 0.4, 0.2, 0.9, 0.8),
        ],
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == EventCategory.VEHICLE
    conflicts = (enriched.metadata or {}).get("pass2_conflicts") or []
    assert not any(c.get("reason") == "person_subject_precedence" for c in conflicts)


@pytest.mark.asyncio
async def test_conflict_recorded_in_pass2_audit_block() -> None:
    """TR-7 / AC4: blocked demotion is auditable in pass2_conflicts and pass2.conflicts."""
    repository = InMemoryEventRepository()
    event = _event(
        category=EventCategory.UNKNOWN_VISITOR,
        summary="Detected unknown person on camera cam1",
        boxes=[
            BoundingBox("person", 0.77, 0.1, 0.1, 0.3, 0.8),
            BoundingBox("vehicle", 0.66, 0.5, 0.2, 0.9, 0.7),
        ],
    )
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    conflicts = (enriched.metadata or {}).get("pass2_conflicts")
    assert isinstance(conflicts, list) and conflicts
    pass2 = (enriched.metadata or {}).get("pass2") or {}
    assert pass2.get("conflicts") == conflicts
    conflict = conflicts[0]
    assert conflict["source"] == "vision_cascade"
    assert conflict["proposed_category"] == "vehicle"
    assert conflict["kept_category"] == "unknown_visitor"
    assert conflict["reason"] == "person_subject_precedence"
    assert "person_box_confidence_max" in conflict
    assert "threshold" in conflict


class _Pass1Detector:
    def detect_objects(self, _image: bytes) -> tuple[list[BoundingBox], float]:
        return (
            [
                BoundingBox("person", 0.80, 0.1, 0.1, 0.3, 0.8),
                BoundingBox("car", 0.75, 0.5, 0.2, 0.9, 0.7),
            ],
            1.0,
        )


@pytest.mark.asyncio
async def test_pass1_ingest_person_box_blocks_vehicle_demotion() -> None:
    """AC1 end-to-end (Pass 1): person+vehicle evidence must not resolve to vehicle."""
    repository = InMemoryEventRepository()
    service = EventProcessingService(
        repository=repository,
        light_ml_detector=_Pass1Detector(),
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    event = await service.ingest_raw_event(
        "cam1",
        {
            "image": b"\xff\xd8frame\xff\xd9",
            "metadata": {"ai_tags": ["person", "vehicle"]},
        },
    )

    assert event.category != EventCategory.VEHICLE
    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert "unknown vehicle" not in (event.summary or "").lower()
    conflicts = (event.metadata or {}).get("pass2_conflicts") or []
    assert any(c.get("reason") == "person_subject_precedence" for c in conflicts)


@pytest.mark.asyncio
async def test_pass1_ingest_person_box_blocks_vehicle_and_pet_ai_tag_demotion() -> None:
    """Regression: ai_tags vehicle+pet must not override qualifying person evidence."""
    repository = InMemoryEventRepository()
    service = EventProcessingService(
        repository=repository,
        light_ml_detector=_Pass1Detector(),
        vision_inference=_StubVision(EventCategory.VEHICLE),
    )

    event = await service.ingest_raw_event(
        "cam1",
        {
            "image": b"\xff\xd8frame\xff\xd9",
            "metadata": {"ai_tags": ["person", "vehicle", "pet"]},
        },
    )

    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.category != EventCategory.VEHICLE
    assert event.category != EventCategory.KNOWN_PET
    assert "unknown vehicle" not in (event.summary or "").lower()
    conflicts = (event.metadata or {}).get("pass2_conflicts") or []
    precedence = [c for c in conflicts if c.get("reason") == "person_subject_precedence"]
    assert precedence
    assert any(c.get("proposed_category") == "vehicle" for c in precedence)
    assert any(c.get("proposed_category") == "known_pet" for c in precedence)


def test_decide_correction_prefers_person_over_vehicle_track() -> None:
    """Person precedence applies when story correction sees mixed person+vehicle tracks."""
    from datetime import timedelta

    from lookout.domain.story import FrameObservation, Track, decide_correction

    anchor = datetime(2026, 1, 1, tzinfo=UTC)
    observations = [
        FrameObservation(anchor, "person-1", "person", 0.8, (0.1, 0.1, 0.2, 0.2)),
        FrameObservation(anchor, "vehicle-1", "car", 0.9, (0.5, 0.2, 0.9, 0.7)),
        FrameObservation(
            anchor + timedelta(seconds=1),
            "person-1",
            "person",
            0.8,
            (0.1, 0.1, 0.2, 0.2),
        ),
        FrameObservation(
            anchor + timedelta(seconds=1),
            "vehicle-1",
            "car",
            0.9,
            (0.5, 0.2, 0.9, 0.7),
        ),
    ]
    tracks = [
        Track(
            entity="vehicle-1",
            label="car",
            first_at=anchor,
            last_at=anchor + timedelta(seconds=1),
            frame_count=5,
            max_confidence=0.95,
            zones=(),
            first_bbox=(0.5, 0.2, 0.9, 0.7),
            last_bbox=(0.5, 0.2, 0.9, 0.7),
            observations=(observations[1], observations[3]),
            track_id="t-vehicle",
        ),
        Track(
            entity="person-1",
            label="person",
            first_at=anchor,
            last_at=anchor + timedelta(seconds=1),
            frame_count=2,
            max_confidence=0.8,
            zones=(),
            first_bbox=(0.1, 0.1, 0.2, 0.2),
            last_bbox=(0.1, 0.1, 0.2, 0.2),
            observations=(observations[0], observations[2]),
            track_id="t-person",
        ),
    ]

    correction = decide_correction(
        "false_positive",
        observations,
        tracks,
        [],
        posture_min_frames=3,
        sustained_elimination=False,
    )

    assert correction is not None
    assert correction.category == "unknown_visitor"
    assert correction.reason == "sustained_object_detection"
    assert correction.provenance["entity"] == "person-1"
