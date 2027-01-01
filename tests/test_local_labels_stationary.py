"""Tests for finer COCO sub-labels and parked/stationary object suppression (#342)."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from lookout.adapters.ai_cascade import LocalEdgeVisionProvider
from lookout.adapters.light_ml import (
    DetectionOutcome,
    LightMLObjectDetector,
    YoloOnnxDetector,
    motion_overlap_for_box,
    postprocess_yolo_output,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.config.loader import load_config
from lookout.config.schema import CameraConfig, LightMLConfig, LookoutConfig, StoryConfig
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.object_labels import label_category
from lookout.domain.service import EventProcessingService
from lookout.domain.stationary import assess_stationary
from lookout.domain.story import (
    FrameObservation,
    Story,
    TimedFrame,
    build_timeline,
    build_tracks,
    decide_correction,
    summarize_story,
)

ANCHOR = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _row(class_id: int, cx: float, cy: float, score: float) -> list[float]:
    values = [0.0] * 84
    values[0] = cx
    values[1] = cy
    values[2] = 50.0
    values[3] = 50.0
    values[4 + class_id] = score
    return values


def _box(label: str, confidence: float = 0.9) -> BoundingBox:
    return BoundingBox(
        label=label, confidence=confidence, x_min=0.2, y_min=0.2, x_max=0.5, y_max=0.6
    )


def _samples(count: int) -> list[datetime]:
    return [ANCHOR + timedelta(seconds=index) for index in range(count)]


def _stationary_car_observations(
    samples: list[datetime], indices: tuple[int, ...], *, confidence: float = 0.9
) -> list[FrameObservation]:
    return [
        FrameObservation(
            samples[index],
            "vehicle-1",
            "car",
            confidence,
            (0.49, 0.11, 0.60, 0.31),
        )
        for index in indices
    ]


def _camera_config(camera_id: str = "cam1", **kwargs: object) -> CameraConfig:
    return CameraConfig(
        id=camera_id,
        name="Cam",
        stream_url=f"rtsp://camera.local/{camera_id}",
        **kwargs,
    )


class _StubDetector:
    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect_outcome(self, frame_bytes: bytes) -> DetectionOutcome:
        return DetectionOutcome(list(self.boxes), 1.0, "onnx")


class _SingleBoxDetector:
    def __init__(self, box: BoundingBox) -> None:
        self.box = box

    def detect_objects(
        self, frame_bytes: bytes, **_kwargs: object
    ) -> tuple[list[BoundingBox], float]:
        return [self.box], 1.0


class _StubVision:
    def __init__(self, category: EventCategory) -> None:
        self.category = category

    async def analyze_scene(
        self, image_bytes: bytes
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        return (
            self.category,
            DetectionMetrics(confidence=0.9),
            InferenceProvenance(
                provider="stub",
                model_name="stub",
                latency_ms=0.0,
                confidence=0.9,
            ),
        )


# TR-2
def test_postprocess_preserves_coco_sublabels_and_canonical_categories() -> None:
    expected = {
        2: "car",
        7: "truck",
        15: "cat",
        16: "dog",
        14: "bird",
        24: "backpack",
        28: "suitcase",
    }
    rows = [
        _row(class_id, 60.0 + index * 70.0, 320.0, 0.90 - index * 0.01)
        for index, class_id in enumerate(expected)
    ]
    boxes = postprocess_yolo_output(
        rows,
        scale=1.0,
        pad_x=0.0,
        pad_y=0.0,
        original_width=640,
        original_height=640,
        confidence_threshold=0.45,
    )
    assert set(expected.values()) <= {box.label for box in boxes}
    assert label_category("car") == EventCategory.VEHICLE
    assert label_category("truck") == EventCategory.VEHICLE
    assert label_category("dog") == EventCategory.KNOWN_PET
    assert label_category("cat") == EventCategory.KNOWN_PET
    assert label_category("bird") == EventCategory.ANIMAL_WILDLIFE
    assert label_category("backpack") == EventCategory.PACKAGE_EVENT
    assert label_category("suitcase") == EventCategory.PACKAGE_EVENT


# TR-3
@pytest.mark.asyncio
async def test_local_edge_provider_maps_sublabels_to_canonical_categories() -> None:
    cases = [
        ("car", EventCategory.VEHICLE),
        ("truck", EventCategory.VEHICLE),
        ("dog", EventCategory.KNOWN_PET),
        ("cat", EventCategory.KNOWN_PET),
        ("bird", EventCategory.ANIMAL_WILDLIFE),
        ("backpack", EventCategory.PACKAGE_EVENT),
        ("suitcase", EventCategory.PACKAGE_EVENT),
    ]
    for label, expected_category in cases:
        box = _box(label)
        provider = LocalEdgeVisionProvider(detector=_StubDetector([box]))
        category, metrics, _provenance = await provider.analyze(b"frame")
        assert category == expected_category
        assert [box.label for box in metrics.bounding_boxes] == [label]

    mixed = [_box("person", 0.80), _box("car", 0.95)]
    provider = LocalEdgeVisionProvider(detector=_StubDetector(mixed))
    category, metrics, _provenance = await provider.analyze(b"frame")
    assert category == EventCategory.UNKNOWN_VISITOR
    assert {box.label for box in metrics.bounding_boxes} == {"person", "car"}


# TR-4
@pytest.mark.asyncio
async def test_story_and_event_copy_preserve_sublabels() -> None:
    cases = [
        ("car", EventCategory.VEHICLE, "unknown vehicle (car)", EventCategory.VEHICLE),
        ("dog", EventCategory.KNOWN_PET, "unknown pet (dog)", EventCategory.KNOWN_PET),
        ("bird", EventCategory.ANIMAL_WILDLIFE, "Detected bird", EventCategory.ANIMAL_WILDLIFE),
        (
            "backpack",
            EventCategory.PACKAGE_EVENT,
            "Detected backpack",
            EventCategory.PACKAGE_EVENT,
        ),
    ]
    for label, vision_category, expected_text, expected_category in cases:
        service = EventProcessingService(
            repository=InMemoryEventRepository(),
            light_ml_detector=_SingleBoxDetector(_box(label)),
            vision_inference=_StubVision(vision_category),
        )
        event = await service.classify_raw_event("cam1", {"image": b"frame"})
        assert event.category == expected_category
        if expected_text.startswith("Detected "):
            assert event.summary == f"{expected_text} on camera cam1"
        else:
            assert f"{expected_text}" in event.summary

    times = _samples(3)
    tracks = build_tracks(
        [
            FrameObservation(moment, "vehicle-1", "car", 0.9, (0.5, 0.2, 0.9, 0.7))
            for moment in times
        ]
        + [FrameObservation(moment, "pet-1", "dog", 0.8, (0.1, 0.2, 0.3, 0.7)) for moment in times]
    )
    summary = summarize_story((), tracks)
    assert "A vehicle (car)" in summary
    assert "A pet (dog)" in summary

    generic_tracks = build_tracks(
        [
            FrameObservation(moment, "vehicle-2", "vehicle", 0.8, (0.6, 0.2, 0.8, 0.7))
            for moment in times
        ]
    )
    assert summarize_story((), generic_tracks) == "A vehicle was tracked for 2 s."


# TR-5
def test_parked_vehicle_tagged_and_timeline_suppresses_enter_leave() -> None:
    samples = _samples(12)
    observations = _stationary_car_observations(samples, (2, 4, 6, 8))
    tracks = build_tracks(observations)
    assert len(tracks) == 1
    track = tracks[0]
    assert track.stationary is True
    assert track.parked is True

    suppressed = build_timeline(
        tracks,
        anchor=samples[0],
        window_start=samples[0],
        window_end=samples[-1],
        sample_times=samples,
        suppress_stationary=True,
    )
    unsuppressed = build_timeline(
        tracks,
        anchor=samples[0],
        window_start=samples[0],
        window_end=samples[-1],
        sample_times=samples,
        suppress_stationary=False,
    )
    assert [action.action for action in suppressed] == []
    assert {"enters", "leaves"} <= {action.action for action in unsuppressed}

    story = Story(
        summary=summarize_story(suppressed, tracks),
        timeline=suppressed,
        tracks=tuple(tracks),
        window=None,
        backend="onnx",
        frames_analyzed=len(samples),
    )
    payload = story.to_dict()
    assert payload["tracks"][0]["stationary"] is True
    assert payload["tracks"][0]["parked"] is True


# TR-6
@pytest.mark.asyncio
async def test_parked_vehicle_skips_correction_and_suppresses_alert() -> None:
    samples = _samples(4)
    observations = _stationary_car_observations(samples, (0, 1, 2, 3))
    tracks = build_tracks(observations)
    assert tracks[0].parked is True

    correction_on = decide_correction(
        "false_positive",
        observations,
        tracks,
        [],
        posture_min_frames=3,
        sustained_elimination=False,
        suppress_stationary=True,
    )
    correction_off = decide_correction(
        "false_positive",
        observations,
        tracks,
        [],
        posture_min_frames=3,
        sustained_elimination=False,
        suppress_stationary=False,
    )
    assert correction_on is None
    assert correction_off is not None
    assert correction_off.category == "vehicle"
    assert (
        correction_off.summary == "Vehicle activity (car) confirmed by sustained object detection"
    )

    service_on = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=LookoutConfig(cameras=[_camera_config()]),
    )
    service_off = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=LookoutConfig(cameras=[_camera_config(suppress_stationary_objects=False)]),
    )
    event = CameraEvent(
        id="parked-event",
        camera_id="cam1",
        timestamp=ANCHOR,
        category=EventCategory.VEHICLE,
        threat_level=ThreatLevel.LOW,
        summary="A vehicle (car) was tracked for 6 s.",
    )
    event.metadata = {"stationary_vehicle": True, "motion_state": "parked"}
    assert service_on.should_notify(event, pass_num=2) is False
    assert service_off.should_notify(event, pass_num=2) is True


# TR-7
def test_confidence_flicker_around_story_floor_on_parked_car_produces_no_actions_or_alert() -> None:
    samples = _samples(12)
    observations = [
        FrameObservation(
            samples[index],
            "vehicle-1",
            "car",
            0.36 if index % 2 == 1 else 0.34,
            (0.49, 0.11, 0.60, 0.31),
        )
        for index in range(12)
    ]
    tracks = build_tracks(observations)
    assert len(tracks) == 1
    track = tracks[0]
    assert track.frame_count == 6
    assert track.stationary is True
    assert track.parked is True

    actions = build_timeline(
        tracks,
        anchor=samples[0],
        window_start=samples[0],
        window_end=samples[-1],
        sample_times=samples,
    )
    assert "enters" not in [action.action for action in actions]
    assert "leaves" not in [action.action for action in actions]

    correction = decide_correction(
        "false_positive",
        observations,
        tracks,
        [],
        posture_min_frames=3,
        sustained_elimination=False,
    )
    assert correction is None

    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=LookoutConfig(cameras=[_camera_config()]),
    )
    for event_id in ("flicker-1", "flicker-2"):
        event = CameraEvent(
            id=event_id,
            camera_id="cam1",
            timestamp=ANCHOR,
            category=EventCategory.VEHICLE,
            threat_level=ThreatLevel.LOW,
            summary=summarize_story(actions, tracks),
        )
        event.metadata = {"stationary_vehicle": True, "motion_state": "parked"}
        assert service.should_notify(event, pass_num=2) is False
        assert "entered" not in event.summary.lower()
        assert "left" not in event.summary.lower()


# TR-8
def test_analyze_timed_frames_caps_tiling_to_single_frame() -> None:
    class _CountingSession:
        def __init__(self) -> None:
            self.calls = 0

        def get_inputs(self) -> list[object]:
            class _Input:
                name = "images"
                shape = [1, 3, 640, 640]

            return [_Input()]

        def run(self, _outputs: object, _feeds: object) -> list[np.ndarray]:
            self.calls += 1
            return [np.zeros((1, 84, 1), dtype=np.float32)]

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 90, 100)).save(buffer, format="JPEG")
    image = buffer.getvalue()
    frames = [TimedFrame(ANCHOR + timedelta(seconds=index), image) for index in range(12)]

    multi_session = _CountingSession()
    multi = LightMLObjectDetector(
        config=LightMLConfig(tile_inference=True, tile_full_frame=True),
        onnx=YoloOnnxDetector(session=multi_session, confidence_threshold=0.45),
    )
    multi_result = multi.analyze_timed_frames(frames)
    assert multi_session.calls == 12
    assert multi_result.telemetry.get("tiled_frames") == 0
    assert multi_result.telemetry.get("tiling_applied") is False

    single_session = _CountingSession()
    single = LightMLObjectDetector(
        config=LightMLConfig(tile_inference=True, tile_full_frame=True),
        onnx=YoloOnnxDetector(session=single_session, confidence_threshold=0.45),
    )
    single_result = single.analyze_timed_frames(frames[:1])
    assert single_session.calls == 5
    assert single_result.telemetry.get("tiled_frames") == 1
    assert single_result.telemetry.get("tiling_applied") is True


# TR-9
def test_motion_overlap_marks_changed_region_only_and_feeds_stationary_assessment() -> None:
    def _png(image: Image.Image) -> bytes:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()

    previous_image = Image.new("RGB", (64, 64), (0, 0, 0))
    current_image = Image.new("RGB", (64, 64), (0, 0, 0))
    ImageDraw.Draw(current_image).rectangle([0, 0, 23, 63], fill=(255, 255, 255))
    previous = _png(previous_image)
    current = _png(current_image)

    changed_box = BoundingBox("car", 0.9, 0.0, 0.0, 0.5, 1.0)
    unchanged_box = BoundingBox("car", 0.9, 0.5, 0.0, 1.0, 1.0)
    assert motion_overlap_for_box(previous, current, changed_box) is not None
    assert motion_overlap_for_box(previous, current, changed_box) > 0.5
    assert motion_overlap_for_box(previous, current, unchanged_box) == 0.0
    assert motion_overlap_for_box(None, current, changed_box) is None

    samples = _samples(4)
    quiet = [
        FrameObservation(
            samples[index],
            "vehicle-1",
            "car",
            0.9,
            (0.49, 0.11, 0.60, 0.31),
            motion_overlap=0.01,
        )
        for index in range(4)
    ]
    quiet_assessment = assess_stationary(quiet, "car")
    assert quiet_assessment.stationary is True
    assert quiet_assessment.parked is True

    busy = [
        FrameObservation(
            samples[index],
            "vehicle-1",
            "car",
            0.9,
            (0.49, 0.11, 0.60, 0.31),
            motion_overlap=0.2,
        )
        for index in range(4)
    ]
    busy_assessment = assess_stationary(busy, "car")
    assert busy_assessment.stationary is False
    assert busy_assessment.parked is False
    assert busy_assessment.reason == "motion_overlap_exceeded"


# TR-10
def test_stationary_suppression_config_default_and_camera_override() -> None:
    assert StoryConfig().suppress_stationary_objects is True
    inherit_cam = _camera_config(suppress_stationary_objects=None)
    off_cam = _camera_config(camera_id="cam2", suppress_stationary_objects=False)
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        config=LookoutConfig(cameras=[inherit_cam, off_cam]),
    )
    assert service._stationary_suppression_enabled("cam1") is True
    assert service._stationary_suppression_enabled("cam2") is False

    example = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert example.story.suppress_stationary_objects is True
