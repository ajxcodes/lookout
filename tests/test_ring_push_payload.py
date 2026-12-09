"""Offline tests for the inert Ring OS push-notification payload parser."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from lookout.adapters.ring_push_payload import (
    CHANNEL_MAPPINGS,
    EGRESS_EVENT_TYPES,
    AndroidConfig,
    ChannelMapping,
    KnownChannel,
    MappingConfidence,
    ParseWarning,
    PayloadVersion,
    PushRepresentation,
    PushTransport,
    UiStyle,
    category_hint,
    channel_mapping,
    egress_event_types,
    normalise_channel_id,
    parse_push_payload,
    to_camera_event,
)
from lookout.domain.models import EventCategory, ThreatLevel

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_push"
_DOCS = Path(__file__).parent.parent / "docs" / "reverse-engineering"
_REPO_ROOT = Path(__file__).parent.parent
_MODULE_PATH = _REPO_ROOT / "src" / "lookout" / "adapters" / "ring_push_payload.py"
_SIGNATURE = "SYNTHETIC-NOT-A-REAL-SIGNATURE"
_SNAPSHOT_URL = "https://media.example.invalid/snapshot.jpg?signature=" + _SIGNATURE

_FORBIDDEN_IMPORT_PREFIXES = (
    "firebase_admin",
    "firebase_messaging",
    "com.amazon",
    "ring_doorbell",
    "httpx",
    "lookout.adapters.ring_evm",
    "lookout.adapters.ring_native",
    "lookout.config",
)

_EXCLUDE_FROM_PARITY = {"representation", "transport", "version", "schema_version", "extra"}


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
    return data


def _parsed_flat() -> Any:
    return parse_push_payload(_fixture("flat_fcm_motion.json"))


def test_flat_fixture_parses_every_documented_field() -> None:
    """TR-7: every flat §11.2 field lands on the typed model."""
    parsed = _parsed_flat()

    assert parsed.representation is PushRepresentation.FLAT
    assert parsed.schema_version is PayloadVersion.TWO_PHASE_5
    assert parsed.android_config.notification_channel == "RING_MOTION_NOTIFICATION_CHANNEL"
    assert parsed.analytics.server_correlation_id == "SYNTHETIC-NOT-A-REAL-CORRELATION-ID"
    assert parsed.img.snapshot_uuid == "SYNTHETIC-NOT-A-REAL-SNAPSHOT-UUID"
    assert parsed.data.id == "SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1"
    assert parsed.analytics.sent_at_datetime() is not None
    assert parsed.analytics.triggered_at_datetime() is not None


def test_nested_fixture_parses_camel_case_fields() -> None:
    """TR-8: the nested PushData form maps camelCase onto the same models."""
    parsed = parse_push_payload(_fixture("nested_adm_ding.json"))

    assert parsed.representation is PushRepresentation.NESTED
    assert parsed.android_config.ui_style is UiStyle.FULLSCREEN
    assert parsed.navigation.external is True
    assert parsed.data.product_name == "Synthetic Doorbell"
    assert parsed.analytics.mini_category == "synthetic-mini"
    assert parsed.data.device == {"id": "SYNTHETIC-NOT-A-REAL-DEVICE", "kind": "doorbell"}


def test_representation_is_detected_structurally_not_from_version() -> None:
    """TR-9: shape, not the version string, selects the representation."""
    nested = parse_push_payload({"version": "2.0.0", "android_config": {"title": "x"}})
    flat = parse_push_payload({"version": "2.4.0", "android_config:title": "x"})

    assert nested.representation is PushRepresentation.NESTED
    assert flat.representation is PushRepresentation.FLAT


def test_flat_and_nested_forms_agree_on_shared_fields() -> None:
    """TR-10: both representations converge on one typed model."""
    flat = parse_push_payload(
        {
            "version": "2.4.0",
            "android_config:title": "Synthetic title",
            "android_config:channel": "RING_MOTION_NOTIFICATION_CHANNEL",
            "analytics:server_id": "SYNTHETIC-NOT-A-REAL-SERVER-ID",
            "img:snapshot_url": _SNAPSHOT_URL,
            "data:id": "SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1",
        }
    )
    nested = parse_push_payload(
        {
            "version": "2.4.0",
            "androidConfig": {
                "title": "Synthetic title",
                "notificationChannel": "RING_MOTION_NOTIFICATION_CHANNEL",
            },
            "analyticsData": {"serverId": "SYNTHETIC-NOT-A-REAL-SERVER-ID"},
            "imgData": {"snapshotUrl": _SNAPSHOT_URL},
            "data": {"id": "SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1"},
        }
    )

    assert flat.model_dump(exclude=_EXCLUDE_FROM_PARITY) == nested.model_dump(
        exclude=_EXCLUDE_FROM_PARITY
    )


def test_unknown_flat_namespace_is_preserved_in_extra() -> None:
    """TR-11: an unobserved namespace is kept verbatim in ``extra``."""
    parsed = _parsed_flat()

    assert parsed.extra["debug:trace"] == "SYNTHETIC-NOT-A-REAL-TRACE"


def test_known_versions_map_to_payload_version() -> None:
    """TR-12: every documented version string maps to its enum member."""
    assert PayloadVersion("2.0.0") is PayloadVersion.TWO
    assert PayloadVersion("2.0.1") is PayloadVersion.TWO_PW_SUPPORT
    assert PayloadVersion("2.1.0") is PayloadVersion.TWO_PHASE_2
    assert PayloadVersion("2.2.0") is PayloadVersion.TWO_PHASE_3
    assert PayloadVersion("2.3.0") is PayloadVersion.TWO_PHASE_4
    assert PayloadVersion("2.4.0") is PayloadVersion.TWO_PHASE_5
    assert parse_push_payload({"version": "2.3.0"}).version == "2.3.0"


def test_unknown_version_stays_typed_and_still_parses_fields() -> None:
    """TR-13: an unrecognised future version cannot stop field extraction."""
    parsed = parse_push_payload(_fixture("unknown_version.json"))

    assert parsed.schema_version is PayloadVersion.UNKNOWN
    assert parsed.version == "9.9.9"
    assert parsed.warnings == (ParseWarning.UNKNOWN_VERSION,)
    assert parsed.android_config.title == "Synthetic motion at the front door"


def test_missing_and_non_string_versions_are_typed_unknown() -> None:
    """TR-14: missing, empty and non-string versions warn instead of raising."""
    missing = parse_push_payload({"android_config:title": "x"})
    integer = parse_push_payload({"version": 3})
    empty = parse_push_payload({"version": ""})

    assert ParseWarning.MISSING_VERSION in missing.warnings
    assert ParseWarning.UNKNOWN_VERSION in integer.warnings
    assert ParseWarning.MISSING_VERSION in empty.warnings
    for result in (missing, integer, empty):
        assert result.schema_version is PayloadVersion.UNKNOWN


def test_non_mapping_and_invalid_json_inputs_never_raise() -> None:
    """TR-15: every bad input shape becomes a typed warning, never an exception."""
    assert ParseWarning.NOT_A_MAPPING in parse_push_payload(None).warnings
    assert ParseWarning.NOT_A_MAPPING in parse_push_payload("[1, 2]").warnings
    malformed = (_FIXTURES / "malformed.json").read_text(encoding="utf-8")
    assert ParseWarning.NOT_A_MAPPING in parse_push_payload(malformed).warnings
    assert ParseWarning.INVALID_JSON in parse_push_payload("{not json").warnings
    assert ParseWarning.PARSE_FAILED in parse_push_payload(_BrokenMapping()).warnings


def test_invalid_fields_are_salvaged_per_field() -> None:
    """TR-16: a bad namespace/field loses only that value, never the payload."""
    parsed = parse_push_payload(
        {
            "analytics": "oops",
            "android_config": {"title": "Synthetic title", "notification_count": "many"},
        }
    )

    assert "analytics" in parsed.failed_namespaces
    assert ParseWarning.INVALID_NAMESPACE in parsed.warnings
    assert "android_config.notification_count" in parsed.failed_fields
    assert ParseWarning.INVALID_FIELD in parsed.warnings
    assert parsed.android_config.title == "Synthetic title"


def test_known_channels_normalise_across_observed_id_forms() -> None:
    """TR-17: channel ids normalise across the observed spellings."""
    assert normalise_channel_id("RING_MOTION_NOTIFICATION_CHANNEL") is KnownChannel.MOTION
    assert (
        normalise_channel_id("RING_ALARM_CRITICAL_NOTIFICATION_CHANNEL")
        is KnownChannel.ALARM_CRITICAL
    )
    assert normalise_channel_id("ring_ding") is KnownChannel.DING
    assert normalise_channel_id("Miscellaneous") is KnownChannel.MISCELLANEOUS


def test_channel_table_covers_every_observed_name_with_confidence() -> None:
    """TR-18: exactly one confidence-labelled row per observed channel."""
    assert set(CHANNEL_MAPPINGS) == set(KnownChannel)
    for mapping in CHANNEL_MAPPINGS.values():
        assert isinstance(mapping, ChannelMapping)
        assert isinstance(mapping.confidence, MappingConfidence)
    assert CHANNEL_MAPPINGS[KnownChannel.MOTION].egress == frozenset({"motion"})
    assert CHANNEL_MAPPINGS[KnownChannel.ALARM].egress == frozenset()


def test_unmapped_channel_falls_back_safely() -> None:
    """TR-19: unknown and absent channels produce no mapping and no egress."""
    payload = parse_push_payload(
        {"android_config:channel": "nope", "android_config:category": "nope"}
    )

    assert channel_mapping("RING_UNKNOWN_NOTIFICATION_CHANNEL") is None
    assert channel_mapping(None) is None
    assert egress_event_types(payload) == frozenset()


def test_category_hint_maps_only_confirmed_semantics() -> None:
    """TR-20: token matching prevents accidental substring categories."""
    assert category_hint("person") is EventCategory.UNKNOWN_VISITOR
    assert category_hint("package") is EventCategory.PACKAGE_EVENT
    assert category_hint("courier") is EventCategory.COURIER_DELIVERY
    assert category_hint("vehicle") is EventCategory.VEHICLE
    assert category_hint("cat") is EventCategory.ANIMAL_WILDLIFE
    assert category_hint("motion") is EventCategory.ABSTAINED
    assert category_hint("category") is EventCategory.ABSTAINED


def test_egress_event_types_stay_within_existing_vocabulary() -> None:
    """TR-21: egress hints use only the existing classify_event_types values."""
    motion = parse_push_payload({"android_config:channel": "RING_MOTION_NOTIFICATION_CHANNEL"})
    ding = parse_push_payload({"android_config:channel": "RING_DING_NOTIFICATION_CHANNEL"})
    person = parse_push_payload({"android_config:category": "person"})

    assert EGRESS_EVENT_TYPES == frozenset({"motion", "ding", "person", "sound"})  # noqa: SIM300
    assert egress_event_types(motion) == frozenset({"motion"})
    assert egress_event_types(ding) == frozenset({"ding"})
    assert egress_event_types(person) == frozenset({"person"})


def test_camera_event_mapping_uses_existing_fields() -> None:
    """TR-22: the mapper uses only existing CameraEvent fields."""
    event = to_camera_event(
        _parsed_flat(),
        camera_id="front_door",
        event_id="SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1",
        snapshot_uri="media/ring/synthetic-push.jpg",
        media_uri="media/ring/synthetic-push.mp4",
    )

    assert event.id == "ring-push-SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1"
    assert event.camera_id == "front_door"
    assert event.category is EventCategory.ABSTAINED
    assert event.threat_level is ThreatLevel.LOW
    assert event.snapshot_uri == "media/ring/synthetic-push.jpg"
    assert event.media_uri == "media/ring/synthetic-push.mp4"
    assert event.metadata["source"] == "ring_push"
    assert event.metadata["push_media"] == {
        "snapshot_available": True,
        "animation_available": True,
    }
    assert event.metadata["push_reference"] == "SYNTHETIC-NOT-A-REAL-SERVER-ID"


def test_remote_snapshot_url_never_becomes_a_local_media_field() -> None:
    """TR-23: a remote URL is discarded from local media fields."""
    event = to_camera_event(
        _parsed_flat(),
        camera_id="front_door",
        event_id="SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1",
        snapshot_uri="https://media.example.invalid/snapshot.jpg",
        media_uri="https://media.example.invalid/animation.mp4",
    )

    assert event.snapshot_uri is None
    assert event.media_uri is None
    assert event.metadata["push_media"]["snapshot_available"] is True


def test_camera_event_metadata_carries_no_credentials() -> None:
    """TR-24: redaction happens before metadata is built."""
    event = to_camera_event(
        _parsed_flat(),
        camera_id="front_door",
        event_id="SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1",
        snapshot_uri="media/ring/synthetic-push.jpg",
    )
    serialised = json.dumps(event.metadata)

    assert "signature=" not in serialised
    assert "SYNTHETIC-NOT-A-REAL-TOKEN" not in serialised
    assert "Bearer " not in serialised
    assert event.metadata["push"]["img"]["snapshot_url"] == (
        "https://media.example.invalid/snapshot.jpg"
    )
    assert "event_id" not in event.metadata
    assert "kind" not in event.metadata


def test_camera_event_requires_explicit_camera_and_event_ids() -> None:
    """TR-25: the caller supplies both identifiers; empty ids are rejected."""
    payload = _parsed_flat()

    with pytest.raises(TypeError):
        to_camera_event(payload, camera_id="front_door")  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        to_camera_event(payload, camera_id="", event_id="e")
    with pytest.raises(ValueError):
        to_camera_event(payload, camera_id="front_door", event_id="")


def test_module_imports_no_push_sdk_or_sibling_adapter() -> None:
    """TR-26: no FCM/ADM, Amazon Identity, httpx or sibling-adapter import."""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"))
    offending: list[str] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        for name in names:
            if any(
                name == prefix or name.startswith(f"{prefix}.")
                for prefix in _FORBIDDEN_IMPORT_PREFIXES
            ):
                offending.append(name)

    assert offending == []


def test_fixtures_are_synthetic_and_free_of_credentials() -> None:
    """TR-27: fixtures stay synthetic, host-bounded and token-free."""
    text = "\n".join(path.read_text(encoding="utf-8") for path in sorted(_FIXTURES.glob("*.json")))

    hosts = set(re.findall(r"https?://([^/\s\"']+)", text))
    offending = [
        token
        for token in ("eyJ", "Bearer ", "refresh_token=", "synthetic-access-token")
        if token in text
    ]

    assert hosts == {"media.example.invalid", "app.example.invalid"}
    assert offending == []


def test_status_document_records_research_only_and_token_scope() -> None:
    """TR-28: the research record carries the disposition and token scope."""
    doc = (_DOCS / "ring-push-payload-status.md").read_text(encoding="utf-8")

    assert (
        all(
            literal in doc.lower()
            for literal in (
                "research-only",
                "no version-to-format mapping",
                "#67",
                "amazon identity",
                "not reproducible",
                "evm polling remains authoritative",
            )
        )
        is True
    )


def test_protocol_notes_link_the_push_parser_to_issue_86() -> None:
    """TR-29: the §11 integration notes point at #86, not the Wyze issue."""
    doc = (_DOCS / "ring-protocol-notes.md").read_text(encoding="utf-8")

    assert "#85" not in doc
    assert doc.count("#86") >= 2


