"""Match confidence explanations: score, source, threshold, and reference (#294).

AC1-AC5: the explanation is a read-only projection of the matcher's decision.
It reports the policy and the exact reference, names a rejection reason for an
unknown detection without exposing a saved photo, and degrades safely when a
stored/foreign payload is hostile.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from lookout.adapters.entity_matcher import EntityCatalogMatcher
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.photo_recognition import PhotoRecognitionAdapter
from lookout.adapters.web.app import create_app
from lookout.adapters.web.entity_catalog import build_reference_index
from lookout.adapters.web.serialization import serialize_event, serialize_event_for_read
from lookout.config.schema import (
    LookoutConfig,
    PetConfig,
    ResidentConfig,
    StorageConfig,
    VehicleConfig,
)
from lookout.domain.identity import EntityIdentityEvidence
from lookout.domain.match_explanation import (
    BoxMatchExplanation,
    MatchExplanation,
    public_payload,
    record_explanation,
)
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService

PERSON = BoundingBox("person", 0.92, 0.05, 0.05, 0.55, 0.55)
DOG = BoundingBox("dog", 0.92, 0.05, 0.05, 0.55, 0.55)
CAR = BoundingBox("car", 0.92, 0.05, 0.05, 0.55, 0.55)


def _png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _render_vehicle(body: tuple[int, int, int], accent: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 80, 200, 165], fill=body)
    draw.rectangle([65, 92, 155, 128], fill=accent)
    draw.ellipse([45, 150, 85, 190], fill=(25, 25, 25))
    draw.ellipse([140, 150, 180, 190], fill=(25, 25, 25))
    return image


def _render_pet(body: tuple[int, int, int], accent: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.ellipse([35, 105, 185, 190], fill=body)
    draw.ellipse([55, 50, 125, 120], fill=body)
    draw.polygon([(62, 60), (78, 26), (96, 56)], fill=accent)
    draw.polygon([(92, 56), (112, 26), (120, 62)], fill=accent)
    return image


SILVER = _render_vehicle((120, 128, 140), (40, 70, 130))
RED = _render_vehicle((180, 30, 30), (240, 220, 180))
MOCHI = _render_pet((160, 100, 45), (240, 220, 180))


def _frame_with(image: Image.Image, box: BoundingBox = CAR) -> bytes:
    frame = Image.new("RGB", (440, 440), (245, 246, 248))
    frame.paste(image, (int(box.x_min * 440), int(box.y_min * 440)))
    buffer = BytesIO()
    frame.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def _event(
    event_id: str = "evt-294",
    *,
    boxes: list[BoundingBox] | None = None,
    matched: list[str] | None = None,
    category: EventCategory = EventCategory.UNKNOWN_VISITOR,
    metadata: dict[str, Any] | None = None,
    resident_id: str | None = None,
    pet_id: str | None = None,
) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="side-yard",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=ThreatLevel.INFO,
        summary="Detected activity",
        metrics=DetectionMetrics(bounding_boxes=boxes or []),
        matched_entities=matched or [],
        resident_id=resident_id,
        pet_id=pet_id,
        metadata=metadata or {},
    )


def _ev(
    entity_type: str,
    entity_id: str,
    confidence: float,
    index: int | None = None,
    source: str = "face_embedding",
) -> EntityIdentityEvidence:
    return EntityIdentityEvidence(
        entity_type=entity_type,
        entity_id=entity_id,
        confidence=confidence,
        box_index=index,
        source=source,
    )


def _write_ref(root: Path, entity_id: str, filename: str, payload: bytes) -> str:
    target = root / "entities" / entity_id / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return f"/media/entities/{entity_id}/{filename}"


def _vehicle_photo_matcher(tmp_path: Path, *, min_similarity: float = 0.85):
    root = tmp_path / "data"
    hint = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    adapter = PhotoRecognitionAdapter(root, min_similarity=min_similarity)
    vehicle = VehicleConfig(id="vehicle-silver", name="Silver Sedan", enrolled_photos=[hint])
    return EntityCatalogMatcher(vehicles=[vehicle], photo_matcher=adapter), adapter, hint, root


@pytest.fixture
def api_client(tmp_path: Path):
    config = LookoutConfig(
        system_name="Match Explanation",
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=":memory:",
        ),
    )
    with TestClient(create_app(config=config)) as client:
        yield client


# TR-1 / AC4 — the detailed result is the legacy tuple, single-sourced.
def test_detailed_result_matches_legacy_tuple_for_same_inputs(tmp_path: Path) -> None:
    resident = ResidentConfig(id="resident-alvin", name="Alvin")
    matcher = EntityCatalogMatcher(residents=[resident], min_confidence=0.6)
    evidence = [_ev("resident", "resident-alvin", 0.93, 0)]

    detailed = matcher.match_entities_detailed([PERSON], evidence=evidence)
    legacy = matcher.match_entities_for_boxes([PERSON], evidence=evidence)
    assert detailed.annotated_boxes == legacy[0]
    assert detailed.matched_names == legacy[1]
    assert detailed.resident_id == legacy[2]
    assert detailed.pet_id == legacy[3]
    assert detailed.vehicle_id == legacy[4]

    photo_matcher, _adapter, _hint, _root = _vehicle_photo_matcher(tmp_path)
    photo_detailed = photo_matcher.match_entities_detailed([CAR], frame_bytes=_frame_with(SILVER))
    photo_legacy = photo_matcher.match_entities_for_boxes([CAR], frame_bytes=_frame_with(SILVER))
    assert photo_detailed.annotated_boxes == photo_legacy[0]
    assert photo_detailed.matched_names == photo_legacy[1]
    assert photo_detailed.vehicle_id == photo_legacy[4]

    singleton = EntityCatalogMatcher(residents=[resident], allow_singleton_match=True)
    assert (
        singleton.match_entities_detailed([PERSON]).annotated_boxes
        == (singleton.match_entities_for_boxes([PERSON])[0])
    )


# TR-2 / AC1 — a confident resident match explains the face score and reference.
def test_confident_resident_match_explains_face_score_and_reference(
    api_client: TestClient, tmp_path: Path
) -> None:
    created = api_client.post(
        "/api/entities",
        json={"id": "resident-alvin", "name": "Alvin", "entity_type": "resident"},
    )
    assert created.status_code == 200, created.text
    uploaded = api_client.post(
        "/api/entities/resident-alvin/photos",
        files={
            "file": ("alvin.png", _png(_render_pet((200, 170, 140), (60, 40, 20))), "image/png")
        },
        data={"name": "Alvin", "entity_type": "resident"},
    )
    assert uploaded.status_code == 200, uploaded.text

    event = _event(boxes=[PERSON], category=EventCategory.VERIFIED_RESIDENT)
    matcher = api_client.app.state.event_service.entity_matcher
    matcher.annotate_event(
        event,
        evidence=[_ev("resident", "resident-alvin", 0.93, 0)],
    )
    block = event.metadata["identity_match"]
    entry = block["boxes"][0]
    assert block["status"] == "matched"
    assert entry["source"] == "face_embedding"
    assert entry["score"] == 0.93
    assert entry["threshold"] == 0.6
    assert entry["entity_name"] == "Alvin"
    assert entry["reference"] is None

    api_client.portal.call(api_client.app.state.repository.save, event)
    detail = api_client.get("/api/events/evt-294").json()
    assert detail["match_explanation"]["boxes"][0]["reference"] == (
        "/media/entities/resident-alvin/alvin.png"
    )
    assert detail["matched_references"][0]["photo"] == ("/media/entities/resident-alvin/alvin.png")


# TR-3 / AC1 — a confident photo match reports the exact enrolled reference.
def test_confident_photo_match_explains_exact_reference_and_source(
    api_client: TestClient,
) -> None:
    uploaded = api_client.post(
        "/api/entities/vehicle-silver/photos",
        files={"file": ("ref.png", _png(SILVER), "image/png")},
        data={"name": "Silver Sedan", "entity_type": "vehicle"},
    )
    assert uploaded.status_code == 200, uploaded.text

    matcher = api_client.app.state.event_service.entity_matcher
    result = matcher.match_entities_detailed([CAR], frame_bytes=_frame_with(SILVER))
    entry = result.explanation.to_dict()["boxes"][0]
    assert entry["status"] == "matched"
    assert entry["source"] == "reference_photo"
    assert entry["threshold"] == max(0.6, 0.85)
    assert entry["reference"] == "/media/entities/vehicle-silver/ref.png"
    served = api_client.get(entry["reference"])
    assert served.status_code == 200
    assert served.content == _png(SILVER)


# TR-4 / AC2 — an unknown detection names the reason and never a reference.
def test_unknown_detection_reports_reason_and_no_reference() -> None:
    mochi = PetConfig(id="pet-mochi", name="Mochi", species="dog")
    matcher = EntityCatalogMatcher(pets=[mochi], min_confidence=0.6)
    result = matcher.match_entities_detailed([DOG], evidence=[_ev("pet", "pet-mochi", 0.40)])
    plain = result.explanation.to_dict()
    box = plain["boxes"][0]

    assert plain["status"] == "unknown"
    assert box["reason"] == "below_threshold"
    assert box["reference"] is None
    assert box["candidates"][0]["name"] == "Mochi"
    assert box["candidates"][0]["score"] == 0.40
    assert all(
        "reference" not in candidate and "photo" not in candidate for candidate in box["candidates"]
    )


# TR-5 / AC2 — an ambiguous pair reports the margin and no reference.
@pytest.mark.asyncio
async def test_ambiguous_detection_reports_margin_and_no_reference() -> None:
    matcher = EntityCatalogMatcher(
        residents=[
            ResidentConfig(id="resident-alvin", name="Alvin"),
            ResidentConfig(id="resident-bea", name="Bea"),
        ],
        ambiguity_margin=0.1,
    )
    result = matcher.match_entities_detailed(
        [PERSON],
        evidence=[
            _ev("resident", "resident-alvin", 0.85, 0),
            _ev("resident", "resident-bea", 0.80, 0),
        ],
    )
    plain = result.explanation.to_dict()
    box = plain["boxes"][0]
    assert box["reason"] == "ambiguous"
    assert box["reference"] is None
    assert {candidate["name"] for candidate in box["candidates"]} == {"Alvin", "Bea"}
    assert {candidate["score"] for candidate in box["candidates"]} == {0.85, 0.80}

    event = _event()
    record_explanation(event.metadata, result.explanation)
    payload = await serialize_event_for_read(event, media_dir=None, reference_index={})
    assert payload["matched_references"] == []
    assert payload["match_explanation"]["boxes"][0]["reference"] is None


# TR-6 / AC2 — no catalog and unscoped evidence are named reasons.
def test_no_catalog_and_unscoped_evidence_are_named_reasons() -> None:
    no_catalog = EntityCatalogMatcher(vehicles=[]).match_entities_detailed([CAR])
    no_catalog_box = no_catalog.explanation.to_dict()["boxes"][0]
    assert no_catalog_box["reason"] == "no_catalog"
    assert no_catalog_box["candidates"] == []
    assert no_catalog_box["reference"] is None

    matcher = EntityCatalogMatcher(residents=[ResidentConfig(id="resident-alvin", name="Alvin")])
    second_person = BoundingBox("person", 0.9, 0.55, 0.05, 0.95, 0.55)
    unscoped = matcher.match_entities_detailed(
        [PERSON, second_person], evidence=[_ev("resident", "resident-alvin", 0.9)]
    )
    for box in unscoped.explanation.to_dict()["boxes"]:
        assert box["reason"] == "unscoped_evidence"
        assert box["candidates"] == []
        assert box["reference"] is None


# TR-7 / AC5 — a near miss is explained at the photo's own threshold, not named.
def test_photo_below_its_own_threshold_is_explained_not_promoted(tmp_path: Path) -> None:
    matcher, adapter, _hint, _root = _vehicle_photo_matcher(tmp_path, min_similarity=0.99)
    result = matcher.match_entities_detailed([CAR], frame_bytes=_frame_with(RED))
    assert result.matched_names == []
    box = result.explanation.to_dict()["boxes"][0]
    assert box["status"] == "unknown"
    assert box["reason"] == "below_threshold"
    assert box["threshold"] == adapter.min_similarity
    assert box["reference"] is None
    assert box["candidates"]


# TR-8 / AC1 — the explanation reports the matcher's real policy values.
def test_matcher_policy_thresholds_are_reported(tmp_path: Path) -> None:
    matcher, adapter, _hint, _root = _vehicle_photo_matcher(tmp_path)
    matcher.min_confidence = 0.8
    matcher.ambiguity_margin = 0.2
    result = matcher.match_entities_detailed([CAR], frame_bytes=_frame_with(SILVER))
    plain = result.explanation.to_dict()
    assert plain["min_confidence"] == 0.8
    assert plain["ambiguity_margin"] == 0.2
    assert plain["photo_threshold"] == adapter.min_similarity

    evidence_matcher = EntityCatalogMatcher(
        residents=[ResidentConfig(id="resident-alvin", name="Alvin")],
        min_confidence=0.8,
    )
    below = evidence_matcher.match_entities_detailed(
        [PERSON], evidence=[_ev("resident", "resident-alvin", 0.79)]
    )
    assert below.matched_names == []
    assert below.explanation.to_dict()["boxes"][0]["reason"] == "below_threshold"


# TR-9 / AC1 — a whole-frame face match is explained without a fabricated box.
def test_whole_frame_face_match_is_explained_without_a_detection_box() -> None:
    from lookout.domain.match_explanation import frame_match_explanation

    explanation = frame_match_explanation(
        [_ev("resident", "resident-alvin", 0.93)],
        entity_id="resident-alvin",
        entity_name="Alvin",
        min_confidence=0.6,
        ambiguity_margin=0.1,
    )
    entry = explanation.to_dict()["boxes"][0]
    assert entry["box_index"] is None
    assert entry["label"] == "person"
    assert entry["status"] == "matched"
    assert entry["score"] == 0.93
    assert entry["source"] == "face_embedding"
    assert entry["threshold_met"] is True
    assert entry["margin_met"] is True


# TR-10 / AC4 — Pass 2 cannot downgrade or duplicate a recorded explanation.
def test_pass_two_does_not_downgrade_a_recorded_explanation() -> None:
    matcher = EntityCatalogMatcher(
        residents=[
            ResidentConfig(id="resident-alvin", name="Alvin"),
            ResidentConfig(id="resident-bea", name="Bea"),
        ]
    )
    first = BoundingBox("person", 0.9, 0.05, 0.05, 0.45, 0.55)
    second = BoundingBox("person", 0.9, 0.55, 0.05, 0.95, 0.55)
    event = _event(boxes=[first, second])

    matcher.annotate_event(event, evidence=[_ev("resident", "resident-alvin", 0.93, 0)])
    explanation = public_payload(event.metadata["identity_match"])
    assert explanation["status"] == "matched"
    assert explanation["boxes"][0]["score"] == 0.93
    assert explanation["boxes"][0]["source"] == "face_embedding"

    matcher.annotate_event(event, evidence=[])
    after = public_payload(event.metadata["identity_match"])
    assert after["boxes"][0]["score"] == 0.93
    assert after["boxes"][0]["source"] == "face_embedding"

    matcher.annotate_event(event, evidence=[_ev("resident", "resident-bea", 0.91, 1)])
    merged = public_payload(event.metadata["identity_match"])
    keys = [(box["box_index"], box["label"]) for box in merged["boxes"]]
    assert len(keys) == len(set(keys))
    assert merged["boxes"][0]["entity_name"] == "Alvin"
    assert merged["boxes"][0]["score"] == 0.93
    assert merged["boxes"][1]["entity_name"] == "Bea"
    assert merged["status"] == "matched"


# TR-11 / AC3 — the event API carries the explanation and exact reference.
def test_event_api_serves_explanation_and_exact_matched_reference(
    api_client: TestClient,
) -> None:
    payload = _png(MOCHI)
    uploaded = api_client.post(
        "/api/entities/pet-mochi/photos",
        files={"file": ("ref.png", payload, "image/png")},
        data={"name": "Mochi", "entity_type": "pet"},
    )
    assert uploaded.status_code == 200, uploaded.text
    reference = "/media/entities/pet-mochi/ref.png"

    event = _event(boxes=[DOG], category=EventCategory.KNOWN_PET)
    matcher = api_client.app.state.event_service.entity_matcher
    matcher.annotate_event(event, frame_bytes=_frame_with(MOCHI, DOG))
    api_client.portal.call(api_client.app.state.repository.save, event)

    detail = api_client.get("/api/events/evt-294").json()
    block = detail["match_explanation"]
    entry = block["boxes"][0]
    assert block["status"] == "matched"
    assert entry["score"] >= 0.85
    assert entry["source"] == "reference_photo"
    assert entry["threshold"] == 0.85
    assert entry["reference"] == reference
    assert detail["matched_references"][0]["photo"] == entry["reference"] == reference
    assert api_client.get(entry["reference"]).content == payload
    assert "identity_match" not in detail["metadata"]

    listed = api_client.get("/api/events").json()["events"]
    listed_event = next(item for item in listed if item["id"] == "evt-294")
    assert listed_event["match_explanation"] == block


# TR-12 / AC2 — an unknown person never exposes a saved resident's photo.
def test_event_api_unknown_never_exposes_a_saved_photo(api_client: TestClient) -> None:
    payload = _png(MOCHI)
    api_client.post(
        "/api/entities",
        json={"id": "resident-alvin", "name": "Alvin", "entity_type": "resident"},
    )
    uploaded = api_client.post(
        "/api/entities/resident-alvin/photos",
        files={"file": ("alvin.png", payload, "image/png")},
        data={"name": "Alvin", "entity_type": "resident"},
    )
    assert uploaded.status_code == 200, uploaded.text
    reference = "/media/entities/resident-alvin/alvin.png"

    event = _event(boxes=[PERSON])
    matcher = api_client.app.state.event_service.entity_matcher
    matcher.annotate_event(event, evidence=[_ev("resident", "resident-alvin", 0.40, 0)])
    api_client.portal.call(api_client.app.state.repository.save, event)

    detail = api_client.get("/api/events/evt-294").json()
    block = detail["match_explanation"]
    box = block["boxes"][0]
    assert block["status"] == "unknown"
    assert box["reason"] == "below_threshold"
    assert box["candidates"][0]["name"] == "Alvin"
    assert box["candidates"][0]["score"] == 0.40
    assert detail["matched_references"] == []
    assert all(item["reference"] is None for item in block["boxes"])
    assert all(
        "reference" not in candidate and "photo" not in candidate
        for item in block["boxes"]
        for candidate in item["candidates"]
    )
    assert reference not in json.dumps(block)


# TR-13 / AC4 — a legacy event gets an additive null explanation.
async def test_legacy_event_exposes_additive_null_explanation() -> None:
    event = _event(metadata={"zone_name": "Side Yard"})
    payload = serialize_event(event)
    assert payload["match_explanation"] is None
    assert payload["metadata"] == {"zone_name": "Side Yard"}
    read_payload = await serialize_event_for_read(event, media_dir=None, reference_index={})
    assert read_payload["match_explanation"] is None
    assert read_payload["metadata"] == {"zone_name": "Side Yard"}


# TR-14 / AC5 — hostile evidence sources and reference hints are redacted.
@pytest.mark.asyncio
async def test_explanation_redacts_paths_tokens_and_unknown_sources() -> None:
    matcher = EntityCatalogMatcher(residents=[ResidentConfig(id="resident-alvin", name="Alvin")])
    result = matcher.match_entities_detailed(
        [PERSON],
        evidence=[
            _ev(
                "resident",
                "resident-alvin",
                0.93,
                0,
                source="/home/alvin/secret.png?token=abc",
            )
        ],
    )
    entry = result.explanation.to_dict()["boxes"][0]
    assert entry["source"] == "provider"

    event = _event(boxes=[PERSON])
    record_explanation(event.metadata, result.explanation)
    payload = await serialize_event_for_read(event, media_dir=None, reference_index={})
    dumped = json.dumps(payload["match_explanation"])
    assert "/home" not in dumped
    assert "token" not in dumped
    assert "?token" not in dumped

    hostile = MatchExplanation(
        status="matched",
        min_confidence=0.6,
        ambiguity_margin=0.1,
        photo_threshold=0.85,
        boxes=(
            BoxMatchExplanation(
                box_index=0,
                label="person",
                entity_type="resident",
                status="matched",
                reason=None,
                entity_id="resident-alvin",
                entity_name="Alvin",
                score=0.93,
                source="face_embedding",
                threshold=0.6,
                threshold_met=True,
                margin_met=True,
                reference="/home/alvin/secret.png?token=abc",
            ),
        ),
    )
    sanitized = hostile.to_dict()["boxes"][0]
    assert sanitized["reference"] is None


# TR-15 / AC5 — a hostile stored explanation is defanged on read.
def test_hostile_stored_explanation_is_defanged_on_read() -> None:
    event = _event(
        boxes=[PERSON],
        matched=["Alvin"],
        resident_id="resident-alvin",
        metadata={
            "identity_match": {
                "version": 1,
                "status": "matched",
                "min_confidence": 9,
                "ambiguity_margin": -3,
                "photo_threshold": 5,
                "boxes": [
                    {
                        "box_index": 0,
                        "label": "person",
                        "entity_type": "resident",
                        "status": "matched",
                        "entity_id": "../../etc/passwd",
                        "entity_name": "Alvin",
                        "score": 9,
                        "source": "https://user:pass@host/?token=x",
                        "threshold": 9,
                        "reference": "/home/alvin/secret.png?token=x",
                        "reason": "made_up_reason",
                        "candidates": [
                            {
                                "entity_id": "x",
                                "name": "Alvin",
                                "score": 9,
                                "source": "https://user:pass@host/?token=x",
                                "photo": "/home/alvin/secret.png",
                            }
                        ],
                    }
                ],
            }
        },
    )
    payload = serialize_event(event)
    block = payload["match_explanation"]
    assert block is not None
    box = block["boxes"][0]
    assert box["reference"] is None
    assert box["source"] == "provider"
    assert box["reason"] is None
    assert payload["metadata"] == {}
    dumped = json.dumps(block)
    for secret in ("/home", "user:pass", "token", ".."):
        assert secret not in dumped


# TR-16 / AC5 — ingest records the explanation from identity evidence.
class _SingleBoxDetector:
    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect_objects(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return list(self.boxes), 1.0


class _Provider:
    def __init__(self, evidence: list[EntityIdentityEvidence]) -> None:
        self.evidence = list(evidence)

    async def identify_entities(self, _image_bytes: bytes) -> list[EntityIdentityEvidence]:
        return list(self.evidence)


@pytest.mark.asyncio
async def test_ingest_records_explanation_from_identity_evidence() -> None:
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_SingleBoxDetector([PERSON]),
        entity_matcher=EntityCatalogMatcher(
            residents=[ResidentConfig(id="resident-alvin", name="Alvin")]
        ),
        identity_provider=_Provider([_ev("resident", "resident-alvin", 0.91, source="attributes")]),
    )
    event = await service.ingest_raw_event(
        "cam1", {"image": b"\xff\xd8\xff\xe0opaque", "metadata": {"ai_tags": ["person"]}}
    )
    block = public_payload(event.metadata["identity_match"])
    entry = block["boxes"][0]
    assert entry["status"] == "matched"
    assert entry["score"] == 0.91
    assert entry["source"] == "attributes"
    assert entry["score"] != PERSON.confidence
    assert event.category is EventCategory.VERIFIED_RESIDENT
    assert "Alvin" in event.summary


# Extra coverage: the whole-frame face fallback in the service records a boxless
# entry built from the same evidence (AC1/AC3).
@pytest.mark.asyncio
async def test_ingest_face_only_fallback_records_a_boxless_entry() -> None:
    class _NoDetector:
        def detect_objects(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
            return [], 0.0

    class _Faces:
        def identify_faces(self, _image_bytes: bytes) -> list[tuple[str, float]]:
            return [("resident-alvin", 0.93)]

    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=_NoDetector(),
        entity_matcher=EntityCatalogMatcher(
            residents=[ResidentConfig(id="resident-alvin", name="Alvin")]
        ),
        face_recognition=_Faces(),
    )
    event = await service.ingest_raw_event(
        "cam1", {"image": b"\xff\xd8\xff\xe0opaque", "metadata": {"ai_tags": ["person"]}}
    )
    block = public_payload(event.metadata["identity_match"])
    assert block is not None
    entry = block["boxes"][0]
    assert entry["box_index"] is None
    assert entry["entity_name"] == "Alvin"
    assert entry["score"] == 0.93
    assert entry["source"] == "face_embedding"


# The reference index helper stays the catalog authority for read payloads.
@pytest.mark.asyncio
async def test_reference_index_is_the_catalog_authority(api_client: TestClient) -> None:
    uploaded = api_client.post(
        "/api/entities/vehicle-silver/photos",
        files={"file": ("ref.png", _png(SILVER), "image/png")},
        data={"name": "Silver Sedan", "entity_type": "vehicle"},
    )
    assert uploaded.status_code == 200, uploaded.text
    index = await build_reference_index(api_client.app)
    assert index["by_id"]["vehicle-silver"]["photo"] == "/media/entities/vehicle-silver/ref.png"
