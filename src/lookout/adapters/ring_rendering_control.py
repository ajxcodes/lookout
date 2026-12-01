"""Protocol mapping layer for §7 motion tagging.

Decodes name-keyed ``RenderingControl`` messages into domain ``BoundingBox``
values.  Binary framing and protobuf field numbers are deliberately not
implemented — see
``docs/reverse-engineering/ring-rendering-control-capture-results.md``.

The §7 notes recovered field *names* (``azt_bounding_box``,
``coordinate_top_left``, ``coordinate_bottom_right``, ``confidence``,
``show_radar_data``, …) but explicitly did not recover the exact field numbers
or the data-channel framing, so this module consumes an already-demultiplexed,
name-keyed mapping and refuses to guess the wire layout.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from lookout.domain.models import BoundingBox, InferenceProvenance

logger = logging.getLogger(__name__)

PERSON_LABEL = "person"
RING_CV_MODEL_NAME = "cv_person_detection"
MAX_BOXES_PER_EVENT = 32

_MESSAGE_TYPE_INVALID = "invalid"
_SKIP_MISSING_CONFIDENCE = "missing_confidence"
_SKIP_COORDINATES_OUT_OF_RANGE = "coordinates_out_of_range"
_SKIP_DEGENERATE_BOX = "degenerate_box"
_WIRE_PENDING_MESSAGE = (
    "RenderingControl binary framing is unverified; see "
    "docs/reverse-engineering/ring-rendering-control-capture-results.md "
    "for the pending field numbers"
)


class RenderingControlError(RuntimeError):
    """Base failure for the §7 rendering-control mapping layer."""


class RenderingControlWireFormatPending(RenderingControlError):
    """The binary frame layout is unverified, so no field number is guessed."""


@dataclass(frozen=True)
class AztCoordinate:
    """One corner of an ``AztBoundingBox`` in its raw frame space."""

    x: float
    y: float


@dataclass(frozen=True)
class AztBoundingBox:
    """One §7 person box before domain normalization."""

    top_left: AztCoordinate
    bottom_right: AztCoordinate
    confidence: float

    @property
    def label(self) -> str:
        """§7 offers no class other than the person detector."""
        return PERSON_LABEL


@dataclass(frozen=True)
class AztState:
    """The decoded ``azt_state`` payload of one ``RenderingControl`` message."""

    boxes: tuple[AztBoundingBox, ...]
    show_radar_data: bool | None = None
    message_type: str | None = None
    resolution: tuple[int, int] | None = None
    person_detected: bool | None = None
    skipped: tuple[str, ...] = ()

    @property
    def overlay_enabled(self) -> bool:
        """True unless the frame explicitly reports the overlay is off."""
        return self.show_radar_data is not False

    def to_bounding_boxes(self) -> list[BoundingBox]:
        """Return normalized domain boxes, or nothing when the overlay is off."""
        if not self.overlay_enabled:
            return []
        return [
            BoundingBox(
                label=box.label,
                confidence=box.confidence,
                x_min=box.top_left.x,
                y_min=box.top_left.y,
                x_max=box.bottom_right.x,
                y_max=box.bottom_right.y,
            )
            for box in self.boxes[:MAX_BOXES_PER_EVENT]
        ]


def decode_rendering_control_frame(frame: Mapping[str, Any]) -> AztState:
    """Decode one name-keyed §7 ``RenderingControl`` message.

    Snake_case field names are canonical; camelCase aliases are tolerated
    because the capture that decides which casing is real is still pending.
    Unknown keys are ignored and malformed boxes are dropped into
    :attr:`AztState.skipped` instead of raising.
    """
    message_type = _text(_lookup(frame, "message_type", "messageType"))
    if message_type is not None and message_type.lower() == _MESSAGE_TYPE_INVALID:
        return AztState(boxes=(), message_type=message_type)

    state = _state_mapping(frame)
    resolution = _resolution(_lookup(frame, "resolution")) or _resolution(
        _lookup(state, "resolution")
    )
    show_radar_data = _show_radar_data(state, frame)
    person_detected = _flag(_lookup(state, "person_detected", "personDetected"))
    if person_detected is None:
        person_detected = _flag(_lookup(frame, "person_detected", "personDetected"))

    containers = [state] if state is not frame else []
    containers.append(frame)
    boxes: list[AztBoundingBox] = []
    skipped: list[str] = []
    for container in containers:
        found, reasons = _decode_boxes(
            _lookup(container, "azt_bounding_box", "aztBoundingBox"), resolution
        )
        boxes.extend(found)
        skipped.extend(reasons)

    return AztState(
        boxes=tuple(boxes),
        show_radar_data=show_radar_data,
        message_type=message_type,
        resolution=resolution,
        person_detected=person_detected,
        skipped=tuple(skipped),
    )


def decode_rendering_control_wire(
    raw: bytes | bytearray | memoryview,
) -> AztState:
    """Refuse to decode a binary frame until the capture record is settled.

    Every input raises: the §7 notes did not recover the protobuf field
    numbers, and committing a guess would corrupt the tree.
    """
    raise RenderingControlWireFormatPending(_WIRE_PENDING_MESSAGE)


def extract_rendering_control(
    payload: Mapping[str, Any],
) -> tuple[list[BoundingBox], InferenceProvenance | None]:
    """Return the Ring person boxes carried by an event payload.

    Returns ``([], None)`` when the payload has no frame or no valid box, so a
    ``CameraEvent`` can never claim Ring provenance for zero detections.
    """
    started = time.perf_counter()
    boxes: list[BoundingBox] = []
    for frame in _frame_candidates(payload):
        try:
            boxes.extend(decode_rendering_control_frame(frame).to_bounding_boxes())
        except Exception:  # noqa: BLE001 - a bad frame must never break ingest
            logger.debug("ring rendering-control frame ignored", exc_info=True)
    boxes = boxes[:MAX_BOXES_PER_EVENT]
    if not boxes:
        return ([], None)
    latency_ms = (time.perf_counter() - started) * 1000.0
    provenance = InferenceProvenance(
        provider="ring",
        model_name=RING_CV_MODEL_NAME,
        latency_ms=latency_ms,
        confidence=max(box.confidence for box in boxes),
        raw_output=None,
        abstain_reason=None,
    )
    return (boxes, provenance)


def redact_rendering_control_frame(frame: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shape-only projection of a frame: keys and counts, no values."""
    state = decode_rendering_control_frame(frame)
    return {
        "message_type": state.message_type,
        "show_radar_data": state.show_radar_data,
        "person_detected": state.person_detected,
        "resolution": list(state.resolution) if state.resolution is not None else None,
        "box_count": len(state.boxes),
        "field_names": sorted(str(key) for key in frame),
        "note": "values redacted",
    }


