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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageFilter, ImageStat

from lookout.config.schema import PetConfig, VehicleConfig
from lookout.domain.models import BoundingBox
from lookout.media_paths import resolve_entity_reference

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


@dataclass(frozen=True)
class PhotoMatch:
    """One reference-photo score, keeping the file that produced it (#294)."""

    entity_id: str
    score: float
    reference: str | None = None
    variant: float | None = None


@dataclass(frozen=True)
class PhotoMatchReport:
    """Gated decision scores plus the explanation-only evaluated scores."""

    matches: dict[int, dict[str, float]]
    evaluated: dict[int, dict[str, PhotoMatch]]


_REFERENCE_KINDS = {"color", "ir", "night", "unknown"}
_ACHROMATIC_SATURATION_MAX = 0.08
# Normalized mean luminance (0..1) at or below which a crop is treated as a
# night/IR-domain query even when colour remains. Live night evidence measured
# ~33/255 (0.129); 0.20 (51/255) captures dark colour night frames without
# classifying ordinary daylight colour frames as night.
_NIGHT_LUMA_MAX = 0.20


@dataclass(frozen=True)
class PhotoReference:
    """Normalized reference-photo metadata.

    ``camera_id`` and ``kind`` are optional selection hints. Legacy string refs
    normalize to a global, kind-unknown reference so existing behavior is kept.
    """

    path: str
    camera_id: str | None = None
    kind: str = "unknown"


def _normalize_kind(value: Any) -> str:
    kind = str(value or "unknown").strip().lower()
    return kind if kind in _REFERENCE_KINDS else "unknown"


def normalize_photo_reference(value: Any) -> PhotoReference | None:
    """Normalize a legacy string or structured reference into ``PhotoReference``."""
    if isinstance(value, PhotoReference):
        path = str(value.path).strip()
        if not path:
            return None
        camera_id = str(value.camera_id).strip() if value.camera_id is not None else None
        return PhotoReference(
            path=path,
            camera_id=camera_id or None,
            kind=_normalize_kind(value.kind),
        )
    if isinstance(value, str):
        path = value.strip()
        return PhotoReference(path=path) if path else None
    if isinstance(value, Mapping):
        raw_path = value.get("path")
        if raw_path is None:
            return None
        path = str(raw_path).strip()
        if not path:
            return None
        raw_camera = value.get("camera_id")
        camera_id = str(raw_camera).strip() if raw_camera is not None else None
        return PhotoReference(
            path=path,
            camera_id=camera_id or None,
            kind=_normalize_kind(value.get("kind", "unknown")),
        )
    path_attr = getattr(value, "path", None)
    if path_attr is not None:
        path = str(path_attr).strip()
        if not path:
            return None
        raw_camera = getattr(value, "camera_id", None)
        camera_id = str(raw_camera).strip() if raw_camera is not None else None
        return PhotoReference(
            path=path,
            camera_id=camera_id or None,
            kind=_normalize_kind(getattr(value, "kind", "unknown")),
        )
    return None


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


def _mean_saturation(image: Image.Image) -> float:
    """Return mean HSV saturation in [0, 1] for illumination heuristics."""
    try:
        hsv = image.convert("HSV")
        stat = ImageStat.Stat(hsv)
        return float(stat.mean[1]) / 255.0
    except Exception:  # noqa: BLE001 - heuristic must never break matching
        return 1.0


def _mean_luma(image: Image.Image) -> float:
    """Return normalized mean grayscale luminance in [0, 1]."""
    try:
        stat = ImageStat.Stat(image.convert("L"))
        return float(stat.mean[0]) / 255.0
    except Exception:  # noqa: BLE001 - heuristic must never break matching
        return 1.0


def _is_achromatic(image: Image.Image) -> bool:
    """True when the image is grayscale/IR or genuinely dark night footage.

    Low colour saturation identifies grayscale/IR frames; low mean luminance
    additionally classifies dark colour night frames into the night/IR domain.
    """
    return (
        _mean_saturation(image) <= _ACHROMATIC_SATURATION_MAX
        or _mean_luma(image) <= _NIGHT_LUMA_MAX
    )


def _to_grayscale_rgb(image: Image.Image) -> Image.Image:
    """Return a 3-channel grayscale image for domain-aligned comparison."""
    return image.convert("L").convert("RGB")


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


