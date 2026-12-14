"""Unit tests for Light ML micro-footprint object detection and illumination pre-filter."""

import io
from datetime import UTC, datetime

import numpy as np
import pytest
from PIL import Image, ImageDraw

from lookout.adapters.light_ml import (
    IlluminationFilter,
    LightMLObjectDetector,
    YoloOnnxDetector,
    generate_tiles,
    map_tile_box_to_frame,
    merge_nms_boxes,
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


class _FakeYoloSession:
    def __init__(self, outputs: list[np.ndarray] | None = None):
        self._outputs = outputs or [np.zeros((1, 84, 1), dtype=np.float32)]
        self.calls = 0
        self.last_feed_shapes: list[tuple[int, ...]] = []

    def get_inputs(self):
        class _I:
            name = "images"
            shape = [1, 3, 640, 640]

        return [_I()]

    def run(self, _output_names, feeds):
        self.calls += 1
        tensor = next(iter(feeds.values()))
        self.last_feed_shapes.append(tuple(int(x) for x in tensor.shape))
        if self.calls <= len(self._outputs):
            return [self._outputs[self.calls - 1]]
        return [self._outputs[-1]]


def _make_person_frame(width: int = 1920, height: int = 1080) -> bytes:
    img = Image.new("RGB", (width, height), (30, 60, 30))
    draw = ImageDraw.Draw(img)
    # Small distant person-like rectangle (~35x70px) at (980,700)-(1015,770).
    draw.rectangle([980, 700, 1015, 770], fill=(220, 180, 140))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class _SmallPersonOnlySession:
    """Emits a person detection only when the crop shows enough person pixels."""

    def __init__(self):
        self.calls = 0

    def get_inputs(self):
        class _I:
            name = "images"
            shape = [1, 3, 640, 640]

        return [_I()]

    def run(self, _output_names, feeds):
        self.calls += 1
        tensor = next(iter(feeds.values()))
        arr = tensor[0]
        mask = (arr[0] > 0.7) & (arr[1] > 0.5) & (arr[2] < 0.7)
        person_pixels = int(mask.sum())
        # Full-frame 640 letterbox of a 35x70 person on 1920x1080 yields ~276 pixels (<450).
        # A 2x2 tile makes the same person larger in the 640 input (>450).
        if person_pixels < 450:
            return [np.zeros((1, 84, 1), dtype=np.float32)]
        ys, xs = np.where(mask)
        x0, x1 = float(xs.min()), float(xs.max())
        y0, y1 = float(ys.min()), float(ys.max())
        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        w = max(1.0, (x1 - x0))
        h = max(1.0, (y1 - y0))
        out = np.zeros((1, 84, 1), dtype=np.float32)
        out[0, 0, 0] = cx
        out[0, 1, 0] = cy
        out[0, 2, 0] = w
        out[0, 3, 0] = h
        out[0, 4, 0] = 0.55  # person class score
        return [out]


def test_generate_tiles_covers_frame_with_bounded_overlap() -> None:
    tiles = generate_tiles(1920, 1080, grid=2, overlap=0.2)
    assert len(tiles) == 4
    assert len(tiles) <= 2 * 2
    # every tile lies within frame
    for t in tiles:
        assert 0 <= t.x0 < t.x1 <= 1920
        assert 0 <= t.y0 < t.y1 <= 1080
    # union covers full frame
    assert min(t.x0 for t in tiles) == 0
    assert min(t.y0 for t in tiles) == 0
    assert max(t.x1 for t in tiles) == 1920
    assert max(t.y1 for t in tiles) == 1080
    # adjacent tiles overlap (2x2 => horizontal and vertical neighbors share area)
    # top row: tile 0 and 1
    assert tiles[0].x1 > tiles[1].x0
    assert tiles[0].y1 > tiles[2].y0


def test_map_tile_box_to_frame_preserves_full_frame_coordinates() -> None:
    # Right/bottom tile of a 1920x1080 2x2 split with 0.2 overlap.
    tiles = generate_tiles(1920, 1080, grid=2, overlap=0.2)
    # row-major: [top-left, top-right, bottom-left, bottom-right]
    tile = tiles[3]
    assert tile.x0 > 0 and tile.y0 > 0
    # A box centered in the tile maps to the tile center in full-frame normalized coords.
    box = BoundingBox(
        label="person", confidence=0.9, x_min=0.25, y_min=0.25, x_max=0.75, y_max=0.75
    )
    mapped = map_tile_box_to_frame(box, tile, 1920, 1080)
    tile_w = tile.x1 - tile.x0
    tile_h = tile.y1 - tile.y0
    expected_x_min = (tile.x0 + 0.25 * tile_w) / 1920
    expected_y_min = (tile.y0 + 0.25 * tile_h) / 1080
    expected_x_max = (tile.x0 + 0.75 * tile_w) / 1920
    expected_y_max = (tile.y0 + 0.75 * tile_h) / 1080
    assert mapped.x_min == pytest.approx(expected_x_min, abs=1e-6)
    assert mapped.y_min == pytest.approx(expected_y_min, abs=1e-6)
    assert mapped.x_max == pytest.approx(expected_x_max, abs=1e-6)
    assert mapped.y_max == pytest.approx(expected_y_max, abs=1e-6)
    assert 0.0 <= mapped.x_min <= mapped.x_max <= 1.0
    assert 0.0 <= mapped.y_min <= mapped.y_max <= 1.0
    # clamp: out-of-range tile-normalized box clamps to [0,1]
    wild = BoundingBox(label="person", confidence=0.9, x_min=-0.2, y_min=-0.2, x_max=1.2, y_max=1.2)
    clamped = map_tile_box_to_frame(wild, tile, 1920, 1080)
    assert 0.0 <= clamped.x_min <= clamped.x_max <= 1.0
    assert 0.0 <= clamped.y_min <= clamped.y_max <= 1.0


def test_merge_nms_boxes_dedupes_overlapping_tiles_without_cross_label_loss() -> None:
    # Two overlapping person detections from adjacent tiles -> collapse to one.
    person_a = BoundingBox(
        label="person", confidence=0.80, x_min=0.45, y_min=0.45, x_max=0.60, y_max=0.80
    )
    person_b = BoundingBox(
        label="person", confidence=0.60, x_min=0.46, y_min=0.46, x_max=0.61, y_max=0.81
    )
    # Vehicle overlapping the person area must NOT be suppressed (class-aware).
    vehicle = BoundingBox(
        label="vehicle", confidence=0.70, x_min=0.47, y_min=0.47, x_max=0.62, y_max=0.82
    )
    merged = merge_nms_boxes([person_a, person_b, vehicle], iou_threshold=0.45, max_entities=20)
    labels = [b.label for b in merged]
    assert labels.count("person") == 1
    assert labels.count("vehicle") == 1
    # max_entities cap
    many = [
        BoundingBox(
            label="person",
            confidence=0.9 - i * 0.01,
            x_min=0.01 * i,
            y_min=0.0,
            x_max=0.01 * i + 0.005,
            y_max=0.1,
        )
        for i in range(10)
    ]
    capped = merge_nms_boxes(many, iou_threshold=0.45, max_entities=3)
    assert len(capped) == 3


def test_tiled_detection_recovers_small_distant_person_recall_fixture() -> None:
    frame = _make_person_frame(1920, 1080)
    frames = [frame] * 12

    # Disabled / single-pass: misses the small person on most frames.
    single = LightMLObjectDetector(
        config=LightMLConfig(tile_inference=False),
        onnx=YoloOnnxDetector(session=_SmallPersonOnlySession(), confidence_threshold=0.45),
    )
    single_hits = 0
    for f in frames:
        boxes, _lat = single.detect_objects(f)
        if any(b.label == "person" for b in boxes):
            single_hits += 1
    assert single_hits <= 1

    # Tiled 2x2+full: recovers the small person.
    tiled = LightMLObjectDetector(
        config=LightMLConfig(
            tile_inference=True, tile_grid=2, tile_overlap=0.2, tile_full_frame=True
        ),
        onnx=YoloOnnxDetector(session=_SmallPersonOnlySession(), confidence_threshold=0.45),
    )
    tiled_hits = 0
    person_boxes: list[BoundingBox] = []
    for f in frames:
        boxes, _lat = tiled.detect_objects(f)
        persons = [b for b in boxes if b.label == "person"]
        if persons:
            tiled_hits += 1
            person_boxes.extend(persons)
    assert tiled_hits >= 3

    # Returned box coordinates map to the drawn person region in full-frame normalized coords.
    # Person was drawn at x=980..1015, y=700..770 in a 1920x1080 frame.
    assert person_boxes, "expected at least one person box"
    for b in person_boxes:
        cx = (b.x_min + b.x_max) / 2.0
        cy = (b.y_min + b.y_max) / 2.0
        assert 980 / 1920 - 0.08 <= cx <= 1015 / 1920 + 0.08
        assert 700 / 1080 - 0.08 <= cy <= 770 / 1080 + 0.08
        assert 0.0 <= b.x_min < b.x_max <= 1.0
        assert 0.0 <= b.y_min < b.y_max <= 1.0


def test_tiled_detection_no_false_positives_on_vehicle_only_and_empty() -> None:
    # Frame with a large vehicle-like blue rectangle (no person colors).
    img = Image.new("RGB", (1920, 1080), (30, 60, 30))
    draw = ImageDraw.Draw(img)
    draw.rectangle([300, 400, 700, 650], fill=(30, 30, 220))  # vehicle
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    frame = buf.getvalue()

    # No-object session.
    empty_session = _FakeYoloSession([np.zeros((1, 84, 1), dtype=np.float32)])
    empty_det = LightMLObjectDetector(
        config=LightMLConfig(
            tile_inference=True, tile_grid=2, tile_overlap=0.2, tile_full_frame=True
        ),
        onnx=YoloOnnxDetector(session=empty_session, confidence_threshold=0.45),
    )
    boxes, _ = empty_det.detect_objects(frame)
    assert not any(b.label == "person" for b in boxes)
    assert boxes == []

    class _VehicleOnlySession:
        """Emits a vehicle detection when blue vehicle pixels are visible."""

        def __init__(self):
            self.calls = 0

        def get_inputs(self):
            class _I:
                name = "images"
                shape = [1, 3, 640, 640]

            return [_I()]

        def run(self, _output_names, feeds):
            self.calls += 1
            tensor = next(iter(feeds.values()))
            arr = tensor[0]
            # blue vehicle pixels
            mask = (arr[2] > 0.7) & (arr[0] < 0.3)
            vehicle_pixels = int(mask.sum())
            if vehicle_pixels < 200:
                return [np.zeros((1, 84, 1), dtype=np.float32)]
            ys, xs = np.where(mask)
            x0, x1 = float(xs.min()), float(xs.max())
            y0, y1 = float(ys.min()), float(ys.max())
            out = np.zeros((1, 84, 1), dtype=np.float32)
            out[0, 0, 0] = (x0 + x1) / 2.0
            out[0, 1, 0] = (y0 + y1) / 2.0
            out[0, 2, 0] = max(1.0, (x1 - x0))
            out[0, 3, 0] = max(1.0, (y1 - y0))
            out[0, 6, 0] = 0.90  # class 2 (car) -> vehicle
            return [out]

    # Single-pass baseline count.
    single_sess = _VehicleOnlySession()
    single = LightMLObjectDetector(
        config=LightMLConfig(tile_inference=False),
        onnx=YoloOnnxDetector(session=single_sess, confidence_threshold=0.45),
    )
    single_boxes, _ = single.detect_objects(frame)
    assert all(b.label == "vehicle" for b in single_boxes)
    single_vehicle_count = len([b for b in single_boxes if b.label == "vehicle"])
    assert single_vehicle_count >= 1

    tiled_sess = _VehicleOnlySession()
    tiled = LightMLObjectDetector(
        config=LightMLConfig(
            tile_inference=True, tile_grid=2, tile_overlap=0.2, tile_full_frame=True
        ),
        onnx=YoloOnnxDetector(session=tiled_sess, confidence_threshold=0.45),
    )
    tiled_boxes, _ = tiled.detect_objects(frame)
    assert not any(b.label == "person" for b in tiled_boxes)
    tiled_vehicle_count = len([b for b in tiled_boxes if b.label == "vehicle"])
    # Same-class overlapping detections from tiles/full-frame must be merged (no duplicates).
    assert tiled_vehicle_count == single_vehicle_count


def test_tile_inference_defaults_off_and_disabled_path_matches_single_pass() -> None:
    assert LightMLConfig().tile_inference is False

    frame = _make_person_frame(320, 240)

    # Default config -> single-pass (1 session.run call per frame).
    default_sess = _FakeYoloSession([np.zeros((1, 84, 1), dtype=np.float32)])
    default_det = LightMLObjectDetector(
        config=LightMLConfig(),
        onnx=YoloOnnxDetector(session=default_sess, confidence_threshold=0.45),
    )
    default_boxes, _ = default_det.detect_objects(frame)
    assert default_sess.calls == 1

    # Explicitly disabled tiling -> identical single-pass behavior.
    disabled_sess = _FakeYoloSession([np.zeros((1, 84, 1), dtype=np.float32)])
    disabled_det = LightMLObjectDetector(
        config=LightMLConfig(
            tile_inference=False, tile_grid=2, tile_overlap=0.2, tile_full_frame=True
        ),
        onnx=YoloOnnxDetector(session=disabled_sess, confidence_threshold=0.45),
    )
    disabled_boxes, _ = disabled_det.detect_objects(frame)
    assert disabled_sess.calls == 1
    assert len(default_boxes) == len(disabled_boxes) == 0
