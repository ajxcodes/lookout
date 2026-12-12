"""Reference-photo re-identification for saved pets and vehicles.

This module ships a **documented appearance baseline**, not biometric
recognition. The repository bundles no trained CLIP/ONNX image encoder, so the
default :class:`PillowAppearanceBackend` describes a crop with three cheap,
deterministic signals:

* a saturation-weighted, soft-binned 4x4 chromaticity histogram
  (``r/(r+g+b)``, ``g/(r+g+b)``) over a 64x64 resize, which is tolerant of
  exposure changes but still separates distinct body colours;
* a 12x12 average hash (144 bits) over a blurred grayscale resize, which
  captures coarse luminance layout;
* a 16x16 spatial layout of red/green chromaticity and luminance, compared with
  per-channel Pearson correlation and reduced by the least-aligned informative
  channel. This separates coarse colour placement (a blue body versus a blue
  windscreen on a neutral body) that a positionless histogram cannot see, while
  a neutral object falls back to its luminance layout.

``similarity = 0.35 * cosine(chroma) + 0.15 * (1 - hamming(ahash) / 144)
+ 0.50 * min_correlation(spatial_layout)``. A detection is only a candidate when
its best score clears ``min_similarity`` (default ``0.85``); the
:class:`~lookout.adapters.entity_matcher.EntityCatalogMatcher` then applies its
normal ``min_confidence``/``ambiguity_margin`` gate. Missing, unreadable, flat,
or ambiguous references therefore resolve to ``unknown``. The backend is
injectable so a real encoder can replace the baseline without changing the
matcher contract.

The adapter is box-aware and side-effect free: it crops each detection box from
the frame it is handed, scores the crop against the enrolled reference photos of
that box's class, and never scans image bytes for catalog text. Reference
descriptors are cached by resolved path, mtime, size, and crop variant.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageFilter, ImageStat

from lookout.config.schema import PetConfig, VehicleConfig
from lookout.domain.models import BoundingBox

logger = logging.getLogger(__name__)

_CHROMA_BINS = 4
_CHROMA_SIZE = 64
_AHASH_SIZE = 12
_LAYOUT_GRID = 16
_MAX_PIXELS = 24_000_000
_MIN_BOX_SIDE = 16
_FLAT_STDDEV = 4.0
_REFERENCE_VARIANTS: tuple[float, ...] = (1.0, 0.8, 0.6)
_CACHE_LIMIT = 512
_PHOTO_BOX_TYPES = ("pet", "vehicle")


@dataclass(frozen=True)
class PhotoDescriptor:
    """Compact appearance descriptor for one image or crop."""

    chroma: tuple[float, ...]
    ahash: int
    bits: int
    color_layout: tuple[float, ...]


class PhotoDescriptorBackend(Protocol):
    """Pluggable image descriptor encoder."""

    name: str
    available: bool
    unavailable_reason: str | None

    def describe(self, image: Any) -> PhotoDescriptor | None:
        """Return a descriptor for ``image`` or ``None`` when it is unusable."""


def _decode_image(data: bytes) -> Image.Image | None:
    """Decode bytes into an RGB image, rejecting unreadable and oversized input."""
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.width * image.height > _MAX_PIXELS:
                return None
            return image.convert("RGB")
    except Exception:  # noqa: BLE001 - a bad photo is never evidence
        return None


def _is_flat(image: Image.Image) -> bool:
    """Reject near-uniform images: a blank crop is never identity evidence."""
    try:
        stddev = ImageStat.Stat(image.convert("L")).stddev
    except Exception:  # noqa: BLE001 - never let a guard raise
        return True
    return not stddev or float(stddev[0]) < _FLAT_STDDEV


def _center_crop(image: Image.Image, ratio: float) -> Image.Image:
    """Return a centered crop at ``ratio`` of the original dimensions."""
    if ratio >= 1.0:
        return image
    width, height = image.size
    crop_width = max(1, round(width * ratio))
    crop_height = max(1, round(height * ratio))
    left = (width - crop_width) // 2
    top = (height - crop_height) // 2
    return image.crop((left, top, left + crop_width, top + crop_height))


def _chroma_histogram(image: Image.Image) -> tuple[float, ...] | None:
    """Return the normalized soft-binned chromaticity histogram."""
    resized = image.resize((_CHROMA_SIZE, _CHROMA_SIZE), Image.Resampling.BILINEAR)
    histogram = [0.0] * (_CHROMA_BINS * _CHROMA_BINS)
    raw = resized.tobytes()
    for offset in range(0, len(raw), 3):
        red = float(raw[offset])
        green = float(raw[offset + 1])
        blue = float(raw[offset + 2])
        total = red + green + blue
        if total <= 0.0:
            continue
        chroma_r = red / total
        chroma_g = green / total
        peak = max(red, green, blue)
        low = min(red, green, blue)
        saturation = (peak - low) / peak if peak > 0.0 else 0.0
        weight = 0.05 + saturation

        x = chroma_r * (_CHROMA_BINS - 1)
        y = chroma_g * (_CHROMA_BINS - 1)
        x0 = int(math.floor(x))
        y0 = int(math.floor(y))
        fx = x - x0
        fy = y - y0
        for dx in (0, 1):
            xi = x0 + dx
            if xi < 0 or xi >= _CHROMA_BINS:
                continue
            wx = (1.0 - fx) if dx == 0 else fx
            for dy in (0, 1):
                yi = y0 + dy
                if yi < 0 or yi >= _CHROMA_BINS:
                    continue
                wy = (1.0 - fy) if dy == 0 else fy
                histogram[yi * _CHROMA_BINS + xi] += weight * wx * wy

    norm = math.sqrt(sum(value * value for value in histogram))
    if norm <= 0.0:
        return None
    return tuple(value / norm for value in histogram)


def _average_hash(image: Image.Image) -> int:
    """Return a 12x12 (144-bit) average hash of the blurred grayscale image."""
    gray = (
        image.convert("L")
        .filter(ImageFilter.GaussianBlur(1.0))
        .resize((_AHASH_SIZE, _AHASH_SIZE), Image.Resampling.LANCZOS)
    )
    values: list[int] = []
    for y in range(_AHASH_SIZE):
        for x in range(_AHASH_SIZE):
            pixel = gray.getpixel((x, y))
            if isinstance(pixel, tuple):
                pixel = pixel[0]
            values.append(int(pixel) if isinstance(pixel, (int, float)) else 0)
    mean = sum(values) / len(values)
    bits = 0
    for value in values:
        bits = (bits << 1) | (1 if value >= mean else 0)
    return bits


def _chroma_layout(image: Image.Image) -> tuple[float, ...]:
    """Return 16x16 spatial grids for red/green chromaticity and luminance."""
    resized = image.resize((_CHROMA_SIZE, _CHROMA_SIZE), Image.Resampling.BILINEAR)
    raw = resized.tobytes()
    cell = _CHROMA_SIZE // _LAYOUT_GRID
    reds: list[float] = []
    greens: list[float] = []
    luminances: list[float] = []
    for row in range(_LAYOUT_GRID):
        for column in range(_LAYOUT_GRID):
            red_total = 0.0
            green_total = 0.0
            luminance_total = 0.0
            count = 0
            for y in range(row * cell, (row + 1) * cell):
                base = y * _CHROMA_SIZE * 3
                for x in range(column * cell, (column + 1) * cell):
                    offset = base + x * 3
                    red = float(raw[offset])
                    green = float(raw[offset + 1])
                    blue = float(raw[offset + 2])
                    total = red + green + blue
                    if total <= 0.0:
                        continue
                    red_total += red / total
                    green_total += green / total
                    luminance_total += (0.299 * red + 0.587 * green + 0.114 * blue) / 255.0
                    count += 1
            if count:
                reds.append(red_total / count)
                greens.append(green_total / count)
                luminances.append(luminance_total / count)
            else:
                reds.append(0.0)
                greens.append(0.0)
                luminances.append(0.0)
    return tuple(reds) + tuple(greens) + tuple(luminances)


class PillowAppearanceBackend:
    """Default documented baseline descriptor (no trained model is bundled)."""

    name = "pillow-appearance"
    available = True
    unavailable_reason: str | None = None

    def describe(self, image: Any) -> PhotoDescriptor | None:
        """Describe an RGB image, or return ``None`` for flat/oversized input."""
        if not isinstance(image, Image.Image):
            return None
        try:
            if image.width * image.height > _MAX_PIXELS:
                return None
            rgb = image.convert("RGB")
            if _is_flat(rgb):
                return None
            chroma = _chroma_histogram(rgb)
            if chroma is None:
                return None
            return PhotoDescriptor(
                chroma=chroma,
                ahash=_average_hash(rgb),
                bits=_AHASH_SIZE * _AHASH_SIZE,
                color_layout=_chroma_layout(rgb),
            )
        except Exception:  # noqa: BLE001 - a bad image is never evidence
            logger.debug("Could not describe photo image", exc_info=True)
            return None


class PhotoRecognitionAdapter:
    """Score detection crops against enrolled pet/vehicle reference photos."""

    def __init__(
        self,
        media_root: Path,
        *,
        min_similarity: float = 0.85,
        backend: PhotoDescriptorBackend | None = None,
    ) -> None:
        self.media_root = Path(media_root)
        self.min_similarity = float(min_similarity)
        self.backend: PhotoDescriptorBackend = backend or PillowAppearanceBackend()
        self._cache: dict[tuple[str, int, int, float], PhotoDescriptor | None] = {}
        self._unavailable_logged = False

    @property
    def available(self) -> bool:
        """Whether the configured descriptor backend can produce embeddings."""
        return bool(getattr(self.backend, "available", False))

    @property
    def unavailable_reason(self) -> str | None:
        """Human-readable reason the backend cannot be used, if any."""
        reason = getattr(self.backend, "unavailable_reason", None)
        return str(reason) if reason else None

    def _resolve_path(self, value: str, entity_id: str) -> Path | None:
        """Map a stored reference to a local file, rejecting traversal."""
        raw = str(value).split("?", 1)[0].split("#", 1)[0].strip()
        if not raw:
            return None
        if ".." in Path(raw).parts:
            return None
        if raw.startswith("/media/"):
            return self.media_root / raw[len("/media/") :]
        path = Path(raw)
        if path.is_absolute():
            return path
        if len(path.parts) == 1:
            return self.media_root / "entities" / entity_id / path
        return self.media_root / path

    def _reference_descriptor(self, path: Path, variant: float) -> PhotoDescriptor | None:
        """Return the cached descriptor for one reference/variant."""
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime_ns, stat.st_size, variant)
        if key in self._cache:
            return self._cache[key]

        descriptor: PhotoDescriptor | None = None
        try:
            data = path.read_bytes()
            image = _decode_image(data)
            if image is not None:
                cropped = _center_crop(image, variant)
                try:
                    descriptor = self.backend.describe(cropped)
                except Exception:  # noqa: BLE001 - backend failure is box-local
                    logger.debug("Photo descriptor backend failed", exc_info=True)
                    descriptor = None
        except OSError:
            descriptor = None

        if len(self._cache) >= _CACHE_LIMIT:
            self._cache.clear()
        self._cache[key] = descriptor
        return descriptor

    @staticmethod
    def _similarity(left: PhotoDescriptor, right: PhotoDescriptor) -> float:
        """Blend chroma, average-hash, and saturation-layout agreement."""
        dot = sum(a * b for a, b in zip(left.chroma, right.chroma, strict=False))
        left_norm = math.sqrt(sum(value * value for value in left.chroma))
        right_norm = math.sqrt(sum(value * value for value in right.chroma))
        cosine = dot / (left_norm * right_norm) if left_norm and right_norm else 0.0
        bits = min(left.bits, right.bits) or 1
        hamming = (left.ahash ^ right.ahash).bit_count()
        hash_score = 1.0 - (hamming / bits)
        layout_score = PhotoRecognitionAdapter._layout_similarity(
            left.color_layout, right.color_layout
        )
        return 0.35 * cosine + 0.15 * hash_score + 0.50 * layout_score

    @staticmethod
    def _layout_similarity(left: tuple[float, ...], right: tuple[float, ...]) -> float:
        """Return the weakest correlation across informative colour channels."""
        if len(left) != len(right) or len(left) % 3:
            return 0.0
        third = len(left) // 3
        correlations: list[float] = []
        for index in range(3):
            start = index * third
            left_channel = left[start : start + third]
            right_channel = right[start : start + third]
            if PhotoRecognitionAdapter._variance(left_channel) < 1e-4:
                continue
            if PhotoRecognitionAdapter._variance(right_channel) < 1e-4:
                continue
            correlations.append(PhotoRecognitionAdapter._correlation(left_channel, right_channel))
        return min(correlations) if correlations else 0.0

    @staticmethod
    def _variance(values: tuple[float, ...]) -> float:
        if not values:
            return 0.0
        mean = sum(values) / len(values)
        return sum((value - mean) ** 2 for value in values) / len(values)

    @staticmethod
    def _correlation(left: tuple[float, ...], right: tuple[float, ...]) -> float:
        """Pearson correlation between two same-shaped scalar grids."""
        if len(left) != len(right) or not left:
            return 0.0
        left_mean = sum(left) / len(left)
        right_mean = sum(right) / len(right)
        covariance = sum(
            (a - left_mean) * (b - right_mean) for a, b in zip(left, right, strict=False)
        )
        left_var = sum((a - left_mean) ** 2 for a in left)
        right_var = sum((b - right_mean) ** 2 for b in right)
        denominator = math.sqrt(left_var * right_var)
        return covariance / denominator if denominator else 0.0

    def _score_entity(
        self, query: PhotoDescriptor, entity: PetConfig | VehicleConfig
    ) -> float | None:
        """Return the best variant score for one entity, or ``None``."""
        best: float | None = None
        for photo in entity.enrolled_photos:
            path = self._resolve_path(photo, entity.id)
            if path is None:
                continue
            for variant in _REFERENCE_VARIANTS:
                descriptor = self._reference_descriptor(path, variant)
                if descriptor is None:
                    continue
                score = self._similarity(query, descriptor)
                if best is None or score > best:
                    best = score
        return best

    def match_boxes(
        self,
        boxes: Sequence[BoundingBox],
        box_types: Sequence[str | None],
        frame_bytes: bytes,
        *,
        pets: Sequence[PetConfig],
        vehicles: Sequence[VehicleConfig],
    ) -> dict[int, dict[str, float]]:
        """Return ``{box_index: {entity_id: score}}`` for pet/vehicle boxes.

        Only a box whose best entity score clears ``min_similarity`` is emitted;
        the full per-entity score map is returned so the matcher can apply its
        ambiguity margin. Any failure yields no entry, never a fabricated match.
        """
        if not self.available:
            if not self._unavailable_logged:
                logger.debug(
                    "Photo recognition backend unavailable: %s",
                    self.unavailable_reason or "unknown reason",
                )
                self._unavailable_logged = True
            return {}
        if not frame_bytes:
            return {}

        pets_with_photos = [pet for pet in pets if pet.enrolled_photos]
        vehicles_with_photos = [vehicle for vehicle in vehicles if vehicle.enrolled_photos]
        if not pets_with_photos and not vehicles_with_photos:
            return {}
        if not any(box_type in _PHOTO_BOX_TYPES for box_type in box_types):
            return {}

        frame = _decode_image(frame_bytes)
        if frame is None:
            return {}

        frame_width, frame_height = frame.size
        result: dict[int, dict[str, float]] = {}
        for index, box in enumerate(boxes):
            if index >= len(box_types):
                break
            box_type = box_types[index]
            if box_type == "pet":
                catalog: Sequence[PetConfig | VehicleConfig] = pets_with_photos
            elif box_type == "vehicle":
                catalog = vehicles_with_photos
            else:
                continue
            if not catalog:
                continue

            left = max(0, min(frame_width - 1, int(box.x_min * frame_width)))
            top = max(0, min(frame_height - 1, int(box.y_min * frame_height)))
            right = max(left + 1, min(frame_width, int(box.x_max * frame_width)))
            bottom = max(top + 1, min(frame_height, int(box.y_max * frame_height)))
            if right - left < _MIN_BOX_SIDE or bottom - top < _MIN_BOX_SIDE:
                continue

            try:
                crop = frame.crop((left, top, right, bottom))
            except Exception:  # noqa: BLE001 - a bad crop is never evidence
                logger.debug("Could not crop detection box for photo matching", exc_info=True)
                continue

            try:
                query = self.backend.describe(crop)
            except Exception:  # noqa: BLE001 - backend failure is box-local
                logger.debug("Photo descriptor backend failed on a box", exc_info=True)
                query = None
            if query is None:
                continue

            scores: dict[str, float] = {}
            for entity in catalog:
                score = self._score_entity(query, entity)
                if score is not None and math.isfinite(score):
                    scores[entity.id] = score
            if scores and max(scores.values()) >= self.min_similarity:
                result[index] = scores

        return result