def _lookup(mapping: Mapping[str, Any], *names: str) -> Any:
    """Return the first present field among canonical and alias spellings."""
    for name in names:
        if name in mapping:
            return mapping[name]
    return None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _is_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _positive_int(value: Any) -> int | None:
    number = _number(value)
    if number is None or number <= 0:
        return None
    return int(number)


def _coordinate(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        x = _number(_lookup(value, "x"))
        y = _number(_lookup(value, "y"))
    elif _is_sequence(value) and len(value) == 2:
        x = _number(value[0])
        y = _number(value[1])
    else:
        return None
    if x is None or y is None:
        return None
    return (x, y)


def _resolution(value: Any) -> tuple[int, int] | None:
    if isinstance(value, Mapping):
        width = _positive_int(_lookup(value, "width"))
        height = _positive_int(_lookup(value, "height"))
    elif _is_sequence(value) and len(value) == 2:
        width = _positive_int(value[0])
        height = _positive_int(value[1])
    else:
        return None
    if width is None or height is None:
        return None
    return (width, height)


def _state_mapping(frame: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the nested ``azt_state`` body, unwrapping ``radar_data``."""
    state = _lookup(frame, "azt_state", "aztState")
    if isinstance(state, Mapping):
        return state
    radar = _lookup(frame, "radar_data", "radarData")
    if isinstance(radar, Mapping):
        nested = _lookup(radar, "azt_state", "aztState")
        if isinstance(nested, Mapping):
            return nested
        return radar
    return frame


def _show_radar_data(state: Mapping[str, Any], frame: Mapping[str, Any]) -> bool | None:
    """Read the overlay toggle from the state, the root, or client settings."""
    for mapping in (state, frame):
        flag = _flag(_lookup(mapping, "show_radar_data", "showRadarData"))
        if flag is not None:
            return flag
    for mapping in (frame, state):
        settings = _lookup(mapping, "client_device_settings", "clientDeviceSettings")
        if isinstance(settings, Mapping):
            flag = _flag(_lookup(settings, "show_radar_data", "showRadarData"))
            if flag is not None:
                return flag
    return None


def _decode_boxes(
    raw: Any,
    resolution: tuple[int, int] | None,
) -> tuple[tuple[AztBoundingBox, ...], tuple[str, ...]]:
    boxes: list[AztBoundingBox] = []
    skipped: list[str] = []
    for item in _box_items(raw):
        result = _decode_box(item, resolution)
        if isinstance(result, AztBoundingBox):
            boxes.append(result)
        else:
            skipped.append(result)
    return (tuple(boxes), tuple(skipped))


def _box_items(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        return [item for item in raw if isinstance(item, Mapping)]
    return []


def _decode_box(
    box: Mapping[str, Any],
    resolution: tuple[int, int] | None,
) -> AztBoundingBox | str:
    confidence = _confidence(_lookup(box, "confidence"))
    if confidence is None:
        return _SKIP_MISSING_CONFIDENCE
    top_left = _coordinate(_lookup(box, "coordinate_top_left", "coordinateTopLeft"))
    bottom_right = _coordinate(_lookup(box, "coordinate_bottom_right", "coordinateBottomRight"))
    if top_left is None or bottom_right is None:
        return _SKIP_COORDINATES_OUT_OF_RANGE
    normalized = _normalize(top_left, bottom_right, resolution)
    if normalized is None:
        return _SKIP_COORDINATES_OUT_OF_RANGE
    x_min, y_min, x_max, y_max = normalized
    if x_min >= x_max or y_min >= y_max:
        return _SKIP_DEGENERATE_BOX
    return AztBoundingBox(
        top_left=AztCoordinate(x=x_min, y=y_min),
        bottom_right=AztCoordinate(x=x_max, y=y_max),
        confidence=confidence,
    )


def _confidence(value: Any) -> float | None:
    number = _number(value)
    if number is None:
        return None
    return min(1.0, max(0.0, number))


def _normalize(
    top_left: tuple[float, float],
    bottom_right: tuple[float, float],
    resolution: tuple[int, int] | None,
) -> tuple[float, float, float, float] | None:
    x_min, y_min = top_left
    x_max, y_max = bottom_right
    if resolution is not None:
        width, height = resolution
        x_min /= width
        y_min /= height
        x_max /= width
        y_max /= height
    for value in (x_min, y_min, x_max, y_max):
        if not (0.0 <= value <= 1.0):
            return None
    return (x_min, y_min, x_max, y_max)


def _frame_candidates(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Collect frame mappings from the payload or its metadata fallback."""
    raw = payload.get("rendering_control")
    if raw is None:
        metadata = payload.get("metadata")
        if isinstance(metadata, Mapping):
            raw = metadata.get("rendering_control")
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        return [item for item in raw if isinstance(item, Mapping)]
    return []
