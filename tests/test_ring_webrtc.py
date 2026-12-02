"""Hermetic tests for the Ring SignalR/WebRTC protocol layer.

No test touches the network, uses credentials, or opens a socket.  Transports
are fakes and every frame is either a committed synthetic fixture or an inline
literal.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from lookout.adapters.ring_auth import RingSignalingHeaders
from lookout.adapters.ring_webrtc import (
    CLIENT_MESSAGE_MODELS,
    PLAYBACK_ENTRY_POINTS,
    SERVER_MESSAGE_MODELS,
    SIGNALING_ENDPOINT,
    LiveSource,
    RingE2eeUnsupportedError,
    RingSignalingClient,
    RingSignalingError,
    SignalingProtocolError,
    SignalingSessionMachine,
    SignalingState,
    e2ee_markers,
    is_e2ee_message,
    parse_client_message,
    parse_server_message,
    plan_live_source,
    redact_frame,
    to_wire_dict,
)
from lookout.config.schema import RingConfig

_FIXTURES = Path(__file__).parent / "fixtures" / "ring_signaling"
_ROOT = Path(__file__).parent.parent
_BANNED_FIXTURE_TOKENS = ("eyJ", "Bearer ", "refresh_token=", "synthetic-access-token", "RINGTOKEN")

# Independently transcribed from ring-protocol-notes.md §4.3, never imported
# from the module under test.
_CLIENT_TYPES = (
    "live_view",
    "playback",
    "activate_session",
    "extend_stream_duration",
    "sdp",
    "ice",
    "ice_removed",
    "rpc",
    "mic_enable",
    "ping",
    "close",
    "pre_roll_request",
    "notification",
    "push_subscribe",
    "push_unsubscribe",
    "push_update",
    "push_heartbeat",
    "push_subscribe_requested_notification",
    "stream_options",
    "camera_options",
)

_SERVER_TYPES = (
    "session_created",
    "session_started",
    "stream_info",
    "stream_duration_warning",
    "sdp",
    "ice",
    "ice_restart",
    "ice_removed",
    "pong",
    "preroll_response",
    "rpc",
    "notification",
    "mic_overridden",
    "push_event",
    "push_error",
    "push_subscription_ack",
    "push_update_ack",
    "telemetry_metadata",
    "timed_metadata",
    "close",
    "malformed",
    "unknown",
)


class FakeTransport:
    """A transport fake that records calls and replays queued frames."""

    def __init__(self, incoming: list[str | bytes] | None = None) -> None:
        self.incoming: list[str | bytes] = list(incoming or [])
        self.connected: tuple[str, dict[str, str]] | None = None
        self.sent: list[str] = []
        self.closed = False

    async def connect(self, url: str, headers: Mapping[str, str]) -> None:
        self.connected = (url, dict(headers))

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def receive_text(self) -> str | bytes | None:
        if not self.incoming:
            return None
        return self.incoming.pop(0)

    async def close(self) -> None:
        self.closed = True


def _fixture(direction: str, name: str) -> dict[str, Any]:
    path = _FIXTURES / direction / f"{name}.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _variant(name: str) -> dict[str, Any]:
    path = _FIXTURES / "variants" / f"{name}.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _client_message(name: str) -> Any:
    return parse_client_message(json.dumps(_fixture("client", name)["message"]))


def _server_message(name: str) -> Any:
    return parse_server_message(json.dumps(_fixture("server", name)["message"]))


def _headers(token: str = "synthetic-access-token") -> RingSignalingHeaders:
    return RingSignalingHeaders.from_bearer_token(
        token,
        auth_type="synthetic-auth-type",
        client_id="synthetic-client-id",
        correlation_id="synthetic-correlation-id",
        user_agent="synthetic-user-agent",
    )


def _new_client(
    incoming: list[str | bytes] | None = None,
) -> tuple[RingSignalingClient, FakeTransport]:
    transport = FakeTransport(incoming)
    return RingSignalingClient(_headers(), transport), transport


def test_client_message_registry_covers_every_protocol_client_type() -> None:
    """TR-1: the client registry matches §4.3 exactly and is direction-strict."""
    assert set(CLIENT_MESSAGE_MODELS) == set(_CLIENT_TYPES)
    for message_type in _CLIENT_TYPES:
        model = CLIENT_MESSAGE_MODELS[message_type]
        assert model.model_validate({"type": message_type, "body": {}}).type == message_type
        with pytest.raises(ValidationError):
            model.model_validate({"type": "__not_a_message_type__", "body": {}})


def test_server_message_registry_covers_every_protocol_server_type() -> None:
    """TR-2: the server registry matches §4.3 exactly and stays separate."""
    assert set(SERVER_MESSAGE_MODELS) == set(_SERVER_TYPES)
    for message_type in _SERVER_TYPES:
        model = SERVER_MESSAGE_MODELS[message_type]
        assert model.model_validate({"type": message_type, "body": {}}).type == message_type
        with pytest.raises(ValidationError):
            model.model_validate({"type": "__not_a_message_type__", "body": {}})

    assert CLIENT_MESSAGE_MODELS["sdp"] is not SERVER_MESSAGE_MODELS["sdp"]
    assert CLIENT_MESSAGE_MODELS["close"] is not SERVER_MESSAGE_MODELS["close"]
    for model in CLIENT_MESSAGE_MODELS.values():
        assert "SignalingClientMessage" in repr(model.__mro__)
    for model in SERVER_MESSAGE_MODELS.values():
        assert "SignalingServerMessage" in repr(model.__mro__)


def test_every_message_type_has_a_synthetic_golden_fixture() -> None:
    """TR-3: every registered type has a synthetic, secret-free golden file."""
    for direction, registry in (
        ("client", CLIENT_MESSAGE_MODELS),
        ("server", SERVER_MESSAGE_MODELS),
    ):
        names = {path.stem for path in (_FIXTURES / direction).glob("*.json")}
        assert names == set(registry)
        for name in names:
            path = _FIXTURES / direction / f"{name}.json"
            text = path.read_text(encoding="utf-8")
            fixture = _fixture(direction, name)
            assert fixture["synthetic"] is True
            assert fixture["message"]["type"] == name
            for token in _BANNED_FIXTURE_TOKENS:
                assert token not in text, f"{path} contains {token!r}"


def test_client_fixtures_round_trip_without_losing_wire_fields() -> None:
    """TR-4: every client fixture survives parse → dump unchanged."""
    for name in _CLIENT_TYPES:
        message = _fixture("client", name)["message"]
        parsed = parse_client_message(json.dumps(message))
        assert to_wire_dict(parsed) == message


def test_server_fixtures_round_trip_without_losing_wire_fields() -> None:
    """TR-5: every server fixture survives parse → dump; explicit null survives."""
    for name in _SERVER_TYPES:
        message = _fixture("server", name)["message"]
        parsed = parse_server_message(json.dumps(message))
        assert to_wire_dict(parsed) == message

    stream_info = _fixture("server", "stream_info")["message"]
    wire = to_wire_dict(parse_server_message(json.dumps(stream_info)))
    assert "transcoding_reason" in wire["body"]
    assert wire["body"]["transcoding_reason"] is None
    assert "is_recording" not in wire["body"]


def test_camel_case_variants_parse_to_canonical_snake_case() -> None:
    """TR-6: §4.4 camelCase parses to the same model and dumps snake_case."""
    for name in ("session_created", "stream_info"):
        golden = _fixture("server", name)["message"]
        camel = _variant(f"{name}.camel")["message"]
        parsed_camel = parse_server_message(json.dumps(camel))
        parsed_golden = parse_server_message(json.dumps(golden))
        assert parsed_camel == parsed_golden
        assert to_wire_dict(parsed_camel) == golden


def test_unknown_types_and_dialog_envelopes_are_rejected() -> None:
    """TR-7: bad envelopes, unknown types, and wrong directions are rejected."""
    with pytest.raises(SignalingProtocolError) as dialog:
        parse_client_message('{"method": "synthetic_method", "body": {}}')
    assert dialog.value.kind == "unsupported_envelope"
    with pytest.raises(SignalingProtocolError) as server_dialog:
        parse_server_message('{"method": "synthetic_method", "body": {}}')
    assert server_dialog.value.kind == "unsupported_envelope"

    with pytest.raises(SignalingProtocolError) as unknown:
        parse_client_message('{"type": "not_a_real_type", "body": {}}')
    assert unknown.value.kind == "unknown_message_type"
    with pytest.raises(SignalingProtocolError) as server_unknown:
        parse_server_message('{"type": "not_a_real_type", "body": {}}')
    assert server_unknown.value.kind == "unknown_message_type"

    with pytest.raises(SignalingProtocolError) as wrong_direction:
        parse_server_message(json.dumps(_fixture("client", "live_view")["message"]))
    assert wrong_direction.value.kind == "unknown_message_type"

    with pytest.raises(SignalingProtocolError) as invalid_json:
        parse_server_message("{not-json")
    assert invalid_json.value.kind == "invalid_json"

    with pytest.raises(SignalingProtocolError) as invalid_body:
        parse_client_message('{"type": "live_view", "body": []}')
    assert invalid_body.value.kind == "invalid_body"

    assert parse_server_message(json.dumps(_fixture("server", "malformed")["message"])).type == (
        "malformed"
    )
    assert parse_server_message(json.dumps(_fixture("server", "unknown")["message"])).type == (
        "unknown"
    )


def test_session_machine_follows_created_started_stream_info_order() -> None:
    """TR-8: the documented order advances state and records the session id."""
    machine = SignalingSessionMachine()
    assert machine.state is SignalingState.CONNECTED
    assert machine.stream_info_seen is False

    machine.request(_client_message("live_view"))
    assert machine.state is SignalingState.REQUESTED

    machine.apply(_server_message("session_created"))
    assert machine.state is SignalingState.CREATED
    assert machine.session_id == "synthetic-session-0001"

    machine.apply(_server_message("session_started"))
    assert machine.state is SignalingState.STARTED
    assert machine.stream_info_seen is False

    machine.apply(_server_message("stream_info"))
    assert machine.state is SignalingState.STREAMING
    assert machine.stream_info_seen is True

    machine.apply(_server_message("stream_info"))
    assert machine.state is SignalingState.STREAMING


def test_session_machine_rejects_out_of_order_and_duplicate_messages() -> None:
    """TR-9: illegal order and duplicates raise, and close is terminal."""
    machine = SignalingSessionMachine()
    machine.request(_client_message("live_view"))
    machine.apply(_server_message("session_created"))
    with pytest.raises(SignalingProtocolError) as early_stream_info:
        machine.apply(_server_message("stream_info"))
    assert early_stream_info.value.kind == "unexpected_message"

    duplicate = SignalingSessionMachine()
    duplicate.request(_client_message("live_view"))
    duplicate.apply(_server_message("session_created"))
    with pytest.raises(SignalingProtocolError) as duplicate_created:
        duplicate.apply(_server_message("session_created"))
    assert duplicate_created.value.kind == "unexpected_message"

    early_sdp = SignalingSessionMachine()
    early_sdp.request(_client_message("live_view"))
    early_sdp.apply(_server_message("session_created"))
    early_sdp.apply(_server_message("session_started"))
    with pytest.raises(SignalingProtocolError) as sdp_before_streaming:
        early_sdp.apply(_server_message("sdp"))
    assert sdp_before_streaming.value.kind == "unexpected_message"

    closed = SignalingSessionMachine()
    closed.request(_client_message("live_view"))
    assert closed.apply(_server_message("close")) is SignalingState.CLOSED
    with pytest.raises(SignalingProtocolError) as after_close:
        closed.apply(_server_message("pong"))
    assert after_close.value.kind == "unexpected_message"


async def test_e2ee_stream_info_reports_and_skips_without_decoding(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-10: E2EE is detected, reported once, skipped, and never decoded."""
    e2ee_frame = json.dumps(
        {
            "type": "stream_info",
            "body": {
                "session_id": "synthetic-session-secret-0001",
                "url": "https://synthetic.invalid/live/e2ee",
                "isE2ee": True,
            },
        }
    )
    client, transport = _new_client(
        [
            json.dumps(_fixture("server", "session_created")["message"]),
            json.dumps(_fixture("server", "session_started")["message"]),
            e2ee_frame,
        ]
    )
    await client.open()
    await client.request_live_view(100000001, "SYNTHETIC_ENTRY_POINT")
    with (
        caplog.at_level(logging.WARNING, logger="lookout.adapters.ring_webrtc"),
        pytest.raises(RingE2eeUnsupportedError),
    ):
        await client.run_until_streaming()

    assert transport.closed is True
    assert "is_e2ee" in caplog.text
    assert "synthetic-session-secret-0001" not in caplog.text
    assert "synthetic-access-token" not in caplog.text

    for body in ({"is_e2ee": True}, {"isE2ee": True}, {"e2ee": True}):
        message = parse_server_message(json.dumps({"type": "stream_info", "body": body}))
        assert is_e2ee_message(message) is True
    encrypted = parse_server_message(
        json.dumps({"type": "session_created", "body": {"session_info": {"type": "encrypted"}}})
    )
    assert is_e2ee_message(encrypted) is True
    assert e2ee_markers({"stream_options": {"type": "E2EE"}}) == ("stream_options.type=E2EE",)

    assert plan_live_source(RingConfig(), e2ee_seen=True).kind is LiveSource.GO2RTC


