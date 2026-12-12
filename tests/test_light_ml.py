"""Unit tests for Light ML micro-footprint object detection and illumination pre-filter."""

from datetime import UTC, datetime

import pytest

from lookout.adapters.light_ml import (
    IlluminationFilter,
    LightMLObjectDetector,
    YoloOnnxDetector,
    postprocess_yolo_output,
    preprocess_image,
    resolve_model_path,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.config.schema import LightMLConfig
from lookout.domain.models import BoundingBox, DetectionMetrics, EventCategory
from lookout.domain.service import EventProcessingService
from lookout.domain.story import TimedFrame


def test_light_ml_cpu_detection_latency_under_40ms() -> None:
    """TR-13: Verify Light ML CPU detection executes in under 40ms."""
    detector = LightMLObjectDetector()
    boxes, latency_ms = detector.detect_objects(b"test frame person")
    metrics = DetectionMetrics(bounding_boxes=boxes, total_latency_ms=latency_ms)

    assert metrics.total_latency_ms < 40.0 and len(metrics.bounding_boxes) >= 1


def test_light_ml_multi_entity_tracking_boxes() -> None:
    """TR-14: Verify multi-entity concurrent object tracking."""
    detector = LightMLObjectDetector()
    boxes, _ = detector.detect_objects(b"person resident walking near car vehicle and dog pet")

    assert len(boxes) >= 3 and {"person", "vehicle", "dog"}.issubset({b.label for b in boxes})


@pytest.mark.asyncio
async def test_illumination_prefilter_rejects_glare_and_headlights() -> None:
    """TR-15: Verify illumination pre-filter rejects glare and marks event as FALSE_POSITIVE."""
    glare_filter = IlluminationFilter()
    filter_result = glare_filter.evaluate_frame(b"GLARE_SUNLIGHT_OVEREXPOSED_TEST")

    repo = InMemoryEventRepository()
    service = EventProcessingService(repository=repo, illumination_filter=glare_filter)

    event = await service.ingest_raw_event(
        camera_id="cam-backyard",
        payload=b"GLARE_SUNLIGHT_OVEREXPOSED_TEST",
    )

    assert filter_result.is_glare is True and event.category == EventCategory.FALSE_POSITIVE


def test_clip_multiframe_temporal_trajectory_and_best_frame() -> None:
    """Verify Pass 2 multi-frame clip analysis tracks zone trajectory and picks best frame."""
    from lookout.adapters.light_ml import SpatialZoneEvaluator
    from lookout.config.schema import PolygonZoneConfig

    zone_porch = PolygonZoneConfig(
        id="porch",
        name="Front Porch",
        camera_id="cam-front",
        polygon=[(0.0, 0.0), (0.5, 0.0), (0.5, 1.0), (0.0, 1.0)],
    )
    zone_lawn = PolygonZoneConfig(
        id="lawn",
        name="Backyard Lawn",
        camera_id="cam-front",
        polygon=[(0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)],
    )
    evaluator = SpatialZoneEvaluator(zones=[zone_porch, zone_lawn])
    detector = LightMLObjectDetector(zone_evaluator=evaluator)

    frame1 = b"dog pet on porch standard"
    frame2 = b"dog pet moving to lawn best hq clear keyframe"
    frame3 = b"dog pet walking on lawn"

    result = detector.analyze_clip_frames([frame1, frame2, frame3], camera_id="cam-front")

    assert result.frames_analyzed == 3
    assert result.best_frame_bytes == frame2
    assert result.best_confidence > 0.90
    assert "porch" in result.traversed_zones
    assert "lawn" in result.traversed_zones
    assert result.traversed_zones == ["porch", "lawn"]
    assert "dog" in result.tracked_entities


def _candidate_row(
    cx: float,
    cy: float,
    width: float,
    height: float,
    class_id: int,
    score: float,
    num_classes: int = 80,
) -> list[float]:
    row = [0.0] * (4 + num_classes)
    row[0], row[1], row[2], row[3] = cx, cy, width, height
    row[4 + class_id] = score
    return row


def _channel_first(rows: list[list[float]]) -> list[list[float]]:
    channels = len(rows[0])
    return [[row[index] for row in rows] for index in range(channels)]


def _frames(*rows: list[float]) -> list[list[float]]:
    return list(rows)


def test_postprocess_yolo_output_accepts_both_layouts() -> None:
    """TR-10: row-major and channel-first layouts decode to the same boxes."""
    rows = _frames(
        _candidate_row(320.0, 320.0, 100.0, 200.0, 0, 0.91),
        _candidate_row(100.0, 100.0, 50.0, 50.0, 2, 0.83),
    )
    kwargs = {
        "scale": 1.0,
        "pad_x": 0.0,
        "pad_y": 0.0,
        "original_width": 640,
        "original_height": 640,
        "confidence_threshold": 0.45,
    }
    expected = [("person", 0.91), ("vehicle", 0.83)]

    row_major = postprocess_yolo_output(rows, **kwargs)
    channel_first = postprocess_yolo_output(_channel_first(rows), **kwargs)

    assert [(b.label, b.confidence) for b in row_major] == expected
    assert [(b.label, b.confidence) for b in channel_first] == expected


def test_postprocess_yolo_output_suppresses_overlapping_boxes() -> None:
    """TR-11: per-label NMS keeps the top box and suppresses near duplicates."""
    rows = _frames(
        _candidate_row(100.0, 100.0, 100.0, 100.0, 0, 0.90),
        _candidate_row(105.0, 105.0, 100.0, 100.0, 0, 0.80),
        _candidate_row(500.0, 500.0, 50.0, 50.0, 0, 0.70),
    )
    boxes = postprocess_yolo_output(
        rows,
        scale=1.0,
        pad_x=0.0,
        pad_y=0.0,
        original_width=640,
        original_height=640,
        confidence_threshold=0.45,
    )
    assert [(b.label, b.confidence) for b in boxes] == [("person", 0.9), ("person", 0.7)]


def test_postprocess_yolo_output_unletterboxes_to_normalized_frame() -> None:
    """TR-12: detection centers are un-letterboxed into full-frame coordinates."""
    rows = _channel_first([_candidate_row(320.0, 320.0, 100.0, 200.0, 0, 0.91)])
    boxes = postprocess_yolo_output(
        rows,
        scale=0.5,
        pad_x=0.0,
        pad_y=140.0,
        original_width=1280,
        original_height=720,
        confidence_threshold=0.45,
    )
    box = boxes[0]
    assert (box.x_min, box.y_min, box.x_max, box.y_max) == pytest.approx(
        (0.421875, 0.2222222222, 0.578125, 0.7777777778), abs=1e-6
    )


def test_postprocess_yolo_output_maps_coco_classes_and_drops_unmapped() -> None:
    """TR-13: only the mapped COCO classes survive postprocessing."""
    rows = _frames(
        _candidate_row(100.0, 100.0, 50.0, 50.0, 0, 0.91),
        _candidate_row(200.0, 200.0, 50.0, 50.0, 2, 0.83),
        _candidate_row(300.0, 300.0, 50.0, 50.0, 16, 0.77),
        _candidate_row(400.0, 400.0, 50.0, 50.0, 15, 0.75),
        _candidate_row(500.0, 500.0, 50.0, 50.0, 4, 0.99),
    )
    boxes = postprocess_yolo_output(
        rows,
        scale=1.0,
        pad_x=0.0,
        pad_y=0.0,
        original_width=640,
        original_height=640,
        confidence_threshold=0.45,
    )
    assert [b.label for b in boxes] == ["person", "vehicle", "dog", "cat"]
    assert "airplane" not in [b.label for b in boxes]


# Deliberately generous wall-clock ceiling: this guards against pathological CPU cost
# (per-candidate numpy truthiness, O(n^2) decoding), not runner speed. Slow or
# CPU-throttled CI runners can be an order of magnitude slower than a dev laptop, so a
# tight budget would measure the hardware instead of the algorithm.
_CPU_BUDGET_MS = 1500.0


def test_postprocess_yolo_output_cpu_budget() -> None:
    """TR-14: 8400 candidates decode without pathological CPU cost."""
    import time

    crowded = _channel_first([_candidate_row(320.0, 320.0, 100.0, 200.0, 0, 0.91)])
    crowded = [row + [0.0] * (8400 - len(row)) for row in crowded]
    durations_ms: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        boxes = postprocess_yolo_output(
            crowded,
            scale=1.0,
            pad_x=0.0,
            pad_y=0.0,
            original_width=640,
            original_height=640,
            confidence_threshold=0.45,
        )
        durations_ms.append((time.perf_counter() - start) * 1000.0)
    best_ms = min(durations_ms)
    assert len(boxes) == 1 and boxes[0].label == "person"
    assert best_ms < _CPU_BUDGET_MS, durations_ms


def test_postprocess_yolo_output_accepts_numpy_arrays() -> None:
    """A real onnxruntime output is an ndarray; postprocessing must not use truthiness."""
    np = pytest.importorskip("numpy")

    raw = np.zeros((84, 8400), dtype=np.float32)
    raw[0, 0] = 320.0  # cx
    raw[1, 0] = 320.0  # cy
    raw[2, 0] = 100.0  # width
    raw[3, 0] = 200.0  # height
    raw[4 + 0, 0] = 0.91  # person score
    raw[4 + 2, 0] = 0.10  # car score

    boxes = postprocess_yolo_output(
        raw,
        scale=1.0,
        pad_x=0.0,
        pad_y=0.0,
        original_width=640,
        original_height=640,
        confidence_threshold=0.45,
    )

    assert len(boxes) == 1
    box = boxes[0]
    assert (box.label, box.confidence) == ("person", pytest.approx(0.91, abs=1e-6))
    assert (box.x_min, box.y_min, box.x_max, box.y_max) == pytest.approx(
        (0.421875, 0.34375, 0.578125, 0.65625), abs=1e-6
    )


def test_preprocess_image_letterboxes_and_normalizes() -> None:
    """TR-15: preprocessing letterboxes to a normalized NCHW float32 tensor."""
    np = pytest.importorskip("numpy")
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (1280, 720), (10, 20, 30)).save(buffer, format="JPEG")
    tensor, scale, pad_x, pad_y = preprocess_image(buffer.getvalue())

    assert tensor.shape == (1, 3, 640, 640)
    assert tensor.dtype == np.float32
    assert float(tensor[0, 0, 0, 0]) == pytest.approx(114 / 255, abs=1e-6)
    assert scale == pytest.approx(0.5)
    assert pad_x == 0
    assert pad_y == 140