def _luma_histogram(image: Image.Image) -> tuple[float, ...] | None:
    """Return a spatial luminance grid for achromatic/IR images.

    Grayscale frames carry no usable chroma; a 4x4 luminance grid preserves
    coarse brightness/contrast layout while keeping descriptor shape.
    """
    gray = image.convert("L").resize((_CHROMA_SIZE, _CHROMA_SIZE), Image.Resampling.BILINEAR)
    raw = gray.tobytes()
    cell = _CHROMA_SIZE // _CHROMA_BINS
    grid: list[float] = []
    for row in range(_CHROMA_BINS):
        for col in range(_CHROMA_BINS):
            total = 0.0
            count = 0
            for y in range(row * cell, (row + 1) * cell):
                base = y * _CHROMA_SIZE
                for x in range(col * cell, (col + 1) * cell):
                    total += float(raw[base + x])
                    count += 1
            grid.append(((total / count) / 255.0) if count else 0.0)
    if not any(v > 0.0 for v in grid):
        return None
    return tuple(grid)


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
            chroma = _luma_histogram(rgb) if _is_achromatic(rgb) else _chroma_histogram(rgb)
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
        self._cache: dict[tuple[str, int, int, float, str], PhotoDescriptor | None] = {}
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

    def _resolve_path(self, value: str | PhotoReference, entity_id: str) -> Path | None:
        """Map a stored reference to a local file through the shared resolver."""
        raw = value.path if isinstance(value, PhotoReference) else str(value)
        return resolve_entity_reference(self.media_root, entity_id, raw)

    def _reference_descriptor(
        self, path: Path, variant: float, *, desaturated: bool = False
    ) -> PhotoDescriptor | None:
        """Return the cached descriptor for one reference/variant/domain."""
        try:
            stat = path.stat()
        except OSError:
            return None
        domain = "gray" if desaturated else "color"
        key = (str(path), stat.st_mtime_ns, stat.st_size, variant, domain)
        if key in self._cache:
            return self._cache[key]

        descriptor: PhotoDescriptor | None = None
        try:
            data = path.read_bytes()
            image = _decode_image(data)
            if image is not None:
                cropped = _center_crop(image, variant)
                if desaturated:
                    cropped = _to_grayscale_rgb(cropped)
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
    def _similarity(
        left: PhotoDescriptor, right: PhotoDescriptor, *, achromatic: bool = False
    ) -> float:
        """Blend chroma/luma, average-hash, and spatial-layout agreement."""
        bits = min(left.bits, right.bits) or 1
        hamming = (left.ahash ^ right.ahash).bit_count()
        hash_score = 1.0 - (hamming / bits)
        layout_score = PhotoRecognitionAdapter._layout_similarity(
            left.color_layout, right.color_layout
        )
        if achromatic:
            # Grayscale domain: compare absolute luminance grid (magnitude matters).
            n = max(len(left.chroma), 1)
            mean_abs = sum(abs(a - b) for a, b in zip(left.chroma, right.chroma, strict=False)) / n
            luma_sim = max(0.0, min(1.0, 1.0 - 6.0 * mean_abs))
            return 0.65 * luma_sim + 0.10 * hash_score + 0.25 * layout_score
        dot = sum(a * b for a, b in zip(left.chroma, right.chroma, strict=False))
        left_norm = math.sqrt(sum(value * value for value in left.chroma))
        right_norm = math.sqrt(sum(value * value for value in right.chroma))
        cosine = dot / (left_norm * right_norm) if left_norm and right_norm else 0.0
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

    @staticmethod
    def _reference_hint(entity_id: str, photo: Any) -> str | None:
        """Return a media-route hint for the enrolled file that produced a score.

        Enrolled uploads are already stored as ``/media/...`` URIs. A legacy bare
        filename resolves under ``<root>/entities/<id>/`` (the same rule the
        shared resolver uses), so its media URL is synthesized here. Anything
        else is reported as-is; serialization verifies it against the media root
        before emitting a URL.
        """
        if isinstance(photo, PhotoReference):
            raw = photo.path.strip()
        elif isinstance(photo, Mapping):
            raw = str(photo.get("path", "")).strip()
        else:
            raw = str(photo).strip()
        if not raw:
            return None
        if raw.startswith("/media/"):
            return raw
        name = Path(raw).name
        if not name:
            return None
        return f"/media/entities/{entity_id}/{name}"

    @staticmethod
    def _reference_eligible(
        ref: PhotoReference, *, camera_id: str | None, is_achromatic: bool
    ) -> bool:
        if ref.camera_id is not None and ref.camera_id != camera_id:
            return False
        if is_achromatic:
            return ref.kind in {"ir", "night", "unknown"}
        return ref.kind in {"color", "unknown"}

    def _match_entity(
        self,
        *,
        query_color: PhotoDescriptor | None,
        query_gray: PhotoDescriptor | None,
        is_achromatic: bool,
        camera_id: str | None,
        entity: PetConfig | VehicleConfig,
    ) -> PhotoMatch | None:
        """Return the best eligible variant score for one entity, with its reference."""
        best: PhotoMatch | None = None
        for raw_photo in entity.enrolled_photos:
            ref = normalize_photo_reference(raw_photo)
            if ref is None:
                continue
            if not self._reference_eligible(ref, camera_id=camera_id, is_achromatic=is_achromatic):
                continue
            path = self._resolve_path(ref, entity.id)
            if path is None:
                continue
            reference = self._reference_hint(entity.id, ref)
            for variant in _REFERENCE_VARIANTS:
                if is_achromatic:
                    if query_gray is None:
                        continue
                    descriptor = self._reference_descriptor(path, variant, desaturated=True)
                    if descriptor is None:
                        continue
                    score = self._similarity(query_gray, descriptor, achromatic=True)
                else:
                    if query_color is None:
                        continue
                    descriptor = self._reference_descriptor(path, variant, desaturated=False)
                    if descriptor is None:
                        continue
                    score = self._similarity(query_color, descriptor, achromatic=False)
                if best is None or score > best.score:
                    best = PhotoMatch(
                        entity_id=entity.id,
                        score=score,
                        reference=reference,
                        variant=variant,
                    )
        return best

    def match_boxes_detailed(
        self,
        boxes: Sequence[BoundingBox],
        box_types: Sequence[str | None],
        frame_bytes: bytes,
        *,
        pets: Sequence[PetConfig],
        vehicles: Sequence[VehicleConfig],
        camera_id: str | None = None,
    ) -> PhotoMatchReport:
        """Return the gated decision scores plus every evaluated score.

        ``matches`` is byte-identical to :meth:`match_boxes`; ``evaluated``
        additionally keeps finite below-``min_similarity`` scores so the
        explanation can name a rejection reason. Those extra scores are never
        part of the matcher's decision input.
        """
        empty = PhotoMatchReport(matches={}, evaluated={})
        if not self.available:
            if not self._unavailable_logged:
                logger.debug(
                    "Photo recognition backend unavailable: %s",
                    self.unavailable_reason or "unknown reason",
                )
                self._unavailable_logged = True
            return empty
        if not frame_bytes:
            return empty

        pets_with_photos = [pet for pet in pets if pet.enrolled_photos]
        vehicles_with_photos = [vehicle for vehicle in vehicles if vehicle.enrolled_photos]
        if not pets_with_photos and not vehicles_with_photos:
            return empty
        if not any(box_type in _PHOTO_BOX_TYPES for box_type in box_types):
            return empty

        frame = _decode_image(frame_bytes)
        if frame is None:
            return empty

        frame_width, frame_height = frame.size
        matches: dict[int, dict[str, float]] = {}
        evaluated: dict[int, dict[str, PhotoMatch]] = {}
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

            is_achromatic = _is_achromatic(crop)
            query_color: PhotoDescriptor | None = None
            query_gray: PhotoDescriptor | None = None
            try:
                if is_achromatic:
                    query_gray = self.backend.describe(_to_grayscale_rgb(crop))
                else:
                    query_color = self.backend.describe(crop)
            except Exception:  # noqa: BLE001 - backend failure is box-local
                logger.debug("Photo descriptor backend failed on a box", exc_info=True)
                query_color = None
                query_gray = None
            if (is_achromatic and query_gray is None) or (
                not is_achromatic and query_color is None
            ):
                continue

            scores: dict[str, float] = {}
            matches_by_id: dict[str, PhotoMatch] = {}
            for entity in catalog:
                match = self._match_entity(
                    query_color=query_color,
                    query_gray=query_gray,
                    is_achromatic=is_achromatic,
                    camera_id=camera_id,
                    entity=entity,
                )
                if match is None or not math.isfinite(match.score):
                    continue
                scores[entity.id] = match.score
                matches_by_id[entity.id] = match
            if not scores:
                continue
            evaluated[index] = matches_by_id
            if max(scores.values()) >= self.min_similarity:
                matches[index] = scores

        return PhotoMatchReport(matches=matches, evaluated=evaluated)

    def match_boxes(
        self,
        boxes: Sequence[BoundingBox],
        box_types: Sequence[str | None],
        frame_bytes: bytes,
        *,
        pets: Sequence[PetConfig],
        vehicles: Sequence[VehicleConfig],
        camera_id: str | None = None,
    ) -> dict[int, dict[str, float]]:
        """Return ``{box_index: {entity_id: score}}`` for pet/vehicle boxes.

        Only a box whose best entity score clears ``min_similarity`` is emitted;
        the full per-entity score map is returned so the matcher can apply its
        ambiguity margin. Any failure yields no entry, never a fabricated match.
        """
        report = self.match_boxes_detailed(
            boxes,
            box_types,
            frame_bytes,
            pets=pets,
            vehicles=vehicles,
            camera_id=camera_id,
        )
        return report.matches
