"""AC1-AC5: saved-entity identity must be evidence-only, never a prior."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from lookout.adapters.entity_matcher import EntityCatalogMatcher
from lookout.adapters.light_ml import LightMLObjectDetector
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import (
    EntityMatchingConfig,
    LookoutConfig,
    PetConfig,
    ResidentConfig,
    VehicleConfig,
)
from lookout.domain.identity import EntityIdentityEvidence
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService
from lookout.domain.story import TimedFrame, build_tracks, summarize_story

JPEG = b"\xff\xd8\xff\xe0Alvin Bea Mochi Rex Silver Honda Civic\xff\xd9"

ALVIN = ResidentConfig(id="alvin", name="Alvin")
BEA = ResidentConfig(id="bea", name="Bea")
MOCHI = PetConfig(id="mochi", name="Mochi", species="dog")
REX = PetConfig(id="rex", name="Rex", species="dog")
SILVER = VehicleConfig(id="silver", name="Silver Honda Civic", color="silver")
TESLA = VehicleConfig(id="tesla", name="Blue Tesla", color="blue")

PERSON = BoundingBox("person", 0.93, 0.1, 0.2, 0.4, 0.8)
PERSON_PAYLOAD = {
    "image": b"\xff\xd8\xff\xe0opaque-frame",
    "metadata": {"ai_tags": ["person"]},
}


def box(label: str, x: float = 0.1) -> BoundingBox:
    return BoundingBox(label, 0.9, x, 0.1, x + 0.2, 0.8)


def ev(
    entity_type: str, entity_id: str, confidence: float, index: int | None = None
) -> EntityIdentityEvidence:
    return EntityIdentityEvidence(entity_type, entity_id, confidence, box_index=index)


def names(
    matcher: EntityCatalogMatcher,
    boxes: list[BoundingBox],
    evidence: list[EntityIdentityEvidence] | None = None,
) -> list[str]:
    return matcher.match_entities_for_boxes(boxes, frame_bytes=JPEG, evidence=evidence)[1]


class _SingleBoxDetector:
    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect_objects(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return self.boxes, 1.0


class _Provider:
    def __init__(self, evidence: list[EntityIdentityEvidence]) -> None:
        self.evidence = list(evidence)

    async def identify_entities(self, _image_bytes: bytes) -> list[EntityIdentityEvidence]:
        return list(self.evidence)


class _StubOnnx:
    available = True
    unavailable_reason = None

    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return list(self.boxes), 1.0


class _StubVision:
    """Pass 2 VLM stub that re-classifies an unresolved event by class only."""

    def __init__(self, category: EventCategory) -> None:
        self.category = category

    async def analyze_scene(
        self, _image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, None]:
        return self.category, DetectionMetrics(confidence=0.9), None


def _story_summary(
    matcher: EntityCatalogMatcher,
    boxes: list[BoundingBox],
    evidence_by_frame: list[list[EntityIdentityEvidence]],
) -> str:
    detector = LightMLObjectDetector(onnx=_StubOnnx(boxes), entity_matcher=matcher)
    frames = [
        TimedFrame(datetime(2026, 1, 1, 12, 0, index, tzinfo=UTC), b"frame") for index in range(3)
    ]
    result = detector.analyze_timed_frames(frames, evidence_by_frame=evidence_by_frame)
    return summarize_story([], build_tracks(result.observations))


def _event(
    category: EventCategory,
    boxes: list[BoundingBox],
    *,
    matched_entities: list[str] | None = None,
    summary: str = "Detected activity",
) -> CameraEvent:
    return CameraEvent(
        id="evt-identity",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=ThreatLevel.INFO,
        summary=summary,
        metrics=DetectionMetrics(bounding_boxes=boxes),
        matched_entities=matched_entities or [],
    )


# AC1 / AC4 — a single enrolment and JPEG bytes are not evidence.
def test_single_resident_unknown_visitor_stays_unknown() -> None:
    """TR-7: opaque bytes containing the resident name do not name a stranger."""
    annotated, matched, resident_id, pet_id, vehicle_id = EntityCatalogMatcher(
        residents=[ALVIN]
    ).match_entities_for_boxes([box("person")], frame_bytes=JPEG)

    assert matched == []
    assert resident_id is None
    assert pet_id is None and vehicle_id is None
    assert annotated[0].entity_name is None

    payload = serialize_event(
        _event(EventCategory.UNKNOWN_VISITOR, annotated, summary="Detected unknown person")
    )
    assert "Alvin" not in payload["summary"]
    assert "Alvin" not in payload["matched_entity_types"]


def test_single_resident_confident_evidence_names_alvin() -> None:
    """TR-8: catalog-backed evidence with a real score names the resident."""
    annotated, matched, resident_id, _, _ = EntityCatalogMatcher(
        residents=[ALVIN]
    ).match_entities_for_boxes(
        [box("person")], frame_bytes=JPEG, evidence=[ev("resident", "alvin", 0.9, 0)]
    )

    assert matched == ["Alvin"]
    assert resident_id == "alvin"
    assert annotated[0].entity_id == "alvin"
    assert annotated[0].entity_name == "Alvin"


def test_single_resident_low_confidence_evidence_stays_unknown() -> None:
    """TR-9: below the confidence floor stays unknown."""
    _, matched, resident_id, _, _ = EntityCatalogMatcher(
        residents=[ALVIN]
    ).match_entities_for_boxes(
        [box("person")], evidence=[ev("resident", "alvin", 0.59, 0)], min_confidence=0.6
    )

    assert matched == []
    assert resident_id is None


# AC2 — multiple enrolments must not cross-label.
def test_multiple_residents_match_correct_or_unknown() -> None:
    """TR-10: evidence targets its own box; the other box stays unknown."""
    matcher = EntityCatalogMatcher(residents=[ALVIN, BEA])
    two = [box("person", 0.10), box("person", 0.60)]

    annotated, matched, resident_id, _, _ = matcher.match_entities_for_boxes(
        two, evidence=[ev("resident", "bea", 0.90, 1)]
    )
    assert matched == ["Bea"]
    assert annotated[0].entity_name is None
    assert annotated[1].entity_id == "bea"
    assert resident_id == "bea"

    annotated, matched, _, _, _ = matcher.match_entities_for_boxes(
        two,
        evidence=[ev("resident", "alvin", 0.90, 0), ev("resident", "bea", 0.90, 1)],
    )
    assert [item.entity_id for item in annotated] == ["alvin", "bea"]
    assert matched == ["Alvin", "Bea"]


def test_ambiguous_resident_evidence_stays_unknown() -> None:
    """TR-11: a runner-up inside the ambiguity margin keeps the box unknown."""
    _, matched, resident_id, _, _ = EntityCatalogMatcher(
        residents=[ALVIN, BEA], ambiguity_margin=0.1
    ).match_entities_for_boxes(
        [box("person")],
        evidence=[ev("resident", "alvin", 0.85, 0), ev("resident", "bea", 0.80, 0)],
    )

    assert matched == []
    assert resident_id is None


def test_unscoped_evidence_requires_one_box_of_the_class() -> None:
    """TR-12: box-less evidence is scoped to a sole class box only."""
    matcher = EntityCatalogMatcher(residents=[ALVIN])
    assert names(matcher, [box("person")], [ev("resident", "alvin", 0.9)]) == ["Alvin"]

    two = [box("person", 0.10), box("person", 0.60)]
    assert names(matcher, two, [ev("resident", "alvin", 0.9)]) == []


def test_text_bytes_never_confirm_identity() -> None:
    """TR-13: both catalog names present in the bytes still name nothing."""
    _, matched, resident_id, _, _ = EntityCatalogMatcher(
        residents=[ALVIN, BEA]
    ).match_entities_for_boxes([box("person")], frame_bytes=b"... Alvin Bea ...", evidence=None)

    assert matched == []
    assert resident_id is None


def test_foreign_preannotated_name_is_never_emitted() -> None:
    """An unresolvable upstream annotation never reaches copy or prose."""
    foreign_name = BoundingBox("person", 0.9, 0.1, 0.1, 0.3, 0.8, entity_name="Ghost Stranger")
    annotated, matched, resident_id, _, _ = EntityCatalogMatcher(
        residents=[ALVIN]
    ).match_entities_for_boxes([foreign_name])

    assert matched == []
    assert resident_id is None
    assert annotated[0].entity_id is None
    assert annotated[0].entity_name is None

    payload = serialize_event(
        _event(EventCategory.UNKNOWN_VISITOR, annotated, summary="Detected unknown person")
    )
    assert "Ghost Stranger" not in payload["summary"]
    assert payload["matched_entity_types"] == {}

    story = _story_summary(EntityCatalogMatcher(residents=[ALVIN]), [foreign_name], [[], [], []])
    assert "A person" in story
    assert "Ghost Stranger" not in story

    foreign_id = BoundingBox("person", 0.9, 0.1, 0.1, 0.3, 0.8, entity_id="ghost")
    annotated_id, matched_id, _, _, _ = EntityCatalogMatcher(
        residents=[ALVIN]
    ).match_entities_for_boxes([foreign_id])

    assert matched_id == []
    assert annotated_id[0].entity_id is None
    assert annotated_id[0].entity_name is None


# AC3 — pets and vehicles follow the same evidence rule.
def test_single_pet_unknown_dog_stays_unknown() -> None:
    """TR-14: a sole enrolled pet does not name an unrelated dog."""
    annotated, matched, _, pet_id, _ = EntityCatalogMatcher(pets=[MOCHI]).match_entities_for_boxes(
        [box("dog")], frame_bytes=JPEG
    )

    assert matched == []
    assert pet_id is None
    assert annotated[0].entity_name is None
    assert "Mochi" not in _story_summary(
        EntityCatalogMatcher(pets=[MOCHI]), [box("dog")], [[], [], []]
    )

    payload = serialize_event(
        _event(EventCategory.KNOWN_PET, annotated, summary="Detected unknown pet")
    )
    assert "Mochi" not in payload["summary"]
    assert "Mochi" not in payload["matched_entity_types"]


def test_multiple_pets_match_correct_or_unknown() -> None:
    """TR-15: two dog boxes map each detection to the right pet or unknown."""
    annotated, matched, _, pet_id, _ = EntityCatalogMatcher(
        pets=[MOCHI, REX]
    ).match_entities_for_boxes(
        [box("dog", 0.10), box("dog", 0.60)],
        evidence=[ev("pet", "rex", 0.90, 1)],
    )

    assert matched == ["Rex"]
    assert annotated[0].entity_name is None
    assert annotated[1].entity_id == "rex"
    assert pet_id == "rex"


def test_no_vehicles_enrolled_keeps_cars_unknown() -> None:
    """TR-16: foreign vehicle evidence cannot name a car with no catalog entry."""
    _, matched, _, _, vehicle_id = EntityCatalogMatcher(vehicles=[]).match_entities_for_boxes(
        [box("car")], evidence=[ev("vehicle", "ghost", 0.99, 0)]
    )

    assert matched == []
    assert vehicle_id is None


def test_single_vehicle_unknown_car_stays_unknown() -> None:
    """TR-17: one enrolled vehicle plus its name in the bytes is not a match."""
    _, matched, _, _, vehicle_id = EntityCatalogMatcher(vehicles=[SILVER]).match_entities_for_boxes(
        [box("car")], frame_bytes=JPEG
    )

    assert matched == []
    assert vehicle_id is None


def test_enrolled_vehicle_confidence_evidence_names_correct_car() -> None:
    """TR-18: confident vehicle evidence names the enrolled car."""
    _, matched, _, _, vehicle_id = EntityCatalogMatcher(vehicles=[SILVER]).match_entities_for_boxes(
        [box("car")], evidence=[ev("vehicle", "silver", 0.90, 0)]
    )

    assert matched == ["Silver Honda Civic"]
    assert vehicle_id == "silver"


def test_ambiguous_vehicle_evidence_stays_unknown() -> None:
    """TR-19: ambiguity is class-independent and keeps the car unknown."""
    _, matched, _, _, vehicle_id = EntityCatalogMatcher(
        vehicles=[SILVER, TESLA], ambiguity_margin=0.1
    ).match_entities_for_boxes(
        [box("car")],
        evidence=[ev("vehicle", "silver", 0.80, 0), ev("vehicle", "tesla", 0.75, 0)],
    )

    assert matched == []
    assert vehicle_id is None


def test_singleton_opt_in_is_explicit_and_off_by_default() -> None:
    """TR-20: the prior is opt-in only; the default names nothing."""
    assert names(EntityCatalogMatcher(residents=[ALVIN]), [box("person")]) == []
    assert names(
        EntityCatalogMatcher(residents=[ALVIN], allow_singleton_match=True),
        [box("person")],
    ) == ["Alvin"]


# AC4 — event and story copy agree, and unknowns stay neutral.
@pytest.mark.asyncio
async def test_event_copy_and_story_use_name_only_with_evidence() -> None:
    """TR-21: the same evidence decision drives event copy and story prose."""
    known = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_SingleBoxDetector([PERSON]),
        entity_matcher=EntityCatalogMatcher(residents=[ALVIN]),
        identity_provider=_Provider([ev("resident", "alvin", 0.93)]),
    )
    event = await known.ingest_raw_event("cam1", PERSON_PAYLOAD)
    assert event.matched_entities == ["Alvin"]
    assert "Alvin" in event.summary

    unknown = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_SingleBoxDetector([PERSON]),
        entity_matcher=EntityCatalogMatcher(residents=[ALVIN]),
        identity_provider=_Provider([]),
    )
    stranger = await unknown.ingest_raw_event("cam1", PERSON_PAYLOAD)
    assert stranger.matched_entities == []
    assert "unknown person" in stranger.summary
    assert "Alvin" not in stranger.summary

    named_story = _story_summary(
        EntityCatalogMatcher(residents=[ALVIN]),
        [PERSON],
        [[ev("resident", "alvin", 0.93)] for _ in range(3)],
    )
    assert "Alvin the person" in named_story

    anonymous_story = _story_summary(
        EntityCatalogMatcher(residents=[ALVIN]), [PERSON], [[], [], []]
    )
    assert "A person" in anonymous_story
    assert "Alvin" not in anonymous_story


@pytest.mark.asyncio
async def test_unknown_event_copy_uses_neutral_subject_for_pet_and_vehicle() -> None:
    """TR-22: unknown pets and cars summarize with a neutral phrase, no name."""
    pet_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_SingleBoxDetector([box("dog")]),
        entity_matcher=EntityCatalogMatcher(pets=[MOCHI]),
    )
    pet_event = await pet_service.ingest_raw_event(
        "cam1", {"image": b"\xff\xd8\xff\xe0opaque", "metadata": {"ai_tags": ["pet"]}}
    )
    assert "unknown pet" in pet_event.summary
    assert "Mochi" not in pet_event.summary

    vehicle_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_SingleBoxDetector([box("car")]),
        entity_matcher=EntityCatalogMatcher(vehicles=[SILVER]),
    )
    vehicle_event = await vehicle_service.ingest_raw_event(
        "cam1", {"image": b"\xff\xd8\xff\xe0opaque", "metadata": {"ai_tags": ["vehicle"]}}
    )
    assert "unknown vehicle" in vehicle_event.summary
    assert "Silver Honda Civic" not in vehicle_event.summary


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vision_category", "boxes", "expected_phrase"),
    [
        (EventCategory.KNOWN_PET, [], "unknown pet"),
        (EventCategory.KNOWN_PET, [box("dog")], "unknown pet (dog)"),
        (EventCategory.VERIFIED_RESIDENT, [], "unknown person"),
        (EventCategory.VERIFIED_RESIDENT, [box("person")], "unknown person"),
        (EventCategory.VEHICLE, [], "unknown vehicle"),
        (EventCategory.VEHICLE, [box("car")], "unknown vehicle (car)"),
    ],
)
async def test_unresolved_vlm_reclassification_stays_neutral(
    vision_category: EventCategory,
    boxes: list[BoundingBox],
    expected_phrase: str,
) -> None:
    """An unresolved event re-classified by the VLM never claims a known identity."""
    repository = InMemoryEventRepository()
    event = _event(EventCategory.UNKNOWN_VISITOR, boxes)
    await repository.save(event)
    service = EventProcessingService(
        repository=repository,
        vision_inference=_StubVision(vision_category),
    )

    enriched = await service.enrich_event_from_media(event.id, [b"\xff\xd8frame\xff\xd9"])

    assert enriched is not None
    assert enriched.category == vision_category
    assert enriched.matched_entities == []
    assert enriched.summary == f"Detected {expected_phrase} on camera cam1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tags", "expected_phrase"),
    [
        (["pet"], "unknown pet"),
        (["person"], "unknown person"),
        (["vehicle"], "unknown vehicle"),
    ],
)
async def test_tag_only_event_copy_is_neutral(tags: list[str], expected_phrase: str) -> None:
    """An ai_tags class with no detection boxes still has no known identity."""
    service = EventProcessingService(repository=InMemoryEventRepository())
    event = await service.ingest_raw_event(
        "cam1", {"image": b"\xff\xd8opaque\xff\xd9", "metadata": {"ai_tags": tags}}
    )

    assert event.matched_entities == []
    assert event.summary == f"Detected {expected_phrase} on camera cam1"


def test_pet_elimination_copy_without_pet_evidence_stays_neutral() -> None:
    """TR-23: an unnamed dog box never invents a pet name in elimination copy."""
    event = _event(EventCategory.PET_ELIMINATION, [box("dog")])
    payload = serialize_event(event)

    assert payload["summary"] == "Pet elimination detected"
    assert "Mochi" not in payload["summary"]


def test_entity_matching_config_defaults_are_safe() -> None:
    """TR-24: the shipped policy is evidence-first with the prior off."""
    policy = EntityMatchingConfig()
    assert policy.allow_singleton_match is False
    assert policy.min_confidence == 0.6
    assert policy.ambiguity_margin == 0.1
    assert LookoutConfig().entity_matching.allow_singleton_match is False
