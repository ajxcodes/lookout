"""Tests for the §7 Ring rendering-control mapping layer (issue #78)."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.ring_rendering_control import (
    MAX_BOXES_PER_EVENT,
    RenderingControlWireFormatPending,
    decode_rendering_control_frame,
    decode_rendering_control_wire,
    extract_rendering_control,
    redact_rendering_control_frame,
)
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import RingConfig
from lookout.domain.models import BoundingBox, EventCategory, ThreatLevel

_ROOT = Path(__file__).parent.parent
_FIXTURES = Path(__file__).parent / "fixtures" / "ring_rendering_control"
_SOURCE_ROOT = _ROOT / "src" / "lookout"
_CAPTURE_RECORD = (
    _ROOT / "docs" / "reverse-engineering" / "ring-rendering-control-capture-results.md"
)
_CAMEL_ALIASES = {
    "message_type": "messageType",
    "azt_state": "aztState",
    "azt_bounding_box": "aztBoundingBox",
    "coordinate_top_left": "coordinateTopLeft",
    "coordinate_bottom_right": "coordinateBottomRight",
    "show_radar_data": "showRadarData",
    "client_device_settings": "clientDeviceSettings",
}


def _message(name: str) -> dict[str, Any]:
    text = (_FIXTURES / name).read_text(encoding="utf-8")
    return dict(json.loads(text)["message"])


def _adapter() -> RingNativeAdapter:
    return RingNativeAdapter(config=RingConfig(refresh_token="synthetic"))


def _payload(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event_id": "987654",
        "camera_id": "front_door",
        "timestamp": "2026-12-01T00:00:00+00:00",
        "kind": "person_detection",
    }
    base.update(extra)
    return base


def _camelise(value: Any) -> Any:
    if isinstance(value, dict):
        return {_CAMEL_ALIASES.get(key, key): _camelise(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_camelise(item) for item in value]
    return value


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _warning_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


# TR-1
def test_frozen_person_fixture_decodes_to_normalized_box() -> None:
    state = decode_rendering_control_frame(_message("azt_state_person.json"))

    assert state.overlay_enabled is True
    assert state.message_type == "azt_state"
    assert state.to_bounding_boxes() == [
        BoundingBox(
            label="person",
            confidence=0.93,
            x_min=0.25,
            y_min=0.2,
            x_max=0.75,
            y_max=0.8,
        )
    ]


# TR-2
def test_dual_person_fixture_preserves_order_and_confidences() -> None:
    boxes = decode_rendering_control_frame(
        _message("azt_state_dual_person.json")
    ).to_bounding_boxes()

    assert len(boxes) == 2
    assert [box.confidence for box in boxes] == [0.93, 0.41]
    assert [box.label for box in boxes] == ["person", "person"]
    assert boxes[1].x_min < boxes[1].x_max


# TR-3
def test_radar_data_wrapped_frame_is_unwrapped() -> None:
    wrapped = decode_rendering_control_frame(_message("azt_radar_data_wrapped.json"))
    direct = decode_rendering_control_frame(_message("azt_state_person.json"))

    assert wrapped.to_bounding_boxes() == direct.to_bounding_boxes()
    assert len(wrapped.to_bounding_boxes()) == 1


# TR-4
def test_pixel_coordinates_normalize_against_resolution() -> None:
    boxes = decode_rendering_control_frame(
        _message("azt_state_pixel_coordinates.json")
    ).to_bounding_boxes()

    assert len(boxes) == 1
    box = boxes[0]
    assert box.x_min == pytest.approx(0.25)
    assert box.y_min == pytest.approx(0.2)
    assert box.x_max == pytest.approx(0.75)
    assert box.y_max == pytest.approx(0.8)
    assert box.confidence == 0.93


# TR-5
def test_feature_off_frame_yields_no_boxes_and_no_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    frame = _message("azt_state_feature_off.json")

    with caplog.at_level(logging.WARNING):
        state = decode_rendering_control_frame(frame)
        assert extract_rendering_control({"rendering_control": frame}) == ([], None)

    assert state.overlay_enabled is False
    assert state.to_bounding_boxes() == []
    assert _warning_records(caplog) == []


# TR-6
def test_invalid_geometry_is_dropped_without_raising() -> None:
    state = decode_rendering_control_frame(_message("azt_state_invalid_geometry.json"))

    assert state.to_bounding_boxes() == []
    assert "degenerate_box" in state.skipped
    assert "missing_confidence" in state.skipped
    assert "coordinates_out_of_range" in state.skipped

    invalid = decode_rendering_control_frame({"message_type": "invalid"})
    assert invalid.boxes == ()
    assert invalid.to_bounding_boxes() == []


# TR-7
def test_box_count_is_capped_at_the_module_limit() -> None:
    frame = {
        "message_type": "azt_state",
        "show_radar_data": True,
        "azt_state": {
            "azt_bounding_box": [
                {
                    "coordinate_top_left": {"x": 0.1, "y": 0.1},
                    "coordinate_bottom_right": {"x": 0.2, "y": 0.2},
                    "confidence": 0.5,
                }
                for _ in range(40)
            ]
        },
    }

    assert len(decode_rendering_control_frame(frame).to_bounding_boxes()) == MAX_BOXES_PER_EVENT
    boxes, _ = extract_rendering_control({"rendering_control": frame})
    assert len(boxes) == MAX_BOXES_PER_EVENT == 32


# TR-8
def test_camel_case_spellings_decode_identically() -> None:
    snake = decode_rendering_control_frame(_message("azt_state_person.json"))
    camel = decode_rendering_control_frame(_camelise(_message("azt_state_person.json")))

    assert camel.to_bounding_boxes() == snake.to_bounding_boxes()


# TR-9
async def test_ingest_event_populates_boxes_and_ring_provenance() -> None:
    adapter = _adapter()

    event = await adapter.ingest_event(
        _payload(rendering_control=_message("azt_state_person.json"))
    )

    assert len(event.metrics.bounding_boxes) == 1
    assert event.metrics.bounding_boxes[0].label == "person"
    assert event.metrics.bounding_boxes[0].confidence == 0.93
    assert len(event.provenance) == 1
    provenance = event.provenance[0]
    assert provenance.provider == "ring"
    assert provenance.model_name == "cv_person_detection"
    assert provenance.confidence == 0.93
    assert provenance.latency_ms >= 0.0
    assert provenance.raw_output is None


# TR-10
async def test_ingest_event_without_ring_boxes_leaves_metrics_and_provenance_empty() -> None:
    adapter = _adapter()

    event = await adapter.ingest_event(
        {
            "event_id": "987654",
            "camera_id": "front_door",
            "timestamp": "2026-12-01T00:00:00+00:00",
            "kind": "motion",
            "detection_type": "human",
            "metadata": {"provider": "ring"},
        }
    )

    assert event.metrics.bounding_boxes == []
    assert event.provenance == []
    assert "motion_tagging" not in event.metadata
    assert event.id == "ring-987654"


# TR-11
async def test_ingest_event_accepts_metadata_scoped_frames() -> None:
    adapter = _adapter()
    frame = _message("azt_state_person.json")

    event = await adapter.ingest_event(_payload(metadata={"rendering_control": frame}))

    assert len(event.metrics.bounding_boxes) == 1
    assert event.metrics.bounding_boxes[0].confidence == 0.93
    assert len(event.provenance) == 1
    assert event.provenance[0].model_name == "cv_person_detection"


# TR-12
async def test_feature_off_payload_produces_no_boxes_provenance_or_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()

    with caplog.at_level(logging.WARNING):
        event = await adapter.ingest_event(
            _payload(rendering_control=_message("azt_state_feature_off.json"))
        )

    assert event.metrics.bounding_boxes == []
    assert event.provenance == []
    assert "motion_tagging" not in event.metadata
    assert _warning_records(caplog) == []


# TR-13
async def test_raw_frames_are_stripped_and_only_a_count_summary_survives() -> None:
    adapter = _adapter()

    event = await adapter.ingest_event(
        _payload(rendering_control=_message("azt_state_person.json"))
    )
    serialized = json.dumps(serialize_event(event))

    assert "rendering_control" not in event.metadata
    assert event.metadata["motion_tagging"] == {"source": "cv_person_detection", "boxes": 1}
    assert "coordinate_top_left" not in serialized
    assert "coordinateTopLeft" not in serialized
    assert "0.93" in serialized


# TR-14
async def test_ring_boxes_do_not_change_category_threat_or_detection_confidence() -> None:
    adapter = _adapter()

    event = await adapter.ingest_event(
        _payload(rendering_control=_message("azt_state_person.json"))
    )

    assert event.category is EventCategory.UNKNOWN_VISITOR
    assert event.threat_level is ThreatLevel.MEDIUM
    assert event.metrics.confidence == 0.0


# TR-15
def test_wire_decoder_refuses_to_guess_field_numbers() -> None:
    for raw in (b"", b"\x0a\x03\x12\x01x"):
        with pytest.raises(RenderingControlWireFormatPending) as excinfo:
            decode_rendering_control_wire(raw)
        message = str(excinfo.value)
        assert "ring-rendering-control-capture-results.md" in message
        assert "field numbers" in message

    protobuf_imports: list[str] = []
    for py_file in _SOURCE_ROOT.rglob("*.py"):
        for module in _imported_modules(py_file):
            if module == "protobuf" or module.startswith("protobuf."):
                protobuf_imports.append(f"{py_file} -> {module}")
            if module == "google.protobuf" or module.startswith("google.protobuf."):
                protobuf_imports.append(f"{py_file} -> {module}")
    assert protobuf_imports == []


# TR-16
def test_capture_record_is_pending_and_has_no_field_numbers() -> None:
    record = _CAPTURE_RECORD.read_text(encoding="utf-8")

    for token in (
        "PENDING",
        "azt_bounding_box",
        "coordinate_top_left",
        "coordinate_bottom_right",
        "show_radar_data",
        "RenderingControl",
        "Facts to confirm",
        "GO/NO-GO",
    ):
        assert token in record, token
    for forbidden in (
        "message Azt",
        'syntax = "proto3"',
        "= 1;",
        "Bearer ",
        "eyJ",
        "refresh_token=",
        "https://",
    ):
        assert forbidden not in record, forbidden


# TR-17
def test_fixtures_are_synthetic_and_secret_free() -> None:
    fixtures = sorted(_FIXTURES.glob("*.json"))
    assert len(fixtures) == 6

    banned = ("eyJ", "Bearer ", "refresh_token=", "http://", "https://")
    for path in fixtures:
        text = path.read_text(encoding="utf-8")
        fixture = json.loads(text)
        assert fixture["synthetic"] is True, path
        assert fixture["notes"], path
        assert "message" in fixture, path
        for token in banned:
            assert token not in text, f"{path} contains {token!r}"

    readme = (_FIXTURES / "README.md").read_text(encoding="utf-8")
    assert "PENDING" in readme
    assert "field numbers" in readme


# TR-18
def test_redaction_keeps_shape_and_drops_values() -> None:
    redacted = redact_rendering_control_frame(_message("azt_state_person.json"))

    assert redacted["message_type"] == "azt_state"
    assert redacted["show_radar_data"] is True
    assert redacted["box_count"] == 1
    dumped = json.dumps(redacted)
    assert "0.93" not in dumped
    assert "0.25" not in dumped
    assert "0.75" not in dumped


# TR-19
def test_new_adapter_keeps_domain_and_adapter_boundaries() -> None:
    domain_violations: list[str] = []
    for py_file in (_SOURCE_ROOT / "domain").glob("*.py"):
        for module in _imported_modules(py_file):
            if module == "lookout.adapters" or module.startswith("lookout.adapters."):
                domain_violations.append(f"{py_file.name} -> {module}")
    assert domain_violations == []

    allowed = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "logging",
        "time",
        "typing",
        "lookout.domain.models",
    }
    adapter_imports = set(
        _imported_modules(_SOURCE_ROOT / "adapters" / "ring_rendering_control.py")
    )
    assert adapter_imports <= allowed, adapter_imports - allowed

    ring_native = _SOURCE_ROOT / "adapters" / "ring_native.py"
    tree = ast.parse(ring_native.read_text(encoding="utf-8"), filename=str(ring_native))
    seams = [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "lookout.adapters.ring_rendering_control"
        for alias in node.names
    ]
    assert "extract_rendering_control" in seams