def test_transport_is_explicit_and_never_inferred() -> None:
    """TR-30: transport comes from the caller only."""
    assert parse_push_payload({}, transport="ADM").transport is PushTransport.ADM
    assert parse_push_payload({}, transport="fcm").transport is PushTransport.FCM
    assert parse_push_payload({}, transport="bogus").transport is PushTransport.UNKNOWN
    assert parse_push_payload({}).transport is PushTransport.UNKNOWN


class _BrokenMapping(Mapping[str, Any]):
    """A Mapping whose ``items()`` raises, pinning the parser's final guard."""

    def __getitem__(self, key: str) -> Any:
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0

    def items(self) -> Any:
        raise RuntimeError("synthetic broken mapping")


def test_android_config_defaults_are_inert() -> None:
    """The default sub-model carries no channel, category or title."""
    config = AndroidConfig()

    assert config.title is None
    assert config.notification_channel is None
    assert config.ui_style is UiStyle.UNKNOWN


def test_sent_at_datetime_accepts_epoch_seconds_and_milliseconds() -> None:
    """Epoch seconds and milliseconds both decode; garbage returns ``None``."""
    seconds = parse_push_payload({"analytics:sent_at": 1767225600})
    millis = parse_push_payload({"analytics:sent_at": 1767225600000})
    garbage = parse_push_payload({"analytics:sent_at": "not-a-date"})

    assert seconds.analytics.sent_at_datetime() is not None
    assert millis.analytics.sent_at_datetime() is not None
    assert seconds.analytics.sent_at_datetime() == millis.analytics.sent_at_datetime()
    assert garbage.analytics.sent_at_datetime() is None


def test_push_camera_event_carries_native_identity() -> None:
    """TR-9: a push-mapped CameraEvent carries Ring native identity without changing its id."""
    event_id = "SYNTHETIC-NOT-A-REAL-PUSH-EVENT-1"
    event = to_camera_event(_parsed_flat(), camera_id="front_door", event_id=event_id)

    assert event.native_provider == "ring"
    assert event.native_event_id == event_id
    assert event.id == f"ring-push-{event_id}"
