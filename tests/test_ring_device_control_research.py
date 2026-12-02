"""Contract tests for the #84 chimes / siren / lights research record.

The issue is research + go/no-go: these tests pin the recovered inventory, the
NO-GO decision, the future capability-gating and port/audit reuse contracts, the
redaction rule, and — most importantly — that **no** executable chime/siren/light
surface exists in ``src/lookout``. Nothing here performs a network call.
"""

from __future__ import annotations

import re
from pathlib import Path

from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, StorageConfig

_REPO_ROOT = Path(__file__).parent.parent
_DOCS = _REPO_ROOT / "docs" / "reverse-engineering"
_STATUS = _DOCS / "ring-chimes-siren-lights-status.md"
_NOTES = _DOCS / "ring-protocol-notes.md"
_LOOKOUT_ROOT = _REPO_ROOT / "src" / "lookout"

_CHIME_PATHS = (
    "clients_api/chimes/{device_id}/play_sound",
    "clients_api/chimes/{device_id}/do_not_disturb",
)
_LINK_PATHS = (
    "clients_api/chimes/{chimeId}/doorbots/{doorbellId}/chime_doorbot_link",
    "clients_api/chimes/{chimeId}/linked_doorbots",
    "clients_api/doorbots/{chimeId}/linked_chimes",
)
_DING_CALL_PATH = "notification_settings/v1/doorbots/{device_id}/ding_call"


def _status() -> str:
    return _STATUS.read_text(encoding="utf-8")


def test_status_record_lists_confirmed_endpoints_with_citations() -> None:
    """TR-1: every confirmed path, the source class and both section citations."""
    doc = _status()

    for path in (*_CHIME_PATHS, *_LINK_PATHS, _DING_CALL_PATH):
        assert path in doc, path
    assert "DeviceModelClientsApi" in doc
    assert "§3.4" in doc
    assert "§10.2" in doc
    assert "Verbs confirmed: POST for both chime command paths" in doc


def test_status_record_marks_siren_and_lights_unverified() -> None:
    """TR-2: siren and lights are explicitly recorded as not recovered."""
    doc = _status()

    assert "No siren or light control endpoint was recovered" in doc
    assert "| Siren | — | **none recovered** |" in doc
    assert "| Lights | — | **none recovered** |" in doc


def test_status_record_declares_no_go_for_command_wiring() -> None:
    """TR-3: the decision is NO-GO and every request body stays unverified."""
    doc = _status()

    assert "**Decision:** **NO-GO**" in doc
    command_rows = [
        line
        for line in doc.splitlines()
        if line.startswith("| ") and line.endswith(" |") and "`POST`" in line
    ]
    assert command_rows, "no command rows found"
    for row in command_rows:
        assert row.rstrip().endswith("| **UNVERIFIED** |"), row
    assert (
        "Every request body and every response envelope in this document is **UNVERIFIED**" in doc
    )
    assert "Request body shape | _pending_" in doc


def test_status_record_specifies_capability_gating_and_hidden_behaviour() -> None:
    """TR-4: per-model gating and hidden/disabled degradation are specified."""
    doc = _status().lower()

    for literal in (
        "supported: false",
        "501",
        "hidden",
        "disabled",
        "ringconfig.ring_device_control",
        "default false",
        "no retry",
        "per-model",
    ):
        assert literal in doc, literal


def test_status_record_pins_port_and_audit_reuse_contract() -> None:
    """TR-5: the future implementation joins the typed port and audited service."""
    doc = _status()

    for literal in (
        "DeviceControlPort",
        "runtime_checkable",
        "ports/egress.py",
        "PtzControlService",
        "_audit",
        "ring_chime_play",
        "ring_chime_dnd_set",
        "No ad-hoc command API",
    ):
        assert literal in doc, literal


def test_no_executable_chime_siren_light_surface_exists(tmp_path: Path) -> None:
    """TR-6: no command literal, adapter, or route was added to the app."""
    for path in _LOOKOUT_ROOT.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "play_sound" not in source, path
        assert "do_not_disturb" not in source, path

    assert not (_LOOKOUT_ROOT / "adapters" / "ring_device_control.py").exists()

    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "media"),
            database_path=str(tmp_path / "lookout.db"),
        )
    )
    app = create_app(config=config, config_path=tmp_path / "config.yaml")
    offenders = [
        route
        for route in app.openapi()["paths"]
        if any(token in route.lower() for token in ("chime", "siren", "light"))
    ]
    assert offenders == [], offenders


def test_status_record_contains_no_secrets_or_captured_bodies() -> None:
    """TR-7: no token material, no captured body, no real-account identifier."""
    doc = _status()

    assert "Captured request/response bodies are not committed" in doc
    assert "<device_id>" in doc
    for forbidden in ("Bearer ", "refresh_token=", "access_token", "RINGTOKEN", "sig=", "```json"):
        assert forbidden not in doc, forbidden
    assert not re.search(r"(?<!\d)\d{8,}(?!\d)", doc), "8+ digit run in record"


def test_protocol_notes_record_chime_family_and_missing_siren_lights() -> None:
    """TR-8: the protocol notes resolve the citations to real protocol facts."""
    notes = _NOTES.read_text(encoding="utf-8")

    for path in (*_CHIME_PATHS, *_LINK_PATHS, _DING_CALL_PATH):
        assert path in notes, path
    assert "DeviceModelClientsApi" in notes
    assert "No siren or light control endpoint was recovered" in notes
