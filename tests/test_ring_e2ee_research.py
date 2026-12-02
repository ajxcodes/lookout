"""Contract tests for the #79 Ring E2EE (Cerulean) research record.

The issue is research + go/no-go: these tests pin the decision record's protocol
analysis, its confidence markers, the split NO-GO/GO decision, the redaction
rule, and the protocol-notes alignment. Three further tests prove the **already
shipped** ``isE2ee`` skip against the committed redacted EVM media fixture, and
one proves that no Cerulean/CKMS dependency, native library, key-handling source
or E2EE route exists. Nothing here touches the network or uses a credential.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from lookout.adapters.ring_evm import RingEvmClient, RingEvmEvent
from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, RingConfig, StorageConfig

_REPO_ROOT = Path(__file__).parent.parent
_DOCS = _REPO_ROOT / "docs" / "reverse-engineering"
_STATUS = _DOCS / "ring-e2ee-status.md"
_NOTES = _DOCS / "ring-protocol-notes.md"
_LOOKOUT_ROOT = _REPO_ROOT / "src" / "lookout"
_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "ring_evm" / "history_events.json"

_E2EE_EVENT_ID = "synthetic-event-0002"
_MEDIA_HOST = "media.example.invalid"
_SIGNATURE = "SYNTHETIC-NOT-A-REAL-SIGNATURE"
_SYNTHETIC_TOKEN = "synthetic-access-token"

_NO_GO_ROWS = (
    "| Cloud recording decryption | NO-GO |",
    "| Live E2EE decoding | NO-GO |",
    "| `share_keys` key exchange | NO-GO |",
    "| Shipped `isE2ee` detect-and-skip | GO |",
)

_FORBIDDEN_SECRETS = (
    "Bearer ",
    "access_token",
    "refresh_token",
    "-----BEGIN",
    "sig=",
    "AKIA",
    "RINGTOKEN",
)

_FORBIDDEN_DEPENDENCY_LITERALS = ("cerulean", "ckms", "greco", "secureframe", "amzn")

_FORBIDDEN_SOURCE_LITERALS = (
    "cerulean",
    "ckms",
    "greco",
    "secureframe",
    "keysPayload",
    "grecoVersion",
    "share_keys",
    "encryptionkey",
    "CredentialRequestProvider",
    "EncryptionCekManagerImpl",
)


def _status() -> str:
    return _STATUS.read_text(encoding="utf-8")


def _fixture_events() -> list[dict[str, Any]]:
    payload: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert payload["synthetic"] is True
    events: list[dict[str, Any]] = payload["events"]
    return events


def _e2ee_events() -> list[dict[str, Any]]:
    return [
        event
        for event in _fixture_events()
        if any(media.get("isE2ee") is True for media in event.get("media", []))
    ]


def _e2ee_event() -> RingEvmEvent:
    events = _e2ee_events()
    assert len(events) == 1, "the fixture must carry exactly one E2EE event"
    return RingEvmEvent.model_validate(events[0])


# ---------------------------------------------------------------------------
# TR-1 .. TR-7, TR-12 — decision-record and protocol-notes contracts
# ---------------------------------------------------------------------------


def test_status_record_covers_key_delivery_decryption_share_keys_and_media_plane() -> None:
    """TR-1: every required protocol area and evidence citation is present."""
    doc = _status()

    for literal in (
        "com.amazon.cerulean",
        "libceruleancore.so",
        "libsecureframe.so",
        "libamzn_greco_core.so",
        "auth/mobile/encryptionkey",
        "account/e2ee/",
        "account_settings/e2ee",
        "CredentialRequestProvider",
        "EncryptionCekManagerImpl",
        "KeyDelivery",
        "WebRtcEncrypted",
        "CloudWebRtcEncrypted",
        "share_keys",
        "keysPayload",
        "grecoVersion",
        "go2rtc",
        "isE2ee",
        "**Overall confidence:** medium",
        "## Key delivery",
        "## Media decryption",
        "## `share_keys`",
        "## go2rtc and WebRTC implications",
        "history_events.json:68",
        "ring-evm-history-status.md",
        "test_evm_fetch_media_skips_e2ee_without_an_http_request",
        "test_poll_events_skips_e2ee_media_with_clear_log",
        "e2ee_primary_media=None",
        "http_calls=0",
    ):
        assert literal in doc, literal


def test_status_record_marks_every_protocol_claim_with_a_confidence_marker() -> None:
    """TR-2: every claim row carries high / medium / low, and all three appear."""
    rows = [line for line in _status().splitlines() if re.match(r"^\| E[0-9]+ \|", line)]
    assert len(rows) >= 8, rows

    markers: set[str] = set()
    for row in rows:
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        assert len(cells) >= 3, row
        assert cells[2] in {"high", "medium", "low"}, row
        markers.add(cells[2])

    assert markers == {"high", "medium", "low"}, markers


def test_status_record_declares_split_no_go_and_links_parent_issue() -> None:
    """TR-3: the split decision, the parent link and the exact NO-GO/GO rows."""
    doc = _status()

    for literal in (
        "**Decision:** **NO-GO**",
        "**Parent:** #67",
        "This record is the rationale linked from #67 when #79 closes.",
    ):
        assert literal in doc, literal
    assert "no implementation sub-issue" in doc.lower()

    for row in _NO_GO_ROWS:
        assert row in doc, row


def test_status_record_rules_out_a_purely_local_playback_key_path() -> None:
    """TR-4: the AP-mode surface is provisioning, not a local decryption path."""
    doc = _status().lower()

    for literal in (
        "no purely local decryption path",
        "192.168.240.1",
        "e2ee/status",
        "e2ee/certificate",
        "e2ee/enrollment",
        "provisioning",
        "not cloud playback",
    ):
        assert literal in doc, literal


def test_status_record_documents_go2rtc_webrtc_skip_contract_and_76_ownership() -> None:
    """TR-5: the shipped skip contract and the #76 clip-download ownership."""
    doc = _status()
    lowered = doc.lower()

    assert "plan_live_source" in doc
    assert 'metadata["e2ee_skipped"]' in doc
    assert "#76" in doc
    assert "does not exist" in doc
    for literal in ("e2ee_unsupported", "go2rtc", "snapshot", "webrtc"):
        assert literal in lowered, literal


