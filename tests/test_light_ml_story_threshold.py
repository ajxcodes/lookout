"""Regressions for issue #318: story detector floor vs story floor mismatch."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from lookout.adapters.light_ml import ClipAnalysisResult, LightMLObjectDetector
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.story import FrameObservation, TimedFrame


def _timed_frames(count: int = 10) -> list[TimedFrame]:
    anchor = datetime(2026, 1, 1, 4, 46, tzinfo=UTC)
    return [TimedFrame(at=anchor + timedelta(seconds=i), data=b"f") for i in range(count)]


class _StubOnnx:
    available = True
    unavailable_reason = None
    active_provider = "CPUExecutionProvider"

    def __init__(self, confidence: float = 0.409, label: str = "vehicle"):
        self.confidence = confidence
        self.label = label

    def detect(self, frame, *, confidence_threshold=None):
        from lookout.domain.models import BoundingBox

        thr = 0.45 if confidence_threshold is None else confidence_threshold
        boxes = (
            [BoundingBox(self.label, self.confidence, 0.1, 0.2, 0.8, 0.9)]
            if thr <= self.confidence
            else []
        )
        return boxes, 1.0


def test_default_config_detector_above_story_floor_warns_but_loads(caplog) -> None:
    """TR-1: default 0.45>0.35 mismatch warns but config still loads (AC2)."""
    with caplog.at_level(logging.WARNING, logger="lookout.config.schema"):
        cfg = LookoutConfig()

    assert cfg.light_ml.confidence_threshold == 0.45
    assert cfg.story.min_track_confidence == 0.35
    messages = [r.message for r in caplog.records]
    assert any(
        "light_ml.confidence_threshold" in m and "story.min_track_confidence" in m for m in messages
    )


def test_camera_light_ml_confidence_override_accepts_and_warns_when_above_story_floor(
    caplog,
) -> None:
    """TR-2: per-camera override accepted; warns only when above story floor."""
    camera_low = CameraConfig(
        id="cam1",
        name="Cam",
        stream_url="rtsp://127.0.0.1/cam1",
        light_ml_confidence_threshold=0.30,
    )
    assert camera_low.light_ml_confidence_threshold == 0.30

    with caplog.at_level(logging.WARNING, logger="lookout.config.schema"):
        LookoutConfig(
            cameras=[
                CameraConfig(
                    id="cam_hi",
                    name="Hi",
                    stream_url="rtsp://127.0.0.1/hi",
                    light_ml_confidence_threshold=0.50,
                )
            ],
            story={"min_track_confidence": 0.35},
        )
    hi_msgs = [r.message for r in caplog.records]
    assert any("cam_hi" in m and "light_ml_confidence_threshold" in m for m in hi_msgs)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lookout.config.schema"):
        LookoutConfig(
            cameras=[
                CameraConfig(
                    id="cam_ok",
                    name="Ok",
                    stream_url="rtsp://127.0.0.1/ok",
                    light_ml_confidence_threshold=0.30,
                )
            ],
            story={"min_track_confidence": 0.35},
        )
    ok_msgs = [r.message for r in caplog.records]
    assert not any("cam_ok" in m and "light_ml_confidence_threshold" in m for m in ok_msgs)


def test_analyze_timed_frames_uses_confidence_threshold_override_for_low_contrast_box() -> None:
    """TR-3: per-call threshold admits 0.409 at 0.35 but not at 0.45."""
    det = LightMLObjectDetector(onnx=_StubOnnx(confidence=0.409))
    frame = TimedFrame(datetime(2026, 1, 1, tzinfo=UTC), b"f")

    hi = det.analyze_timed_frames([frame], confidence_threshold=0.45)
    lo = det.analyze_timed_frames([frame], confidence_threshold=0.35)

    assert len(hi.observations) == 0
    assert len(lo.observations) == 1
    assert lo.observations[0].label == "vehicle"
    assert round(lo.observations[0].confidence, 3) == 0.409


def test_pass2_story_path_admits_night_low_contrast_observation_below_global_detector_floor() -> (
    None
):
    """TR-4: Pass 2 admits 0.409 vehicle at effective story floor (AC1)."""

    class NightIRDetector:
        posture_min_frames = 3

        def analyze_timed_frames(self, frames, *, confidence_threshold=None, **_kw):
            thr = 0.45 if confidence_threshold is None else confidence_threshold
            obs = (
                []
                if thr > 0.409
                else [
                    FrameObservation(
                        at=frames[0].at,
                        entity="vehicle",
                        label="vehicle",
                        confidence=0.409,
                        bbox=(0.1, 0.2, 0.8, 0.9),
                    )
                ]
            )
            return ClipAnalysisResult(
                frames_analyzed=len(frames),
                tracked_entities=[o.entity for o in obs],
                traversed_zones=[],
                sustained_elimination=False,
                best_confidence=0.409 if obs else 0.0,
                telemetry={"frames_analyzed": len(frames)},
                observations=obs,
                backend="onnx",
            )

    async def main():
        config = LookoutConfig(
            cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://127.0.0.1/cam1")]
        )
        repo = InMemoryEventRepository()
        app = create_app(config=config, repository=repo)
        app.state.event_service.light_ml_detector = NightIRDetector()
        app.state.event_service.vision_inference = None
        anchor = datetime(2026, 1, 1, 4, 46, tzinfo=UTC)
        event = CameraEvent(
            id="evt-night",
            camera_id="cam1",
            timestamp=anchor,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Motion detected on camera cam1",
        )
        event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in range(10)]
        event.metadata["clip_frame_times"] = [
            (anchor + timedelta(seconds=i)).isoformat() for i in range(-4, 6)
        ]
        await repo.save(event)
        await app.state.on_clip_ready(event)
        stored = await repo.get_by_id(event.id)
        assert stored is not None
        p2 = stored.metadata.get("pass2", {})
        assert p2.get("analyzed") is True
        assert p2.get("skip_reason") is None
        boxes = (stored.metrics.bounding_boxes if stored.metrics else []) or []
        assert len(boxes) >= 1

    asyncio.run(main())


def test_pass2_story_path_keeps_empty_scene_when_no_object_at_effective_floor() -> None:
    """TR-5: no-object fixture stays empty at effective floor (AC3)."""

    class EmptyDetector:
        posture_min_frames = 3

        def analyze_timed_frames(self, frames, *, confidence_threshold=None, **_kw):
            return ClipAnalysisResult(
                frames_analyzed=len(frames),
                tracked_entities=[],
                traversed_zones=[],
                sustained_elimination=False,
                telemetry={"frames_analyzed": len(frames)},
                observations=[],
                backend="onnx",
            )

    async def main():
        config = LookoutConfig(
            cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://127.0.0.1/cam1")]
        )
        repo = InMemoryEventRepository()
        app = create_app(config=config, repository=repo)
        app.state.event_service.light_ml_detector = EmptyDetector()
        app.state.event_service.vision_inference = None
        anchor = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        event = CameraEvent(
            id="evt-empty",
            camera_id="cam1",
            timestamp=anchor,
            category=EventCategory.FALSE_POSITIVE,
            threat_level=ThreatLevel.INFO,
            summary="False positive",
        )
        event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in range(10)]
        event.metadata["clip_frame_times"] = [
            (anchor + timedelta(seconds=i)).isoformat() for i in range(-4, 6)
        ]
        await repo.save(event)
        await app.state.on_clip_ready(event)
        stored = await repo.get_by_id(event.id)
        assert stored is not None
        p2 = stored.metadata.get("pass2", {})
        assert p2.get("analyzed") is False
        assert p2.get("skip_reason") == "empty_scene"
        assert stored.category == EventCategory.FALSE_POSITIVE

    asyncio.run(main())


def test_story_candidate_min_detections_still_controls_single_frame_noise() -> None:
    """TR-6: min_detections gate still blocks single low-confidence frame."""

    class SingleFrameDetector:
        posture_min_frames = 3

        def analyze_timed_frames(self, frames, *, confidence_threshold=None, **_kw):
            thr = 0.45 if confidence_threshold is None else confidence_threshold
            obs = (
                []
                if thr > 0.409
                else [
                    FrameObservation(
                        at=frames[0].at,
                        entity="vehicle",
                        label="vehicle",
                        confidence=0.409,
                        bbox=(0.1, 0.2, 0.8, 0.9),
                    )
                ]
            )
            return ClipAnalysisResult(
                frames_analyzed=len(frames),
                tracked_entities=[o.entity for o in obs],
                traversed_zones=[],
                sustained_elimination=False,
                best_confidence=0.409 if obs else 0.0,
                telemetry={"frames_analyzed": len(frames)},
                observations=obs,
                backend="onnx",
            )

    async def main():
        config = LookoutConfig(
            cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://127.0.0.1/cam1")],
            story={"candidate_min_detections": 2, "min_track_confidence": 0.35},
        )
        repo = InMemoryEventRepository()
        app = create_app(config=config, repository=repo)
        app.state.event_service.light_ml_detector = SingleFrameDetector()
        app.state.event_service.vision_inference = None
        anchor = datetime(2026, 1, 1, 4, 46, tzinfo=UTC)
        event = CameraEvent(
            id="evt-noise",
            camera_id="cam1",
            timestamp=anchor,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Motion detected on camera cam1",
        )
        event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in range(10)]
        event.metadata["clip_frame_times"] = [
            (anchor + timedelta(seconds=i)).isoformat() for i in range(-4, 6)
        ]
        await repo.save(event)
        await app.state.on_clip_ready(event)
        stored = await repo.get_by_id(event.id)
        assert stored is not None
        p2 = stored.metadata.get("pass2", {})
        assert p2.get("analyzed") is False
        assert p2.get("skip_reason") == "below_candidate_threshold"

    asyncio.run(main())


def test_story_detector_confidence_threshold_preserves_explicit_zero() -> None:
    """Regression: explicit 0.0 must not be replaced by falsy-default fallback."""
    from lookout.domain.service import EventProcessingService

    config = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam0",
                name="Zero",
                stream_url="rtsp://127.0.0.1/zero",
                light_ml_confidence_threshold=0.0,
            )
        ],
        light_ml={"confidence_threshold": 0.0},
        story={"min_track_confidence": 0.0},
    )
    svc = EventProcessingService(repository=InMemoryEventRepository(), config=config)

    # Per-camera override 0.0 must be preserved (not treated as missing).
    assert svc._story_detector_confidence_threshold("cam0") == 0.0
    # Unknown camera falls back to global detector floor 0.0, clamped by story floor 0.0.
    assert svc._story_detector_confidence_threshold("missing") == 0.0


def test_pass2_threshold_resolution_preserves_explicit_zero() -> None:
    """Regression: Pass 2 wiring must not coerce explicit 0.0 to defaults."""
    seen: list[float | None] = []

    class ZeroDetector:
        posture_min_frames = 3

        def analyze_timed_frames(self, frames, *, confidence_threshold=None, **_kw):
            seen.append(confidence_threshold)
            return ClipAnalysisResult(
                frames_analyzed=len(frames),
                tracked_entities=[],
                traversed_zones=[],
                sustained_elimination=False,
                telemetry={"frames_analyzed": len(frames)},
                observations=[],
                backend="onnx",
            )

    async def main():
        config = LookoutConfig(
            cameras=[
                CameraConfig(
                    id="cam0",
                    name="Zero",
                    stream_url="rtsp://127.0.0.1/zero",
                    light_ml_confidence_threshold=0.0,
                )
            ],
            light_ml={"confidence_threshold": 0.0},
            story={"min_track_confidence": 0.0},
        )
        repo = InMemoryEventRepository()
        app = create_app(config=config, repository=repo)
        app.state.event_service.light_ml_detector = ZeroDetector()
        app.state.event_service.vision_inference = None
        anchor = datetime(2026, 1, 1, 4, 46, tzinfo=UTC)
        event = CameraEvent(
            id="evt-zero",
            camera_id="cam0",
            timestamp=anchor,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Motion detected on camera cam0",
        )
        event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in range(10)]
        event.metadata["clip_frame_times"] = [
            (anchor + timedelta(seconds=i)).isoformat() for i in range(-4, 6)
        ]
        await repo.save(event)
        await app.state.on_clip_ready(event)
        assert seen
        assert all(v == 0.0 for v in seen)

    asyncio.run(main())
