"""Contract tests for the #132 live-session control-surface research record.

The issue is research + go/no-go: these tests pin the recovered live-session
inventory, the two independent NO-GO verdicts, the future PTZ and two-way-talk
reuse contracts, the per-model gating and hidden/disabled contract, the
redaction rule, and — the AC3 tripwire — that ``src/lookout`` gained no Ring
PTZ or talk command literal, adapter or route. Nothing here touches the network
or uses a credential.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import get_args

from lookout.adapters.ring_webrtc import redact_frame
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, RingConfig, StorageConfig

_REPO_ROOT = Path(__file__).parent.parent
_DOCS = _REPO_ROOT / "docs" / "reverse-engineering"
_STATUS = _DOCS / "ring-live-session-controls-status.md"
_NOTES = _DOCS / "ring-protocol-notes.md"
_LOOKOUT_ROOT = _REPO_ROOT / "src" / "lookout"
_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "ring_live_session_controls" / "redacted_frames.json"
_FORBIDDEN_ADAPTERS = ("ring_talk.py", "ring_ptz.py", "ring_live_session_controls.py")
_SIGNALING_LITERALS = ("mic_enable", "mic_overridden", "camera_options", "stream_options")
_FORBIDDEN_SOURCE_LITERALS = ("ring_ptz", "RingPtz", "ring_talk", "RingTalk", "TwoWayTalk")
_PTZ_VERDICT_ROW = "| Ring PTZ | NO-GO | no captured PTZ command on the live-session data channel |"
_TALK_VERDICT_ROW = (
    "| Ring two-way talk | NO-GO | no captured `mic_enable` → `mic_overridden` sequence |"
)
_TALK_ROUTE_TOKENS = ("talk", "speak", "backchannel", "mic", "two_way")


def _status() -> str:
    return _STATUS.read_text(encoding="utf-8")


def test_status_record_inventories_ptz_lane_with_citations() -> None:
    """TR-1: the PTZ lane names every confirmed class, field and citation."""
    doc = _status()

    for literal in (
        "§4.2",
        "§4.3",
        "§9",
        "SignalingClientMessage",
        "SignalingServerMessage",
        "BaseV4LiveSession",
        "LiveStreamOptions",
        "videoEnabled",
        "audioEnabled",
        "forceAlive",
        "stealthMode",
        "cooldownTimeout",
        "invalidateBefore",
        "No Ring PTZ command facts were recovered",
    ):
        assert literal in doc, literal


def test_status_record_inventories_talk_lane_with_citations() -> None:
    """TR-2: the talk lane names the typed messages and the unverified fields."""
    doc = _status()

    for literal in (
        "ClientMicEnable",
        "ServerMicOverridden",
        "`mic_enable`",
        "`mic_overridden`",
        "No speak/talk REST endpoint was recovered",
    ):
        assert literal in doc, literal

    override_row = next(row for row in doc.splitlines() if row.startswith("| Ring talk override |"))
    assert "`userId`" in override_row
    assert "UNVERIFIED" in override_row


def test_inventory_rows_all_carry_citations_and_unverified_markers() -> None:
    """TR-3: every inventory row cites §4.2, §4.3 or §9 and is marked UNVERIFIED."""
    doc = _status()
    start = doc.index("## Confirmed live-session inventory")
    end = doc.index("## Near-misses")
    section = doc[start:end]

    rows = [
        line
        for line in section.splitlines()
        if line.startswith("|")
        and not line.startswith("| Capability")
        and not set(line) <= set("|-: ")
    ]
    assert rows, "no inventory rows found"
    for row in rows:
        assert any(cite in row for cite in ("§4.2", "§4.3", "§9")), row
        assert "UNVERIFIED" in row, row


def test_status_record_declares_two_independent_verdicts() -> None:
    """TR-4: PTZ and talk are separate NO-GO rows with separate blocked steps."""
    doc = _status()

    assert "The two verdicts are independent" in doc
    assert _PTZ_VERDICT_ROW in doc
    assert _TALK_VERDICT_ROW in doc


def test_status_record_forbids_cross_vendor_inference() -> None:
    """TR-5: no Wyze evidence is transplanted onto Ring."""
    doc = _status()

    assert "No cross-vendor inference" in doc
    assert "wyze_native.py::_run_action" in doc
    assert "Wyze" in doc


def test_status_record_pins_ptz_reuse_contract() -> None:
    """TR-6: a future Ring PTZ adapter joins the existing audited vertical."""
    doc = _status()

    for literal in (
        "PtzControlPort",
        "PtzControlService",
        "_ensure_enabled",
        "_clamp_speed",
        "_ptz_adapter",
        "ptz_adapters",
        "_audit",
        "ptz_move",
        "ptz_stop",
        "ptz_protocol",
        "/api/cameras/{camera_id}/ptz",
    ):
        assert literal in doc, literal


def test_status_record_pins_talk_reuse_contract() -> None:
    """TR-7: a future talk port is driven by the live-view signaling session."""
    doc = _status()

    for literal in (
        "TwoWayTalkPort",
        "runtime_checkable",
        "ports/egress.py",
        "start_talk",
        "stop_talk",
        "RingSignalingClient",
        "ClientMicEnable",
        "ServerMicOverridden",
        "ring_talk_start",
        "ring_talk_stop",
        "audio-backchannel",
        "No port is added speculatively",
    ):
        assert literal in doc, literal


def test_status_record_specifies_capability_gating_and_hidden_contract() -> None:
    """TR-8: per-model gating and hidden/disabled degradation are specified."""
    doc = _status().lower()

    for literal in (
        "per-model",
        "ptz_enabled",
        "default false",
        "ringconfig.ring_ptz",
        "ringconfig.ring_talk",
        "supported: false",
        "501",
        "hidden",
        "disabled",
        "no retry",
        "no error spam",
    ):
        assert literal in doc, literal


def test_no_executable_ring_ptz_or_talk_surface_exists(tmp_path: Path) -> None:
    """TR-9: no Ring PTZ/talk adapter, literal or route was added to the app."""
    for adapter in _FORBIDDEN_ADAPTERS:
        assert not (_LOOKOUT_ROOT / "adapters" / adapter).exists(), adapter

    for path in _LOOKOUT_ROOT.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for literal in _FORBIDDEN_SOURCE_LITERALS:
            assert literal not in source, (path, literal)

    for literal in _SIGNALING_LITERALS:
        holders = [
            path
            for path in _LOOKOUT_ROOT.rglob("*.py")
            if literal in path.read_text(encoding="utf-8")
        ]
        assert holders == [_LOOKOUT_ROOT / "adapters" / "ring_webrtc.py"], (literal, holders)

    assert "ring" not in get_args(CameraConfig.model_fields["ptz_protocol"].annotation)
    assert CameraConfig.model_fields["ptz_enabled"].default is False
    assert "ring_ptz" not in RingConfig.model_fields
    assert "ring_talk" not in RingConfig.model_fields

    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "media"),
            database_path=str(tmp_path / "lookout.db"),
        )
    )
    app = create_app(config=config, config_path=tmp_path / "config.yaml")
    paths = app.openapi()["paths"]
    offenders = [
        route for route in paths if any(token in route.lower() for token in _TALK_ROUTE_TOKENS)
    ]
    assert offenders == [], offenders
    assert "/api/cameras/{camera_id}/ptz" in paths


def test_status_record_contains_no_secrets_or_captured_bodies() -> None:
    """TR-10: no token material, no captured body, no real-account identifier."""
    doc = _status()

    assert "Captured frames and bodies are not committed" in doc
    assert "<device_id>" in doc
    for forbidden in (
        "Bearer ",
        "access_token",
        "refresh_token",
        "RINGTOKEN",
        "sig=",
        "eyJ",
        "```json",
    ):
        assert forbidden not in doc, forbidden
    assert not re.search(r"(?<!\d)\d{8,}(?!\d)", doc), "8+ digit run in record"


def test_redacted_fixture_round_trips_through_the_shipped_redactor() -> None:
    """TR-11: the fixture is exactly the shipped redactor's output shape."""
    text = _FIXTURE.read_text(encoding="utf-8")
    payload = json.loads(text)

    assert payload["synthetic"] is True
    assert len(payload["frames"]) == 4
    for frame in payload["frames"]:
        assert json.loads(redact_frame(json.dumps(frame["raw"]))) == frame["redacted"]
        assert frame["redacted"]["type"] == frame["raw"]["type"]
        redacted_text = json.dumps(frame["redacted"])
        assert "synthetic-session" not in redacted_text
        assert "synthetic-user" not in redacted_text

    for forbidden in ("Bearer ", "access_token", "refresh_token", "RINGTOKEN", "eyJ"):
        assert forbidden not in text, forbidden
    assert not re.search(r"(?<!\d)\d{8,}(?!\d)", text), "8+ digit run in fixture"


def test_protocol_notes_link_the_live_session_control_record() -> None:
    """TR-12: §4.3 and §10.2 carry the additive live-session control rows."""
    notes = _NOTES.read_text(encoding="utf-8")

    assert "Live-session control verdicts (#132)" in notes
    assert "ring-live-session-controls-status.md" in notes
    assert "#132" in notes
    assert "NO-GO" in notes
    assert "Live-session control surfaces — PTZ and two-way talk" in notes
