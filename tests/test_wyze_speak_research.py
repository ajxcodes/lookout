"""Contract tests for the #73 Wyze speak / two-way-audio research record.

The issue is research + go/no-go: these tests pin the recovered speak inventory,
the media-stack decision, the two independent lane verdicts, the future
``AudioTalkPort`` reuse contract, the push-to-talk lifecycle and its invariants,
the per-model gating and hidden/disabled contract, the redaction rule, and — the
AC3 tripwire — that ``src/lookout`` gained no talk/speak adapter, literal,
config field or route. Nothing here touches the network or a credential.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig, WyzeConfig

_REPO_ROOT = Path(__file__).parent.parent
_DOCS = _REPO_ROOT / "docs" / "reverse-engineering"
_STATUS = _DOCS / "wyze-speak-status.md"
_NOTES = _DOCS / "wyze-protocol-notes.md"
_LOOKOUT_ROOT = _REPO_ROOT / "src" / "lookout"
_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "wyze_speak" / "synthetic_frames.json"
_FORBIDDEN_ADAPTERS = ("wyze_talk.py", "wyze_speak.py", "audio_talk.py")
_FORBIDDEN_SOURCE_LITERALS = (
    "AudioTalk",
    "audio_talk",
    "speech_control",
    "SPEAKER_CONTROL_STATE",
    "openSpeakerConnectionAsync",
    "closeSpeakerConnectionAsync",
    "wyze_talk_start",
    "wyze_talk_stop",
)
_TALK_ROUTE_TOKENS = ("talk", "speak", "push_to_talk", "mic")
_MODERN_VERDICT_ROW = (
    "| Wyze speak — modern Agora lane | NO-GO | "
    "no publish-capable RTC media plane to carry the local mic track |"
)
_LEGACY_VERDICT_ROW = (
    "| Wyze speak — legacy HL lane | NO-GO | "
    "no HL talk channel: the bridge exposes `motion_tagging` only |"
)


def _status() -> str:
    return _STATUS.read_text(encoding="utf-8")


def test_status_record_inventories_modern_speak_lane_with_citations() -> None:
    """TR-1: the modern lane names every confirmed class, field and citation."""
    doc = _status()

    for literal in (
        "§3",
        "§6",
        "§11",
        "§13",
        "speech_control",
        "SpeechControlCameraProperty",
        "rtc_client_uid",
        '"ENABLED"',
        '"DISABLED"',
        "setCameraAudioUseVoiceCommunication(true)",
        "muteLocalAudioStreamEx(false)",
        "existing Agora channel",
        "No speak REST path was recovered",
    ):
        assert literal in doc, literal


def test_status_record_inventories_speaker_status_enum() -> None:
    """TR-2: the speaker status enum and the UI event are named."""
    doc = _status()

    for literal in (
        "SpeakerStatus",
        "SpeakerControlCameraProperty",
        "SPEAKER_CONTROL_STATE",
        "NO_EXISTENCE",
        "OCCUPIED",
        "SUCCESS",
        "STOP",
        "FAILED",
        "UNKNOWN",
    ):
        assert literal in doc, literal


def test_status_record_inventories_legacy_speak_lane() -> None:
    """TR-3: the legacy HL talk channel and its unresolved codec are recorded."""
    doc = _status()

    for literal in (
        "HualaiNetworkThread",
        "openSpeakerConnectionAsync",
        "closeSpeakerConnectionAsync",
        "OPENING",
        "OPENED",
        "CLOSING",
        "CLOSED",
        "Loo5",
        "not resolved statically",
    ):
        assert literal in doc, literal

    codec_row = next(row for row in doc.splitlines() if row.startswith("| Talk codec |"))
    assert "UNVERIFIED" in codec_row


def test_inventory_rows_all_carry_citations_and_unverified_markers() -> None:
    """TR-4: every inventory row cites §3, §6, §11 or §13 and is marked UNVERIFIED."""
    doc = _status()
    start = doc.index("## Confirmed speak inventory")
    end = doc.index("## Near-misses that are not speak")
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
        assert any(cite in row for cite in ("§3", "§6", "§11", "§13")), row
        assert "UNVERIFIED" in row, row


def test_status_record_declares_two_independent_lane_verdicts() -> None:
    """TR-5: the Agora and HL lanes are separate NO-GO rows with separate blockers."""
    doc = _status()

    assert "The two verdicts are independent" in doc
    assert _MODERN_VERDICT_ROW in doc
    assert _LEGACY_VERDICT_ROW in doc


def test_status_record_selects_the_none_media_stack() -> None:
    """TR-6: all three candidates are evaluated and `none` is selected."""
    doc = _status()

    assert "**Decision:** **NO-GO**" in doc
    assert "| `Agora Linux SDK` bridge | **REJECTED** |" in doc
    assert "| `gwell P2P` / TUTK pass-through | **REJECTED** |" in doc
    assert "| go2rtc publish / RTSP backchannel | **REJECTED** |" in doc
    assert "| `none` (chosen) | **SELECTED** |" in doc
    assert "not adopted" in doc


def test_status_record_states_the_effort_estimate() -> None:
    """TR-7: the effort estimate separates the media gate from the feature work."""
    doc = _status()

    for literal in (
        "3-5 weeks",
        "1-1.5 weeks",
        "2.5-4 weeks",
        "5.5-9 weeks",
        "Total after the media gate",
        "Total including the media gate",
    ):
        assert literal in doc, literal


def test_status_record_pins_the_future_talk_contract() -> None:
    """TR-8: a future talk lane joins the existing audited vertical."""
    doc = _status()

    for literal in (
        "AudioTalkPort",
        "AudioTalkService",
        "WyzeAgoraTalkAdapter",
        "TalkMediaTransport",
        "runtime_checkable",
        "ports/egress.py",
        "domain/audio_talk_service.py",
        "start_talk",
        "stop_talk",
        "publish_mic",
        "unpublish_mic",
        "build_wyze_talk_adapter",
        "agora_talk",
        "talk_adapters",
        "/api/cameras/{camera_id}/talk",
        "wyze_talk_start",
        "wyze_talk_stop",
        "No port is added speculatively",
    ):
        assert literal in doc, literal


def test_status_record_pins_the_push_to_talk_lifecycle() -> None:
    """TR-9: the state machine and its invariants are named."""
    doc = _status()

    for literal in (
        "IDLE",
        "REQUESTING",
        "TALKING",
        "STOPPING",
        "OCCUPIED",
        "exactly one talk session per camera",
        "paired",
        "stop tracks",
        "no mic capture starts before the camera acknowledges",
        "another viewer is talking",
    ):
        assert literal in doc, literal


def test_status_record_specifies_capability_gating_and_hidden_contract() -> None:
    """TR-10: per-model gating and hidden/disabled degradation are specified."""
    doc = _status().lower()

    for literal in (
        "per-model",
        "talk_enabled",
        "default false",
        "wyzeconfig.agora_talk",
        "supported: false",
        "501",
        "hidden",
        "disabled",
        "no retry",
        "no error spam",
    ):
        assert literal in doc, literal


def test_status_record_forbids_cross_vendor_inference() -> None:
    """TR-11: no Ring talk or Wyze device-management evidence is transplanted."""
    doc = _status()

    for literal in (
        "No cross-vendor inference",
        "mic_enable",
        "mic_overridden",
        "#132",
        "wyze_native.py::_run_action",
        "Ring",
    ):
        assert literal in doc, literal


def test_no_executable_wyze_talk_surface_exists(tmp_path: Path) -> None:
    """TR-12: no talk adapter, literal, config field or route was added to the app."""
    for adapter in _FORBIDDEN_ADAPTERS:
        assert not (_LOOKOUT_ROOT / "adapters" / adapter).exists(), adapter

    for path in _LOOKOUT_ROOT.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for literal in _FORBIDDEN_SOURCE_LITERALS:
            assert literal not in source, (path, literal)

    assert "talk_enabled" not in CameraConfig.model_fields
    assert "speak_enabled" not in CameraConfig.model_fields
    assert "agora_talk" not in WyzeConfig.model_fields
    assert CameraConfig.model_fields["ptz_enabled"].default is False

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


def test_status_record_and_fixture_contain_no_secrets_or_captured_bodies() -> None:
    """TR-13: no token material, no captured body, no real-account identifier."""
    doc = _status()
    text = _FIXTURE.read_text(encoding="utf-8")

    assert "Captured frames and bodies are not committed" in doc
    assert "<device_id>" in doc
    for body in (doc, text):
        for forbidden in (
            "Bearer ",
            "access_token",
            "refresh_token",
            "eyJ",
            "sig=",
            "```json",
        ):
            assert forbidden not in body, forbidden
        assert not re.search(r"(?<!\d)\d{8,}(?!\d)", body), "8+ digit run"


def test_synthetic_fixture_pins_shape_only() -> None:
    """TR-14: the fixture records field names and types only, never a value."""
    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))

    assert payload["synthetic"] is True
    assert payload["issue"] == 73
    assert len(payload["frames"]) == 3
    labels = [frame["label"] for frame in payload["frames"]]
    assert labels == ["speak-enable", "speak-ack", "speaker-state"], labels
    for frame in payload["frames"]:
        assert frame["status"] == "UNVERIFIED", frame["label"]
        assert "§6" in frame["evidence"], frame["label"]
    assert payload["frames"][0]["fields"]["params.status"] == "str:ENABLED"
    assert payload["frames"][1]["fields"]["result"] == "int:UNVERIFIED"
    assert payload["frames"][2]["fields"]["event"] == "str:SPEAKER_CONTROL_STATE"


def test_protocol_notes_link_the_speak_record() -> None:
    """TR-15: §6 and §15.4 carry the additive speak decision."""
    notes = _NOTES.read_text(encoding="utf-8")

    assert "Speak go/no-go (#73)" in notes
    assert "wyze-speak-status.md" in notes
    assert "SpeakerControlCameraProperty.SpeakerStatus" in notes
    assert "**Decision (#73).**" in notes
    assert "NO-GO" in notes