def test_status_record_contains_no_key_material_or_captured_secrets() -> None:
    """TR-6: the record states the redaction rule and carries no secret value."""
    doc = _status()

    assert "No encryption keys, tokens, or captured key material are committed." in doc
    assert "<device_id>" in doc
    for forbidden in _FORBIDDEN_SECRETS:
        assert forbidden not in doc, forbidden
    assert "```json" not in doc
    assert re.search(r"\b[0-9a-fA-F]{32,}\b", doc) is None


def test_status_record_states_flip_conditions_and_prohibitions() -> None:
    """TR-7: the flip conditions, capture protocol and prohibitions are recorded."""
    doc = _status()

    for literal in (
        "## Operator capture protocol",
        "## Open questions",
        "throwaway account",
        "What would flip the decision",
        "redacted live capture",
        "legal review",
        "Linux-container-viable",
        "No Cerulean/CKMS dependency",
        "No key handling",
    ):
        assert literal in doc, literal


def test_protocol_notes_align_with_shipped_skip_and_link_decision_record() -> None:
    """TR-12: the stale §10.2 row is corrected and the record is linked."""
    notes = _NOTES.read_text(encoding="utf-8")

    assert "No E2EE handling" not in notes
    for literal in (
        "`isE2ee` is detected and skipped before download",
        "ring-e2ee-status.md",
        "NO-GO",
        "e2ee_unsupported",
    ):
        assert literal in notes, literal


# ---------------------------------------------------------------------------
# TR-8 .. TR-10 — the shipped isE2ee skip, proven against the golden fixture
# ---------------------------------------------------------------------------


def test_e2ee_fixture_event_has_no_downloadable_primary_media() -> None:
    """TR-8: the fixture's E2EE event has no primary media, but keeps its URL."""
    events = _e2ee_events()

    assert len(events) == 1, [event.get("eventId") for event in events]
    assert events[0]["eventId"] == _E2EE_EVENT_ID

    event = _e2ee_event()
    assert event.event_id == _E2EE_EVENT_ID
    assert event.media[0].is_e2ee is True
    assert event.primary_media() is None

    url = event.media[0].url
    assert url is not None
    assert _MEDIA_HOST in url
    assert _SIGNATURE in url


async def test_e2ee_fixture_media_is_skipped_without_any_http_request() -> None:
    """TR-9: fetch_media returns e2ee_unsupported before any network call."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("E2EE media must not trigger an HTTP request")

    event = _e2ee_event()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = RingEvmClient(RingConfig(), access_token=_SYNTHETIC_TOKEN, client=http)
    try:
        probe = await client.fetch_media(event.media[0])
    finally:
        await http.aclose()

    assert probe.reason == "e2ee_unsupported"
    assert probe.usable is False
    assert probe.content is None
    assert calls == []


def test_e2ee_fixture_event_mapping_records_unavailable_media_and_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-10: event mapping is URL-free and logs the fixed E2EE reason once."""
    event = _e2ee_event()
    adapter = RingNativeAdapter(config=RingConfig(refresh_token=_SYNTHETIC_TOKEN))
    caplog.set_level(logging.INFO)

    payload = adapter._map_evm_event("front_door", event)

    assert payload is not None
    assert payload["metadata"]["media"] == {"available": False}
    assert adapter._evm_media_cache == {}
    assert _E2EE_EVENT_ID in caplog.text
    assert "e2ee_unsupported" in caplog.text

    for haystack in (caplog.text, str(payload)):
        assert _MEDIA_HOST not in haystack
        assert _SIGNATURE not in haystack


# ---------------------------------------------------------------------------
# TR-11 — the forbidden surface is absent
# ---------------------------------------------------------------------------


def test_no_cerulean_dependency_native_library_or_key_handling_exists(
    tmp_path: Path,
) -> None:
    """TR-11: no Cerulean/CKMS dependency, native library, key handling or route."""
    pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    for literal in _FORBIDDEN_DEPENDENCY_LITERALS:
        assert literal not in pyproject, literal

    # Case-sensitive on purpose: "greco" is absent, while a case-insensitive match
    # would hit "ContinuousRecordingRecorder" (``gReco``) and fail spuriously.
    for path in _LOOKOUT_ROOT.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for literal in _FORBIDDEN_SOURCE_LITERALS:
            assert literal not in source, f"{literal} in {path}"

    assert list(_LOOKOUT_ROOT.rglob("*.so")) == []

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
        if any(
            token in route.lower() for token in ("e2ee", "cerulean", "encryptionkey", "share_keys")
        )
    ]
    assert offenders == [], offenders