async def test_client_uses_builder_headers_and_endpoint_on_fake_transport(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-11: the client connects with the exact builder headers and endpoint."""
    client, transport = _new_client()
    with caplog.at_level(logging.DEBUG, logger="lookout.adapters.ring_webrtc"):
        await client.open()

    assert transport.connected is not None
    url, sent_headers = transport.connected
    assert url == SIGNALING_ENDPOINT
    assert SIGNALING_ENDPOINT == "wss://api.prod.signalling.ring.devices.a2z.com/ws"
    assert sent_headers == _headers().as_dict()
    assert set(sent_headers) == {
        "Authorization",
        "X-Sig-API-Version",
        "X-Sig-Auth-Type",
        "X-Sig-Client-ID",
        "X-App-Correlation-ID",
        "User-Agent",
    }
    assert sent_headers["Authorization"].startswith("Bearer ")
    assert sent_headers["X-Sig-API-Version"] == "4.1"
    assert "synthetic-access-token" not in repr(client)
    assert "synthetic-access-token" not in caplog.text


async def test_live_view_and_playback_requests_build_documented_envelopes() -> None:
    """TR-12: outbound envelopes omit unset fields and playback accepts §5.2."""
    client, transport = _new_client()
    await client.open()
    await client.request_live_view(100000001, "SYNTHETIC_ENTRY_POINT")
    assert json.loads(transport.sent[-1]) == {
        "type": "live_view",
        "body": {
            "doorbot_id": 100000001,
            "entry_point": "SYNTHETIC_ENTRY_POINT",
        },
    }

    for entry_point in sorted(PLAYBACK_ENTRY_POINTS):
        playback_client, playback_transport = _new_client()
        await playback_client.open()
        await playback_client.request_playback(100000001, entry_point)
        wire = json.loads(playback_transport.sent[-1])
        assert wire["type"] == "playback"
        assert wire["body"]["doorbot_id"] == 100000001
        assert wire["body"]["entry_point"] == entry_point
        assert None not in wire["body"].values()

    with pytest.raises(SignalingProtocolError) as repeated:
        await client.request_live_view(100000001, "SYNTHETIC_ENTRY_POINT")
    assert repeated.value.kind == "unexpected_message"


def test_live_source_plan_keeps_go2rtc_default_and_snapshot_fallback() -> None:
    """TR-13: the live-source chain defaults to go2rtc, then snapshot."""
    default = plan_live_source(RingConfig())
    assert default.kind is LiveSource.GO2RTC
    assert default.reason == "webrtc_live_disabled"

    enabled = plan_live_source(RingConfig(webrtc_live=True))
    assert enabled.kind is LiveSource.WEBRTC
    assert enabled.reason == "webrtc_live_enabled"

    e2ee = plan_live_source(RingConfig(webrtc_live=True), e2ee_seen=True)
    assert e2ee.kind is LiveSource.GO2RTC
    assert e2ee.reason == "e2ee_unsupported"

    no_bridge = plan_live_source(RingConfig(webrtc_live=True), bridge_available=False)
    assert no_bridge.kind is LiveSource.SNAPSHOT
    assert no_bridge.reason == "bridge_unavailable"

    for plan in (default, enabled, e2ee, no_bridge):
        assert re.fullmatch(r"[a-z0-9_]+", plan.reason)


def test_ring_config_exposes_webrtc_live_default_off() -> None:
    """TR-14: the flag is additive and defaults off; typos still fail."""
    assert RingConfig().webrtc_live is False
    assert RingConfig(webrtc_live=True).webrtc_live is True
    with pytest.raises(ValidationError):
        RingConfig(not_a_real_field=True)


def test_capture_redaction_keeps_shape_and_drops_secrets() -> None:
    """TR-15: redaction keeps the shape allowlist and removes secrets."""
    raw = json.dumps(
        {
            "type": "live_view",
            "body": {
                "entry_point": "SYNTHETIC_ENTRY_POINT",
                "is_e2ee": True,
                "session_id": "SECRET-session",
                "doorbot_id": 100000001,
                "sdp": "SECRET-sdp",
                "ice": "SECRET-ice",
                "authorization": "eyJSECRET",
                "seconds_remaining": 30,
                "nested": {"session_id": "SECRET-nested"},
            },
        }
    )
    redacted = redact_frame(raw)
    assert "SECRET" not in redacted
    assert "eyJ" not in redacted
    shape = json.loads(redacted)
    assert shape["type"] == "live_view"
    assert shape["body"]["entry_point"] == "SYNTHETIC_ENTRY_POINT"
    assert shape["body"]["is_e2ee"] is True
    assert shape["body"]["seconds_remaining"] == 30
    assert redact_frame("not json") == "<unparseable frame: 8 chars>"


def test_capture_record_and_script_are_pending_and_secret_free() -> None:
    """TR-16: the record is PENDING and the script cannot take a token via argv."""
    record = (
        _ROOT / "docs" / "reverse-engineering" / "ring-signaling-capture-results.md"
    ).read_text(encoding="utf-8")
    script = (_ROOT / "scripts" / "ring_signaling_capture.py").read_text(encoding="utf-8")

    assert "PENDING" in record
    assert "wss://api.prod.signalling.ring.devices.a2z.com/ws" in record
    assert "X-Sig-API-Version" in record
    for label in ("Envelope casing", "entry_point", "session_created", "stream_info"):
        assert label in record
    for token in _BANNED_FIXTURE_TOKENS:
        assert token not in record

    assert "RING_ACCESS_TOKEN" in script
    assert "0o700" in script
    assert "redact_frame" in script
    assert "--token" not in script
    for token in _BANNED_FIXTURE_TOKENS:
        assert token not in script


def test_production_wiring_does_not_import_ring_webrtc() -> None:
    """TR-17: no production module imports the new protocol layer."""
    source_root = _ROOT / "src" / "lookout"
    violations: list[str] = []
    for path in source_root.rglob("*.py"):
        if path.name == "ring_webrtc.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported = [node.module or ""]
                imported.extend(f"{node.module or ''}.{alias.name}" for alias in node.names)
            for module in imported:
                if module == "lookout.adapters.ring_webrtc" or module.startswith(
                    "lookout.adapters.ring_webrtc."
                ):
                    violations.append(f"{path}: {module}")

    assert violations == []
    assert issubclass(RingSignalingError, RuntimeError)
