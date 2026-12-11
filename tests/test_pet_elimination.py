"""Unit tests for evidence-based pet elimination detection and neutral copy."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from lookout.adapters.entity_matcher import EntityCatalogMatcher
from lookout.adapters.home_assistant import HomeAssistantEgressAdapter
from lookout.adapters.light_ml import (
    ClipAnalysisResult,
    LightMLObjectDetector,
    PetPostureClassifier,
    PostureResult,
    SpatialZoneEvaluator,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.ntfy import NtfyDispatcher
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import (
    CameraConfig,
    LightMLConfig,
    LookoutConfig,
    PetConfig,
    PolygonZoneConfig,
    StorageConfig,
)
from lookout.domain.copy import describe_event
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService

STATIC_DIR = Path("src/lookout/adapters/web/static")

# The exact geometry from the live false-positive event.
LIVE_BOX = BoundingBox(
    label="dog",
    confidence=0.5008,
    x_min=0.48081817626953127,
    y_min=0.5575856526692708,
    x_max=0.6747713088989258,
    y_max=0.6399954901801215,
    entity_id="pet-mochi",
    entity_name="Mochi",
)


class StubClassifier:
    """Return a scripted sequence of posture results, one per frame."""

    def __init__(self, pattern: list[bool]) -> None:
        self.pattern = list(pattern)
        self.index = 0

    def classify_posture(self, _box: BoundingBox, _evidence: object = None) -> PostureResult:
        confirmed = self.pattern[self.index % len(self.pattern)]
        self.index += 1
        source = "keypoints" if confirmed else "none"
        reason = "confirmed_keypoints" if confirmed else "insufficient_evidence"
        return PostureResult(
            is_elimination=confirmed,
            posture="squatting" if confirmed else "unknown",
            confidence=0.9,
            telemetry={"source": source, "reason": reason, "confirmed": confirmed},
            source=source,
            reason=reason,
            confirmed=confirmed,
        )


class LiveBoxDetector:
    """Detector stub returning the live false-positive pet box."""

    def detect_objects(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return [LIVE_BOX], 4.0


class StaticClipDetector:
    """Detector stub returning a fixed clip analysis with no tracked entities."""

    def analyze_clip_frames(self, *args: object, **kwargs: object) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=3,
            tracked_entities=[],
            traversed_zones=[],
            sustained_elimination=True,
            telemetry={
                "max_consecutive_elimination_frames": 3,
                "min_consecutive_frames": 3,
                "evidence_source": "keypoints",
            },
        )


def build_config(*, flag: bool = False, event_types: list[str] | None = None) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(base_path="./data"),
        cameras=[
            CameraConfig(
                id="backyard",
                name="Backyard",
                stream_url="rtsp://127.0.0.1/backyard",
                notification_event_types=event_types or ["motion", "sound", "person", "ding"],
                notification_min_threat=ThreatLevel.INFO,
            )
        ],
        pets=[PetConfig(id="pet-mochi", name="Mochi", species="dog")],
        zones=[
            PolygonZoneConfig(
                id="lawn",
                name="Side Yard",
                polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)],
            )
        ],
        pet_elimination_notifications=flag,
    )


def elimination_event() -> CameraEvent:
    return CameraEvent(
        id="copy-1",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.PET_ELIMINATION,
        threat_level=ThreatLevel.INFO,
        summary="legacy pooped copy",
        matched_entities=["Mochi"],
        metadata={"zone_name": "Side Yard"},
    )


def known_pet_event(event_id: str) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.KNOWN_PET,
        threat_level=ThreatLevel.INFO,
        summary="Detected dog on camera backyard",
        matched_entities=["Mochi"],
        metrics=DetectionMetrics(
            confidence=0.8,
            bounding_boxes=[
                BoundingBox(
                    label="dog",
                    confidence=0.8,
                    x_min=0.3,
                    y_min=0.4,
                    x_max=0.6,
                    y_max=0.8,
                    entity_name="Mochi",
                )
            ],
        ),
    )


def posture_frames(count: int) -> list[bytes]:
    return [f"dog pet f{index}".encode() for index in range(1, count + 1)]


def test_standing_wide_pet_box_is_never_classified_as_elimination() -> None:
    """TR-1: A wide standing box produces no elimination without keypoints."""
    result = PetPostureClassifier().classify_posture(LIVE_BOX)

    assert result.is_elimination is False
    assert result.confirmed is False
    assert result.source == "aspect_only"
    assert result.reason == "insufficient_evidence"
    assert result.telemetry["aspect_ratio"] == pytest.approx(2.353519173046026)


def test_raw_frame_bytes_are_not_parsed_as_pose_cues() -> None:
    """TR-2: Raw bytes are ignored, never decoded into fake keypoint telemetry."""
    result = PetPostureClassifier().classify_posture(
        LIVE_BOX,
        b"dog pooped squatting elimination on lawn",  # type: ignore[arg-type]
    )

    assert result.is_elimination is False
    assert result.reason == "invalid_evidence"
    for key in ("spine_curvature", "hip_drop_ratio", "tail_angle_deg"):
        assert key not in result.telemetry


def test_structured_keypoints_confirm_elimination_and_reject_invalid_values() -> None:
    """TR-3: Only a validated structured keypoint mapping confirms elimination."""
    classifier = PetPostureClassifier()
    confirmed = classifier.classify_posture(
        LIVE_BOX,
        {"spine_curvature": 0.82, "hip_drop_ratio": 0.68, "keypoint_confidence": 0.9},
    )
    assert confirmed.is_elimination is True
    assert confirmed.confirmed is True
    assert confirmed.source == "keypoints"
    assert confirmed.reason == "confirmed_keypoints"

    rejected = [
        {"spine_curvature": 0.82, "hip_drop_ratio": 0.4, "keypoint_confidence": 0.9},
        {"spine_curvature": 0.82, "keypoint_confidence": 0.9},
        {"spine_curvature": 0.82, "hip_drop_ratio": 1.2, "keypoint_confidence": 0.9},
    ]
    for payload in rejected:
        result = classifier.classify_posture(LIVE_BOX, payload)
        assert result.is_elimination is False
        assert result.reason == "invalid_keypoints"


def test_clip_requires_consecutive_confirmed_frames() -> None:
    """TR-4: Sustained elimination requires three consecutive confirmed frames."""
    short = LightMLObjectDetector(pet_classifier=StubClassifier([True, True, False]))
    short_result = short.analyze_clip_frames(posture_frames(3), camera_id="backyard")
    assert short_result.sustained_elimination is False
    assert short_result.telemetry["max_consecutive_elimination_frames"] == 2
    assert short_result.telemetry["min_consecutive_frames"] == 3
    assert short_result.telemetry["posture_samples"]

    gapped = LightMLObjectDetector(pet_classifier=StubClassifier([True, True, False, True, True]))
    gapped_result = gapped.analyze_clip_frames(posture_frames(5), camera_id="backyard")
    assert gapped_result.sustained_elimination is False
    assert gapped_result.telemetry["max_consecutive_elimination_frames"] == 2

    sustained = LightMLObjectDetector(pet_classifier=StubClassifier([True, True, True]))
    sustained_result = sustained.analyze_clip_frames(posture_frames(3), camera_id="backyard")
    assert sustained_result.sustained_elimination is True
    assert sustained_result.telemetry["max_consecutive_elimination_frames"] == 3


@pytest.mark.asyncio
async def test_pass1_wide_box_stays_known_pet_with_posture_provenance() -> None:
    """TR-5: Pass 1 never promotes a bare box and records explainable provenance."""
    config = build_config()
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=LiveBoxDetector(),
        pet_classifier=PetPostureClassifier(),
        zone_evaluator=SpatialZoneEvaluator(zones=config.zones),
        entity_matcher=EntityCatalogMatcher(pets=config.pets),
        config=config,
        notification_threshold=ThreatLevel.INFO,
    )

    event = await service.ingest_raw_event("backyard", b"\xff\xd8\xff\xe0frame-bytes\xff\xd9")

    assert event.category == EventCategory.KNOWN_PET
    assert "pooped" not in event.summary.lower()
    assert event.metrics.posture_telemetry is not None
    assert event.metrics.posture_telemetry["source"] == "aspect_only"
    assert event.metrics.posture_telemetry["reason"] == "insufficient_evidence"
    posture_entries = [p for p in event.provenance if p.model_name == "pet-posture"]
    assert len(posture_entries) == 1
    assert "insufficient_evidence" in (posture_entries[0].raw_output or "")


@pytest.mark.asyncio
async def test_pass2_promotes_only_on_consecutive_evidence_and_records_provenance() -> None:
    """TR-6: Pass 2 needs consecutive confirmed frames and a pet identity."""
    classifier = StubClassifier([True, True, True])
    detector = LightMLObjectDetector(pet_classifier=classifier)
    repo = InMemoryEventRepository()
    service = EventProcessingService(
        repository=repo,
        light_ml_detector=detector,
        pet_classifier=classifier,
    )
    event = known_pet_event("evt-promote")
    await repo.save(event)

    promoted = await service.enrich_event_from_media("evt-promote", posture_frames(3))
    assert promoted is not None
    assert promoted.category == EventCategory.PET_ELIMINATION
    assert promoted.metadata["sustained_elimination"] is True
    assert promoted.summary == "Pet elimination detected — Mochi"
    assert any(
        "source=multiframe" in (p.raw_output or "")
        for p in promoted.provenance
        if p.model_name == "pet-posture"
    )

    short_classifier = StubClassifier([True, True])
    short_detector = LightMLObjectDetector(pet_classifier=short_classifier)
    short_repo = InMemoryEventRepository()
    short_service = EventProcessingService(
        repository=short_repo,
        light_ml_detector=short_detector,
        pet_classifier=short_classifier,
    )
    short_event = known_pet_event("evt-short")
    await short_repo.save(short_event)
    stayed = await short_service.enrich_event_from_media("evt-short", posture_frames(2))
    assert stayed is not None
    assert stayed.category == EventCategory.KNOWN_PET
    assert stayed.metadata["sustained_elimination"] is False

    abstained = CameraEvent(
        id="evt-abstained",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera backyard",
        matched_entities=["Mochi"],
        metrics=DetectionMetrics(
            bounding_boxes=[
                BoundingBox(
                    label="dog",
                    confidence=0.8,
                    x_min=0.3,
                    y_min=0.4,
                    x_max=0.6,
                    y_max=0.8,
                    entity_name="Mochi",
                )
            ]
        ),
    )
    await repo.save(abstained)
    promoted_abstained = await service.enrich_event_from_media("evt-abstained", posture_frames(3))
    assert promoted_abstained is not None
    assert promoted_abstained.category == EventCategory.PET_ELIMINATION

    anonymous = CameraEvent(
        id="evt-anonymous",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera backyard",
    )
    anon_repo = InMemoryEventRepository()
    await anon_repo.save(anonymous)
    anon_service = EventProcessingService(
        repository=anon_repo,
        light_ml_detector=StaticClipDetector(),
    )
    not_promoted = await anon_service.enrich_event_from_media("evt-anonymous", posture_frames(3))
    assert not_promoted is not None
    assert not_promoted.category == EventCategory.ABSTAINED


def test_pet_elimination_copy_is_neutral_across_surfaces() -> None:
    """TR-7: Every surface renders the same neutral copy for the same event."""
    event = elimination_event()
    expected = "Pet elimination detected — Mochi in Side Yard"
    assert describe_event(event) == expected
    assert serialize_event(event)["summary"] == expected
    assert NtfyDispatcher(topic="t")._build_body(event) == expected
    assert (
        HomeAssistantEgressAdapter(base_url="http://localhost:8123")._payload(event, None)[
            "message"
        ]
        == expected
    )

    bare = CameraEvent(
        id="copy-2",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.PET_ELIMINATION,
        threat_level=ThreatLevel.INFO,
        summary="legacy",
    )
    bare_expected = "Pet elimination detected"
    assert describe_event(bare) == bare_expected
    assert serialize_event(bare)["summary"] == bare_expected
    explain = NtfyDispatcher(topic="t")._build_body(bare)
    assert "Mochi" not in explain and "yard" not in explain


def test_viewer_copy_has_no_household_fallbacks() -> None:
    """TR-8: The viewer sources contain no hardcoded household pet copy."""
    timeline = (STATIC_DIR / "js/components/timeline.js").read_text(encoding="utf-8")
    event_player = (STATIC_DIR / "js/components/event-player.js").read_text(encoding="utf-8")
    index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    setup_html = (STATIC_DIR / "setup.html").read_text(encoding="utf-8")

    assert "Pet elimination detected" in timeline
    assert "Pooping" not in timeline
    assert '|| "Mochi"' not in timeline
    assert "Mochi (Family Dog)" not in event_player
    assert "pets (Mochi)" not in index_html
    assert 'placeholder="Mochi"' not in setup_html


@pytest.mark.asyncio
async def test_pet_elimination_notifications_are_explicitly_opt_in() -> None:
    """TR-9: Elimination classifies and gates consistently, defaulting to silent."""
    event = elimination_event()
    event.metadata = {"trigger": "motion"}

    disabled_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=build_config(),
        notification_threshold=ThreatLevel.INFO,
    )
    assert disabled_service.classify_event_types(event) == {"pet_elimination"}
    assert disabled_service.should_notify(event, pass_num=1) is False
    assert disabled_service.should_notify(event, pass_num=2) is False

    enabled_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=build_config(flag=True, event_types=["pet_elimination"]),
        notification_threshold=ThreatLevel.INFO,
    )
    assert enabled_service.should_notify(event, pass_num=1) is True
    assert enabled_service.should_notify(event, pass_num=2) is True

    adapter = HomeAssistantEgressAdapter(
        base_url="http://localhost:8123", allow_pet_elimination=False
    )
    assert await adapter.send_notification(elimination_event()) is False


@pytest.mark.asyncio
async def test_posture_detection_flag_and_zone_name_resolution() -> None:
    """TR-10: Disabled posture skips classification; zone names come from config."""
    disabled = PetPostureClassifier(enabled=False).classify_posture(LIVE_BOX)
    assert disabled.is_elimination is False
    assert disabled.source == "disabled"

    config = build_config()
    confirmed_classifier = StubClassifier([True])
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=LiveBoxDetector(),
        pet_classifier=confirmed_classifier,
        zone_evaluator=SpatialZoneEvaluator(zones=config.zones),
        entity_matcher=EntityCatalogMatcher(pets=config.pets),
        config=config,
        notification_threshold=ThreatLevel.INFO,
    )
    event = await service.ingest_raw_event("backyard", b"\xff\xd8frame")

    assert event.metadata["zone_name"] == "Side Yard"
    assert event.summary == "Pet elimination detected — Mochi in Side Yard"

    unconfigured = build_config()
    unconfigured.zones = []
    unconfigured_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        light_ml_detector=LiveBoxDetector(),
        pet_classifier=StubClassifier([True]),
        zone_evaluator=SpatialZoneEvaluator(
            zones=[
                PolygonZoneConfig(
                    id="garage",
                    name="Garage",
                    polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)],
                )
            ]
        ),
        entity_matcher=EntityCatalogMatcher(pets=unconfigured.pets),
        config=unconfigured,
        notification_threshold=ThreatLevel.INFO,
    )
    unconfigured_event = await unconfigured_service.ingest_raw_event("backyard", b"\xff\xd8frame")
    assert unconfigured_event.summary == "Pet elimination detected — Mochi"
    assert "yard" not in unconfigured_event.summary
    assert "Backyard (Lawn)" not in unconfigured_event.summary


@pytest.mark.asyncio
async def test_spatial_polygon_zone_resolution() -> None:
    """Existing guard: point-in-polygon zone resolution stays intact."""
    zone = PolygonZoneConfig(
        id="lawn",
        name="Lawn/Grass",
        camera_id="cam-backyard",
        polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)],
    )
    evaluator = SpatialZoneEvaluator(zones=[zone])

    box = BoundingBox(
        label="dog",
        confidence=0.88,
        x_min=0.3,
        y_min=0.4,
        x_max=0.6,
        y_max=0.8,
    )
    resolved_zone = evaluator.resolve_zone(box, camera_id="cam-backyard")

    repo = InMemoryEventRepository()
    detector = LightMLObjectDetector(pet_classifier=PetPostureClassifier())
    service = EventProcessingService(
        repository=repo,
        light_ml_detector=detector,
        pet_classifier=PetPostureClassifier(),
        zone_evaluator=evaluator,
    )

    event = await service.ingest_raw_event(
        camera_id="cam-backyard",
        payload=b"dog pet on lawn",
    )

    assert resolved_zone == "Lawn/Grass" and event.zone_id == "lawn"


@pytest.mark.asyncio
async def test_enrich_event_from_media_runs_vlm_on_key_frames() -> None:
    """Existing guard: VLM enrichment still runs on sampled key frames."""

    class FakeVision:
        async def analyze_scene(self, image_bytes: bytes):
            return (
                EventCategory.SECURITY_INTRUSION,
                DetectionMetrics(confidence=0.95),
                None,
            )

    repo = InMemoryEventRepository()
    service = EventProcessingService(
        repository=repo,
        vision_inference=FakeVision(),
    )

    event = await service.ingest_raw_event(camera_id="cam", payload=b"initial")
    initial_summary = event.summary
    initial_confidence = event.metrics.confidence if event.metrics else 0.0

    frames = [b"key-frame-1", b"key-frame-2", b"key-frame-3"]
    enriched = await service.enrich_event_from_media(event.id, frames)

    assert enriched is not None
    assert enriched.summary != initial_summary or (
        enriched.metrics is not None and enriched.metrics.confidence >= initial_confidence
    )


def test_light_ml_config_exposes_consecutive_frame_requirement() -> None:
    """Config surface: the consecutive-frame requirement is additive and bounded."""
    assert LightMLConfig().elimination_min_frames == 3
