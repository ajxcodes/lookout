"""Auto-crop uploaded entity reference photos to a tight subject crop.

The original uploaded file remains the catalog reference and UI thumbnail; the
crop is stored as a separate sidecar and only used at recognition time. Every
failure path returns ``None`` so callers fall back to the original image.
"""

from __future__ import annotations

import logging
from io import BytesIO
from typing import Any

from PIL import Image

from lookout.adapters.light_ml import LightMLObjectDetector
from lookout.config.schema import FaceRecognitionConfig, LightMLConfig, LookoutConfig
from lookout.domain.object_labels import PET_LABELS, VEHICLE_LABELS
from lookout.face_models import YuNetFaceDetector
from lookout.vision_runtime import decode_rgb, model_file_status

logger = logging.getLogger(__name__)

_MIN_CROP_SIDE = 32
_CROP_PADDING = 0.10


class DetectorReferenceCropper:
    """Lazy detector composition for resident/pet/vehicle reference cropping."""

    def __init__(
        self,
        face_config: FaceRecognitionConfig | None = None,
        light_ml_config: LightMLConfig | None = None,
        *,
        face_detector: Any | None = None,
        object_detector: Any | None = None,
    ) -> None:
        self._face_config = face_config or FaceRecognitionConfig()
        self._light_ml_config = light_ml_config or LightMLConfig()
        self._face_detector = face_detector
        self._object_detector = object_detector

    @property
    def face_detector(self) -> YuNetFaceDetector:
        if self._face_detector is None:
            self._face_detector = YuNetFaceDetector(
                self._face_config.detector_model_path,
                input_size=self._face_config.detector_input_size,
            )
        return self._face_detector

    @property
    def object_detector(self) -> LightMLObjectDetector:
        if self._object_detector is None:
            self._object_detector = LightMLObjectDetector(config=self._light_ml_config)
        return self._object_detector

    @property
    def available(self) -> bool:
        """Whether at least one configured detector model file is present."""
        if self._face_detector is not None and bool(
            getattr(self._face_detector, "available", False)
        ):
            return True
        if self._object_detector is not None and bool(
            getattr(self._object_detector, "available", True)
        ):
            return True
        face_enabled = bool(getattr(self._face_config, "enabled", True))
        light_enabled = bool(getattr(self._light_ml_config, "enabled", True))
        detector_path = getattr(self._face_config, "detector_model_path", "")
        light_path = getattr(self._light_ml_config, "model_path", "")
        return bool(
            (face_enabled and model_file_status(detector_path)["exists"])
            or (light_enabled and model_file_status(light_path)["exists"])
        )

    def _face_box(self, image: Image.Image) -> tuple[int, int, int, int] | None:
        detector = self.face_detector
        if not bool(getattr(detector, "available", False)):
            return None
        faces = detector.detect(
            image,
            threshold=float(self._face_config.min_face_confidence),
            max_faces=int(self._face_config.max_faces),
        )
        best: tuple[float, tuple[int, int, int, int]] | None = None
        for face in faces:
            box = tuple(int(v) for v in face.box)
            if len(box) != 4:
                continue
            area = max(0, box[2] - box[0]) * max(0, box[3] - box[1])
            weight = float(face.score) * float(area)
            if best is None or weight > best[0]:
                best = (weight, (box[0], box[1], box[2], box[3]))
        return best[1] if best is not None else None

    def _object_box(
        self, image_bytes: bytes, image: Image.Image, entity_type: str
    ) -> tuple[int, int, int, int] | None:
        detector = self.object_detector
        if not self._light_ml_config.enabled:
            return None
        outcome = detector.detect_outcome(image_bytes)
        if getattr(outcome, "backend", None) not in ("onnx", "npu"):
            return None
        labels = VEHICLE_LABELS if entity_type == "vehicle" else PET_LABELS
        width, height = image.size
        best: tuple[float, tuple[int, int, int, int]] | None = None
        for box in getattr(outcome, "boxes", []) or []:
            label = str(getattr(box, "label", "")).strip().lower()
            if label not in labels:
                continue
            left = max(0, min(width - 1, int(round(float(box.x_min) * width))))
            top = max(0, min(height - 1, int(round(float(box.y_min) * height))))
            right = max(left + 1, min(width, int(round(float(box.x_max) * width))))
            bottom = max(top + 1, min(height, int(round(float(box.y_max) * height))))
            area = (right - left) * (bottom - top)
            weight = float(getattr(box, "confidence", 0.0)) * float(area)
            if best is None or weight > best[0]:
                best = (weight, (left, top, right, bottom))
        return best[1] if best is not None else None

    @staticmethod
    def _expand_box(
        box: tuple[int, int, int, int], image: Image.Image
    ) -> tuple[int, int, int, int] | None:
        width, height = image.size
        left, top, right, bottom = box
        box_w = max(0, right - left)
        box_h = max(0, bottom - top)
        if box_w <= 0 or box_h <= 0:
            return None
        pad_x = int(round(box_w * _CROP_PADDING))
        pad_y = int(round(box_h * _CROP_PADDING))
        expanded = (
            max(0, left - pad_x),
            max(0, top - pad_y),
            min(width, right + pad_x),
            min(height, bottom + pad_y),
        )
        if expanded[2] - expanded[0] < _MIN_CROP_SIDE:
            return None
        if expanded[3] - expanded[1] < _MIN_CROP_SIDE:
            return None
        return expanded

    @staticmethod
    def _encode_crop(crop: Image.Image, *, jpeg_source: bool) -> bytes:
        buffer = BytesIO()
        rgb = crop.convert("RGB")
        if jpeg_source:
            rgb.save(buffer, format="JPEG", quality=90)
        else:
            rgb.save(buffer, format="PNG")
        return buffer.getvalue()

    def crop_for_entity(self, image_bytes: bytes, entity_type: str) -> bytes | None:
        """Return tight JPEG/PNG crop bytes for one subject, or ``None``."""
        try:
            if not image_bytes:
                return None
            image = decode_rgb(image_bytes)
            if image is None:
                return None
            kind = str(entity_type or "").strip().lower()
            if kind == "resident":
                box = self._face_box(image)
            elif kind in ("pet", "vehicle"):
                box = self._object_box(image_bytes, image, kind)
            else:
                box = None
            if box is None:
                return None
            expanded = self._expand_box(box, image)
            if expanded is None:
                return None
            crop = image.crop(expanded)
            jpeg_source = image_bytes[:2] == b"\xff\xd8"
            return self._encode_crop(crop, jpeg_source=jpeg_source)
        except Exception:  # noqa: BLE001 - cropping is always best effort
            logger.debug("Reference auto-crop failed", exc_info=True)
            return None


def build_reference_cropper(config: LookoutConfig) -> DetectorReferenceCropper:
    """Build a lazy detector cropper from the runtime configuration."""
    return DetectorReferenceCropper(
        face_config=getattr(config, "face_recognition", None),
        light_ml_config=getattr(config, "light_ml", None),
    )


__all__ = ["DetectorReferenceCropper", "build_reference_cropper"]