def test_yolo_onnx_detector_reports_model_not_found(tmp_path) -> None:
    """TR-16: a missing model file reports model_not_found without importing ORT."""
    detector = YoloOnnxDetector(model_path=str(tmp_path / "missing.onnx"))
    assert detector.available is False
    assert detector.unavailable_reason == "model_not_found"
    assert detector.active_provider is None


def test_resolve_model_path_prefers_model_dir_env(tmp_path, monkeypatch) -> None:
    """TR-17: LOOKOUT_MODEL_DIR takes priority when resolving relative paths."""
    monkeypatch.setenv("LOOKOUT_MODEL_DIR", str(tmp_path))
    (tmp_path / "yolov8n.onnx").write_bytes(b"")
    assert resolve_model_path("models/yolov8n.onnx") == tmp_path / "yolov8n.onnx"


def test_light_ml_detector_skips_detection_when_disabled() -> None:
    """TR-20: a disabled config short-circuits the stage-1 detector."""
    detector = LightMLObjectDetector(config=LightMLConfig(enabled=False))
    assert detector.detect_objects(b"person walking") == ([], 0.0)


def test_yolo_onnx_detector_detects_person_with_real_model() -> None:
    """TR-21: a provisioned model detects a person in a real snapshot."""
    pytest.importorskip("onnxruntime")
    pytest.importorskip("numpy")
    import os
    from pathlib import Path

    model = Path(os.environ.get("LOOKOUT_ONNX_MODEL", "models/yolov8n.onnx"))
    if not model.is_absolute() and not model.exists():
        model = resolve_model_path(str(model))
    if not model.exists():
        pytest.skip("no ONNX model provisioned")

    image_env = os.environ.get("LOOKOUT_ONNX_TEST_IMAGE")
    if not image_env:
        pytest.skip("LOOKOUT_ONNX_TEST_IMAGE not set")
    image = Path(image_env)
    if not image.exists():
        pytest.skip(f"no ONNX test image at {image}")

    detector = YoloOnnxDetector(model_path=str(model))
    assert detector.available, detector.unavailable_reason
    boxes, latency_ms = detector.detect(image.read_bytes())
    assert any(b.label == "person" and b.confidence >= 0.45 for b in boxes)
    assert latency_ms > 0.0


