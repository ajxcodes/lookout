"""Pure ONNX face detection and embedding pipeline.

The detector runs at a small fixed square input (YuNet, 12-output OpenCV Zoo
2023mar layout at strides 8/16/32) and the embedding model only ever sees a
detector-provided face crop resized to the configured square size. Sessions are
CPU-only and single-threaded via :mod:`lookout.vision_runtime`.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image

from lookout.config.schema import FaceRecognitionConfig
from lookout.vision_runtime import (
    CPU_PROVIDER,
    create_cpu_session,
    decode_rgb,
    l2_normalize,
)

logger = logging.getLogger(__name__)

_YUNET_STRIDES = (8, 16, 32)
_NMS_IOU_THRESHOLD = 0.3
_CROP_PADDING = 0.10


@dataclass(frozen=True)
class DetectedFace:
    """One detected face box in original-image pixel coordinates."""

    box: tuple[int, int, int, int]
    score: float
    landmarks: tuple[tuple[float, float], ...] = ()


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        z = math.exp(-min(value, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(value, -60.0))
    return z / (1.0 + z)


def _box_iou(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> float:
    lx1, ly1, lx2, ly2 = left
    rx1, ry1, rx2, ry2 = right
    ix1 = max(lx1, rx1)
    iy1 = max(ly1, ry1)
    ix2 = min(lx2, rx2)
    iy2 = min(ly2, ry2)
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    area_left = max(0, lx2 - lx1) * max(0, ly2 - ly1)
    area_right = max(0, rx2 - rx1) * max(0, ry2 - ry1)
    union = area_left + area_right - inter
    if union <= 0:
        return 0.0
    return inter / union


def _flatten_values(value: Any) -> list[float]:
    """Flatten a numpy-like or nested-sequence output into a list of floats."""
    if value is None:
        return []
    flatten = getattr(value, "flatten", None)
    if callable(flatten):
        try:
            flat = flatten()
            tolist = getattr(flat, "tolist", None)
            if callable(tolist):
                flat = tolist()
            if isinstance(flat, (list, tuple)):
                out: list[float] = []
                for item in flat:
                    if isinstance(item, (list, tuple)):
                        out.extend(float(v) for v in item)
                    else:
                        out.append(float(item))
                return out
        except Exception:  # noqa: BLE001 - fall through to generic traversal
            pass
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, (list, tuple)):
                out.extend(_flatten_values(item))
            else:
                try:
                    out.append(float(item))
                except (TypeError, ValueError):
                    return []
        return out
    try:
        return [float(value)]
    except (TypeError, ValueError):
        return []


def _last_dimension(value: Any) -> int | None:
    """Return the trailing dimension of an array-like output, if inferable."""
    shape = getattr(value, "shape", None)
    if isinstance(shape, (list, tuple)):
        if not shape:
            return None
        last = shape[-1]
        return int(last) if isinstance(last, (int, float)) else None
    if isinstance(value, (list, tuple)):
        current: Any = value
        while isinstance(current, (list, tuple)) and current:
            if not isinstance(current[0], (list, tuple)):
                return len(current)
            current = current[0]
        return None
    return None


def _normalize_input_size(input_size: int | tuple[int, int]) -> tuple[int, int]:
    if isinstance(input_size, (tuple, list)):
        if len(input_size) >= 2:
            return max(1, int(input_size[0])), max(1, int(input_size[1]))
        if len(input_size) == 1:
            size = max(1, int(input_size[0]))
            return size, size
    size = max(1, int(input_size))
    return size, size


def _normalize_original_size(original_size: tuple[int, int]) -> tuple[int, int]:
    if len(original_size) >= 2:
        return max(1, int(original_size[0])), max(1, int(original_size[1]))
    size = max(1, int(original_size[0]))
    return size, size


class YuNetFaceDetector:
    """YuNet ONNX face detector with strict CPU-only sessions."""

    def __init__(
        self,
        model_path: str = "models/yunet.onnx",
        *,
        input_size: int = 320,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.model_path = str(model_path)
        self.input_size = max(1, int(input_size))
        self._session: Any = None
        self._input_name = "input"
        self._output_names: list[str] = []
        self._available = False
        self._unavailable_reason: str | None = None
        self._active_provider: str | None = None

        session, reason = create_cpu_session(self.model_path, session_factory=session_factory)
        if session is None:
            self._unavailable_reason = reason or "model_load_failed"
            return
        self._session = session
        self._available = True
        self._active_provider = CPU_PROVIDER
        self._bind_session_io(session)
        providers = getattr(session, "get_providers", None)
        if callable(providers):
            try:
                active = list(providers())
                if active and isinstance(active[0], str):
                    self._active_provider = active[0]
            except Exception:  # noqa: BLE001 - provider label is best effort
                pass

    def _bind_session_io(self, session: Any) -> None:
        get_inputs = getattr(session, "get_inputs", None)
        if callable(get_inputs):
            try:
                inputs = list(get_inputs())
            except Exception:  # noqa: BLE001 - optional introspection
                inputs = []
            if inputs:
                name = getattr(inputs[0], "name", None)
                if isinstance(name, str) and name:
                    self._input_name = name
        get_outputs = getattr(session, "get_outputs", None)
        if callable(get_outputs):
            try:
                outputs = list(get_outputs())
            except Exception:  # noqa: BLE001 - optional introspection
                outputs = []
            names: list[str] = []
            for spec in outputs:
                name = getattr(spec, "name", None)
                if isinstance(name, str) and name:
                    names.append(name)
            self._output_names = names

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable_reason

    @property
    def active_provider(self) -> str | None:
        return self._active_provider

    def _ordered_outputs(self, outputs: Sequence[Any]) -> list[Any]:
        """Order outputs into cls/obj/bbox/kps groups when names are known."""
        if not self._output_names or len(self._output_names) != len(outputs):
            return list(outputs)
        by_key: dict[tuple[str, int], Any] = {}
        for name, value in zip(self._output_names, outputs, strict=False):
            lowered = name.lower()
            for stride in _YUNET_STRIDES:
                suffix = f"_{stride}"
                if lowered.endswith(suffix):
                    prefix = lowered[: -len(suffix)]
                    if prefix in ("cls", "obj", "bbox", "kps"):
                        by_key[(prefix, stride)] = value
                        break
        if len(by_key) != 12:
            return list(outputs)
        ordered: list[Any] = []
        for prefix in ("cls", "obj", "bbox", "kps"):
            for stride in _YUNET_STRIDES:
                ordered.append(by_key[(prefix, stride)])
        return ordered

    def _group_outputs(
        self, outputs: Sequence[Any]
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]] | None:
        """Return (cls, obj, bbox, kps) groups in stride 8/16/32 order."""
        if len(outputs) != 12:
            return None
        ones: list[Any] = []
        fours: list[Any] = []
        tens: list[Any] = []
        for value in outputs:
            last = _last_dimension(value)
            if last == 1:
                ones.append(value)
            elif last == 4:
                fours.append(value)
            elif last == 10:
                tens.append(value)
            else:
                return None
        if len(ones) != 6 or len(fours) != 3 or len(tens) != 3:
            return None

        def _by_size_desc(values: list[Any]) -> list[Any]:
            return sorted(values, key=lambda item: len(_flatten_values(item)), reverse=True)

        fours_sorted = _by_size_desc(fours)
        tens_sorted = _by_size_desc(tens)
        # Preserve the canonical cls-then-obj order within each stride group
        # when names were unavailable: the first three size-sorted entries are
        # cls and the next three are obj.
        ones_sorted = _by_size_desc(ones)
        if len(ones_sorted) == 6:
            # Size ordering interleaves cls/obj per stride; recover groups by
            # pairing the two equal-sized entries at each stride position.
            cls_group: list[Any] = []
            obj_group: list[Any] = []
            for index in range(0, 6, 2):
                cls_group.append(ones_sorted[index])
                obj_group.append(ones_sorted[index + 1])
            return cls_group, obj_group, fours_sorted, tens_sorted
        return None

    def decode_outputs(
        self,
        outputs: Sequence[Any],
        input_size: int | tuple[int, int],
        original_size: tuple[int, int],
        threshold: float,
        max_faces: int,
    ) -> list[DetectedFace]:
        """Decode YuNet outputs into NMS-filtered original-image face boxes."""
        grouped = self._group_outputs(self._ordered_outputs(outputs))
        if grouped is None:
            return []
        cls_group, obj_group, bbox_group, kps_group = grouped
        input_w, input_h = _normalize_input_size(input_size)
        original_w, original_h = _normalize_original_size(original_size)
        expected_counts = [
            math.ceil(input_h / stride) * math.ceil(input_w / stride) for stride in _YUNET_STRIDES
        ]

        faces: list[DetectedFace] = []
        for index, stride in enumerate(_YUNET_STRIDES):
            cls_vals = _flatten_values(cls_group[index])
            obj_vals = _flatten_values(obj_group[index])
            bbox_vals = _flatten_values(bbox_group[index])
            kps_vals = _flatten_values(kps_group[index])
            count = expected_counts[index]
            if (
                len(cls_vals) != count
                or len(obj_vals) != count
                or len(bbox_vals) != count * 4
                or len(kps_vals) != count * 10
            ):
                return []
            cols = math.ceil(input_w / stride)
            rows = math.ceil(input_h / stride)
            for cell in range(count):
                score = math.sqrt(max(0.0, _sigmoid(cls_vals[cell]) * _sigmoid(obj_vals[cell])))
                if not math.isfinite(score) or score < threshold:
                    continue
                row = cell // cols
                col = cell % cols
                if row >= rows or col >= cols:
                    continue
                base = cell * 4
                try:
                    cx = (bbox_vals[base] + col) * stride
                    cy = (bbox_vals[base + 1] + row) * stride
                    width = math.exp(max(-10.0, min(10.0, bbox_vals[base + 2]))) * stride
                    height = math.exp(max(-10.0, min(10.0, bbox_vals[base + 3]))) * stride
                except (OverflowError, ValueError):
                    continue
                x1 = max(0.0, min(float(input_w), cx - width / 2.0))
                y1 = max(0.0, min(float(input_h), cy - height / 2.0))
                x2 = max(0.0, min(float(input_w), cx + width / 2.0))
                y2 = max(0.0, min(float(input_h), cy + height / 2.0))
                if x2 <= x1 or y2 <= y1:
                    continue
                sx = original_w / input_w
                sy = original_h / input_h
                box = (
                    max(0, min(original_w - 1, int(round(x1 * sx)))),
                    max(0, min(original_h - 1, int(round(y1 * sy)))),
                    max(1, min(original_w, int(round(x2 * sx)))),
                    max(1, min(original_h, int(round(y2 * sy)))),
                )
                if box[2] <= box[0] or box[3] <= box[1]:
                    continue
                kps_base = cell * 10
                landmarks = tuple(
                    (
                        float(kps_vals[kps_base + pair * 2]) * stride * sx,
                        float(kps_vals[kps_base + pair * 2 + 1]) * stride * sy,
                    )
                    for pair in range(5)
                )
                faces.append(DetectedFace(box=box, score=float(score), landmarks=landmarks))

        if not faces:
            return []
        faces.sort(key=lambda face: face.score, reverse=True)
        kept: list[DetectedFace] = []
        for face in faces:
            if any(_box_iou(face.box, other.box) >= _NMS_IOU_THRESHOLD for other in kept):
                continue
            kept.append(face)
            if len(kept) >= max(1, max_faces):
                break
        return kept

    def detect(
        self,
        image: Image.Image,
        *,
        threshold: float = 0.6,
        max_faces: int = 5,
    ) -> list[DetectedFace]:
        """Detect faces in an RGB image using the fixed-size CPU session."""
        if not self._available or self._session is None:
            return []
        try:
            import numpy as np  # type: ignore[import-not-found, unused-ignore]

            rgb = image.convert("RGB")
            original_w, original_h = rgb.size
            resized = rgb.resize((self.input_size, self.input_size))
            array = np.asarray(resized, dtype=np.float32)
            tensor = np.transpose(array, (2, 0, 1))[np.newaxis, ...]
            outputs = self._session.run(None, {self._input_name: tensor})
            ordered = self._ordered_outputs(outputs)
            grouped = self._group_outputs(ordered)
            if grouped is None:
                self._available = False
                self._unavailable_reason = "model_format_unsupported"
                return []
            decoded = self.decode_outputs(
                ordered,
                (self.input_size, self.input_size),
                (original_w, original_h),
                float(threshold),
                int(max_faces),
            )
            # A structurally valid layout that failed its anchor-count check
            # also indicates an incompatible export.
            cls_group, obj_group, bbox_group, kps_group = grouped
            expected = [
                math.ceil(self.input_size / stride) * math.ceil(self.input_size / stride)
                for stride in _YUNET_STRIDES
            ]
            for index in range(3):
                if (
                    len(_flatten_values(cls_group[index])) != expected[index]
                    or len(_flatten_values(obj_group[index])) != expected[index]
                    or len(_flatten_values(bbox_group[index])) != expected[index] * 4
                    or len(_flatten_values(kps_group[index])) != expected[index] * 10
                ):
                    self._available = False
                    self._unavailable_reason = "model_format_unsupported"
                    return []
            return decoded
        except Exception:  # noqa: BLE001 - detection failures abstain
            logger.debug("Face detector inference failed", exc_info=True)
            return []


class MobileFaceNetEmbedder:
    """MobileFaceNet/ArcFace ONNX embedder over tightly cropped face images."""

    def __init__(
        self,
        model_path: str = "models/mobilefacenet.onnx",
        *,
        input_size: int = 112,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.model_path = str(model_path)
        self.input_size = max(1, int(input_size))
        self._session: Any = None
        self._input_name = "input"
        self._available = False
        self._unavailable_reason: str | None = None
        self._active_provider: str | None = None

        session, reason = create_cpu_session(self.model_path, session_factory=session_factory)
        if session is None:
            self._unavailable_reason = reason or "model_load_failed"
            return
        self._session = session
        self._available = True
        self._active_provider = CPU_PROVIDER
        get_inputs = getattr(session, "get_inputs", None)
        if callable(get_inputs):
            try:
                inputs = list(get_inputs())
            except Exception:  # noqa: BLE001 - optional introspection
                inputs = []
            if inputs:
                name = getattr(inputs[0], "name", None)
                if isinstance(name, str) and name:
                    self._input_name = name
        providers = getattr(session, "get_providers", None)
        if callable(providers):
            try:
                active = list(providers())
                if active and isinstance(active[0], str):
                    self._active_provider = active[0]
            except Exception:  # noqa: BLE001 - provider label is best effort
                pass

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable_reason

    @property
    def active_provider(self) -> str | None:
        return self._active_provider

    def embed(self, image: Image.Image) -> list[float]:
        """Return an L2-normalized embedding for a face crop, or ``[]``."""
        if not self._available or self._session is None:
            return []
        try:
            import numpy as np  # type: ignore[import-not-found, unused-ignore]

            rgb = image.convert("RGB").resize((self.input_size, self.input_size))
            array = (np.asarray(rgb, dtype=np.float32) - 127.5) / 128.0
            tensor = np.transpose(array, (2, 0, 1))[np.newaxis, ...]
            outputs = self._session.run(None, {self._input_name: tensor})
            if not outputs:
                return []
            values = _flatten_values(outputs[0])
            if len(values) < 2:
                return []
            return l2_normalize(values)
        except Exception:  # noqa: BLE001 - embedding failures abstain
            logger.debug("Face embedding inference failed", exc_info=True)
            return []

    def embed_image(self, image: Image.Image) -> list[float]:
        """Alias for :meth:`embed`."""
        return self.embed(image)


class FaceEmbeddingPipeline:
    """Detect faces at fixed input size, then embed only padded face crops."""

    def __init__(self, detector: Any, embedder: Any) -> None:
        self.detector = detector
        self.embedder = embedder

    @property
    def available(self) -> bool:
        return bool(
            getattr(self.detector, "available", False)
            and getattr(self.embedder, "available", False)
        )

    @property
    def unavailable_reason(self) -> str | None:
        if not getattr(self.detector, "available", False):
            reason = getattr(self.detector, "unavailable_reason", None)
            return str(reason) if reason else "model_load_failed"
        if not getattr(self.embedder, "available", False):
            reason = getattr(self.embedder, "unavailable_reason", None)
            return str(reason) if reason else "model_load_failed"
        return None

    def detect_and_embed(
        self,
        image_bytes: bytes,
        *,
        min_confidence: float = 0.6,
        max_faces: int = 5,
    ) -> list[list[float]]:
        """Return normalized embeddings for faces detected in one frame."""
        if not self.available:
            return []
        try:
            image = decode_rgb(image_bytes)
            if image is None:
                return []
            faces = self.detector.detect(
                image,
                threshold=float(min_confidence),
                max_faces=int(max_faces),
            )
            if not faces:
                return []
            width, height = image.size
            embeddings: list[list[float]] = []
            for face in faces[: max(1, int(max_faces))]:
                box = face.box
                left, top, right, bottom = (int(v) for v in box)
                box_w = max(0, right - left)
                box_h = max(0, bottom - top)
                if box_w <= 0 or box_h <= 0:
                    continue
                pad_x = int(round(box_w * _CROP_PADDING))
                pad_y = int(round(box_h * _CROP_PADDING))
                crop_box = (
                    max(0, left - pad_x),
                    max(0, top - pad_y),
                    min(width, right + pad_x),
                    min(height, bottom + pad_y),
                )
                if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
                    continue
                crop = image.crop(crop_box)
                embedding = self.embedder.embed(crop)
                if embedding:
                    embeddings.append(embedding)
            return embeddings
        except Exception:  # noqa: BLE001 - pipeline failures abstain
            logger.debug("Face detection/embedding pipeline failed", exc_info=True)
            return []


def build_face_pipeline(
    config: FaceRecognitionConfig,
    *,
    session_factory: Callable[..., Any] | None = None,
) -> FaceEmbeddingPipeline:
    """Build the configured CPU-only face detector + embedder pipeline."""
    detector = YuNetFaceDetector(
        config.detector_model_path,
        input_size=config.detector_input_size,
        session_factory=session_factory,
    )
    embedder = MobileFaceNetEmbedder(
        config.embedding_model_path,
        input_size=config.embedding_input_size,
        session_factory=session_factory,
    )
    return FaceEmbeddingPipeline(detector, embedder)


__all__ = [
    "DetectedFace",
    "FaceEmbeddingPipeline",
    "MobileFaceNetEmbedder",
    "YuNetFaceDetector",
    "build_face_pipeline",
]