def test_timed_frames_use_matcher_names_without_singleton_fallback() -> None:
    """TR-17 (AC3): the timed path forwards per-box matcher names only."""
    calls: list[dict[str, object]] = []

    class StubOnnx:
        available = True
        unavailable_reason = None

        def detect(self, frame: bytes) -> tuple[list[BoundingBox], float]:
            return (
                [
                    BoundingBox("vehicle", 0.9, 0.1, 0.3, 0.3, 0.6),
                    BoundingBox("vehicle", 0.8, 0.6, 0.3, 0.8, 0.6),
                ],
                1.0,
            )

    class StubMatcher:
        def match_entities_for_boxes(
            self, boxes: list[BoundingBox], frame_bytes: bytes | None = None, **kwargs: object
        ) -> tuple[list[BoundingBox], list[str], None, None, str]:
            calls.append(kwargs)
            annotated = [
                BoundingBox(
                    box.label,
                    box.confidence,
                    box.x_min,
                    box.y_min,
                    box.x_max,
                    box.y_max,
                    entity_name="Blue Honda" if index == 0 else None,
                )
                for index, box in enumerate(boxes)
            ]
            return annotated, ["Blue Honda"], None, None, "vehicle-1"

    detector = LightMLObjectDetector(onnx=StubOnnx(), entity_matcher=StubMatcher())
    result = detector.analyze_timed_frames(
        [TimedFrame(datetime(2026, 1, 1, tzinfo=UTC), b"jpeg-bytes")]
    )

    assert [observation.entity for observation in result.observations] == [
        "Blue Honda",
        "vehicle",
    ]
    assert calls and calls[0].get("allow_singleton_match") is False
