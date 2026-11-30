"""Ring SignalR/WebRTC protocol layer.

This module models the Ring live-view signaling protocol documented in
``docs/reverse-engineering/ring-protocol-notes.md`` §4.  It is a protocol layer
only: it owns the typed message models, the wire parsing/serialisation helpers,
the session state machine, the E2EE report-and-skip boundary, and an
operator-facing live-source decision.  It does **not** open sockets, build a
media plane, or register a go2rtc source.  The default live path remains the
``ring:`` go2rtc source with snapshot polling.

Headers are produced exclusively by the #74 builder
(``RingSignalingHeaders.from_bearer_token``); no token material is read from
``RingConfig`` and no header dict is assembled by hand.  ``RingConfig`` is
imported for the opt-in live-source decision only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from lookout.adapters.ring_auth import RingSignalingHeaders
from lookout.config.schema import RingConfig

logger = logging.getLogger(__name__)

SIGNALING_ENDPOINT = "wss://api.prod.signalling.ring.devices.a2z.com/ws"
PLAYBACK_ENTRY_POINTS: frozenset[str] = frozenset({"TIMELINE", "TIMELINE_24_7", "EVENT_HISTORY"})

_E2EE_VALUE_KEYS = ("is_e2ee", "isE2ee", "e2ee")
_E2EE_NESTED_KEYS = ("session_info", "stream_info", "stream_options")
_E2EE_TYPE_MARKERS = ("e2ee", "encrypted")
_REDACT_STRING_KEYS = frozenset(
    {
        "entry_point",
        "notification_type",
        "notification_scope",
        "transcoding_reason",
        "event_kind",
    }
)
_REDACT_NUMBER_KEYS = frozenset({"seconds_remaining"})
_REDACT_KEEP_KEYS = frozenset({"type", "method"})


class RingSignalingError(RuntimeError):
    """Base failure for the Ring signaling protocol layer."""


class SignalingProtocolError(RingSignalingError):
    """A safe, fixed-message signaling failure.

    ``kind`` is one of ``invalid_json``, ``unsupported_envelope``,
    ``unknown_message_type``, ``invalid_body`` or ``unexpected_message``.
    Messages name the kind and at most the message ``type``; body values are
    never echoed.
    """

    def __init__(self, message: str, *, kind: str, message_type: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message_type = message_type


class RingE2eeUnsupportedError(RingSignalingError):
    """An E2EE session was detected; it is reported and skipped, never decoded."""

    kind = "e2ee_unsupported"

    def __init__(self) -> None:
        super().__init__("Ring signaling session requires E2EE; reporting and skipping")


class SignalingBody(BaseModel):
    """Base body model: declared fields are typed, everything else survives."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class EmptyBody(SignalingBody):
    """A body with no declared fields."""


class SessionOnlyBody(SignalingBody):
    """A body that only carries the session identifier."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )


class StreamRequestBody(SignalingBody):
    """The documented body of ``live_view`` and ``playback`` requests."""

    doorbot_id: int | str | None = None
    dialog_id: str | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    entry_point: str | None = None
    stream_options: dict[str, Any] | None = None
    camera_options: dict[str, Any] | None = None
    search_party_metadata: dict[str, Any] | None = None


class SdpBody(SignalingBody):
    """An SDP offer/answer body.  ``type`` is the body-level SDP key."""

    sdp: str | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    type: str | None = None


class IceBody(SignalingBody):
    """A trickle ICE body."""

    ice: str | dict[str, Any] | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )


class RpcBody(SignalingBody):
    """An RPC call body."""

    rpc: dict[str, Any] | str | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )


class NotificationBody(SignalingBody):
    """A signaling notification body."""

    notification: dict[str, Any] | str | None = None
    notification_scope: str | None = None
    notification_type: str | None = None


class PushFiltersBody(SignalingBody):
    """A push-subscription body carrying filters."""

    subscription_id: str | None = None
    filter_identifiers: list[str] | None = None
    requested_notifications: list[str] | None = None


class PushSubscriptionBody(SignalingBody):
    """A push-subscription body."""

    subscription_id: str | None = None


class PushAckBody(SignalingBody):
    """A push acknowledgement body."""

    subscription_id: str | None = None


class PushErrorBody(SignalingBody):
    """A push failure body."""

    subscription_id: str | None = None
    error: dict[str, Any] | str | None = None


class StreamOptionsBody(SignalingBody):
    """A stream-options request body."""

    stream_options: dict[str, Any] | None = None


class CameraOptionsBody(SignalingBody):
    """A camera-options request body."""

    camera_options: dict[str, Any] | None = None


class SessionCreatedBody(SignalingBody):
    """The ``session_created`` body; §4.4 camelCase aliases are accepted."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    session_info: dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("session_info", "sessionInfo")
    )
    event_id: str | None = Field(default=None, validation_alias=AliasChoices("event_id", "eventId"))
    event_kind: str | None = Field(
        default=None, validation_alias=AliasChoices("event_kind", "eventKind")
    )


class SessionStartedBody(SignalingBody):
    """The ``session_started`` body."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    session_info: dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("session_info", "sessionInfo")
    )


class StreamInfoBody(SignalingBody):
    """The ``stream_info`` body; §4.4 camelCase aliases are accepted."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    url: str | None = None
    is_recording: bool | None = Field(
        default=None, validation_alias=AliasChoices("is_recording", "isRecording")
    )
    is_transcoding: bool | None = Field(
        default=None, validation_alias=AliasChoices("is_transcoding", "isTranscoding")
    )
    transcoding_reason: str | None = Field(
        default=None,
        validation_alias=AliasChoices("transcoding_reason", "transcodingReason"),
    )
    is_e2ee: bool | None = Field(default=None, validation_alias=AliasChoices("is_e2ee", "isE2ee"))


class StreamDurationWarningBody(SignalingBody):
    """The ``stream_duration_warning`` body."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    seconds_remaining: int | float | None = Field(
        default=None, validation_alias=AliasChoices("seconds_remaining", "secondsRemaining")
    )


class PongBody(SignalingBody):
    """The ``pong`` heartbeat body."""

    pong: int | float | str | None = None


class PrerollResponseBody(SignalingBody):
    """The ``preroll_response`` body."""

    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )
    url: str | None = None


class MicOverriddenBody(SignalingBody):
    """The ``mic_overridden`` body."""

    mic_overridden: bool | None = None
    session_id: str | None = Field(
        default=None, validation_alias=AliasChoices("session_id", "sessionId")
    )


class PushEventBody(SignalingBody):
    """The ``push_event`` body."""

    subscription_id: str | None = None
    event: dict[str, Any] | None = None
    device_data: dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("device_data", "deviceData")
    )
    ingestion_time_ms: int | None = Field(
        default=None, validation_alias=AliasChoices("ingestion_time_ms", "ingestionTimeMs")
    )


class TelemetryMetadataBody(SignalingBody):
    """The ``telemetry_metadata`` body."""

    telemetry_metadata: dict[str, Any] | None = None


class TimedMetadataBody(SignalingBody):
    """The ``timed_metadata`` body."""

    timed_metadata: dict[str, Any] | None = None


class SignalingClientMessage(BaseModel):
    """The client→server envelope: exactly ``type`` and ``body``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str
    body: SignalingBody = Field(default_factory=SignalingBody)


class SignalingServerMessage(BaseModel):
    """The server→client envelope: exactly ``type`` and ``body``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str
    body: SignalingBody = Field(default_factory=SignalingBody)


# ---------------------------------------------------------------------------
# Client → server models (§4.3)
# ---------------------------------------------------------------------------


class ClientLiveView(SignalingClientMessage):
    type: Literal["live_view"]
    body: StreamRequestBody = Field(default_factory=StreamRequestBody)


class ClientPlayback(SignalingClientMessage):
    type: Literal["playback"]
    body: StreamRequestBody = Field(default_factory=StreamRequestBody)


class ClientActivateSession(SignalingClientMessage):
    type: Literal["activate_session"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ClientExtendStreamDuration(SignalingClientMessage):
    type: Literal["extend_stream_duration"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ClientSdp(SignalingClientMessage):
    type: Literal["sdp"]
    body: SdpBody = Field(default_factory=SdpBody)


class ClientIce(SignalingClientMessage):
    type: Literal["ice"]
    body: IceBody = Field(default_factory=IceBody)


class ClientIceRemoved(SignalingClientMessage):
    type: Literal["ice_removed"]
    body: IceBody = Field(default_factory=IceBody)


class ClientRpc(SignalingClientMessage):
    type: Literal["rpc"]
    body: RpcBody = Field(default_factory=RpcBody)


class ClientMicEnable(SignalingClientMessage):
    type: Literal["mic_enable"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ClientPing(SignalingClientMessage):
    type: Literal["ping"]
    body: EmptyBody = Field(default_factory=EmptyBody)


class ClientClose(SignalingClientMessage):
    type: Literal["close"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ClientPreRollRequest(SignalingClientMessage):
    type: Literal["pre_roll_request"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ClientNotification(SignalingClientMessage):
    type: Literal["notification"]
    body: NotificationBody = Field(default_factory=NotificationBody)


class ClientPushSubscribe(SignalingClientMessage):
    type: Literal["push_subscribe"]
    body: PushFiltersBody = Field(default_factory=PushFiltersBody)


class ClientPushUnsubscribe(SignalingClientMessage):
    type: Literal["push_unsubscribe"]
    body: PushSubscriptionBody = Field(default_factory=PushSubscriptionBody)


class ClientPushUpdate(SignalingClientMessage):
    type: Literal["push_update"]
    body: PushFiltersBody = Field(default_factory=PushFiltersBody)


class ClientPushHeartbeat(SignalingClientMessage):
    type: Literal["push_heartbeat"]
    body: PushSubscriptionBody = Field(default_factory=PushSubscriptionBody)


class ClientPushSubscribeRequestedNotification(SignalingClientMessage):
    type: Literal["push_subscribe_requested_notification"]
    body: PushFiltersBody = Field(default_factory=PushFiltersBody)


class ClientStreamOptions(SignalingClientMessage):
    type: Literal["stream_options"]
    body: StreamOptionsBody = Field(default_factory=StreamOptionsBody)


class ClientCameraOptions(SignalingClientMessage):
    type: Literal["camera_options"]
    body: CameraOptionsBody = Field(default_factory=CameraOptionsBody)


# ---------------------------------------------------------------------------
# Server → client models (§4.3)
# ---------------------------------------------------------------------------


class ServerSessionCreated(SignalingServerMessage):
    type: Literal["session_created"]
    body: SessionCreatedBody = Field(default_factory=SessionCreatedBody)


class ServerSessionStarted(SignalingServerMessage):
    type: Literal["session_started"]
    body: SessionStartedBody = Field(default_factory=SessionStartedBody)


class ServerStreamInfo(SignalingServerMessage):
    type: Literal["stream_info"]
    body: StreamInfoBody = Field(default_factory=StreamInfoBody)


class ServerStreamDurationWarning(SignalingServerMessage):
    type: Literal["stream_duration_warning"]
    body: StreamDurationWarningBody = Field(default_factory=StreamDurationWarningBody)


class ServerSdp(SignalingServerMessage):
    type: Literal["sdp"]
    body: SdpBody = Field(default_factory=SdpBody)


class ServerIce(SignalingServerMessage):
    type: Literal["ice"]
    body: IceBody = Field(default_factory=IceBody)


class ServerIceRestart(SignalingServerMessage):
    type: Literal["ice_restart"]
    body: IceBody = Field(default_factory=IceBody)


class ServerIceRemoved(SignalingServerMessage):
    type: Literal["ice_removed"]
    body: IceBody = Field(default_factory=IceBody)


class ServerPong(SignalingServerMessage):
    type: Literal["pong"]
    body: PongBody = Field(default_factory=PongBody)


class ServerPrerollResponse(SignalingServerMessage):
    type: Literal["preroll_response"]
    body: PrerollResponseBody = Field(default_factory=PrerollResponseBody)


class ServerRpc(SignalingServerMessage):
    type: Literal["rpc"]
    body: RpcBody = Field(default_factory=RpcBody)


class ServerNotification(SignalingServerMessage):
    type: Literal["notification"]
    body: NotificationBody = Field(default_factory=NotificationBody)


class ServerMicOverridden(SignalingServerMessage):
    type: Literal["mic_overridden"]
    body: MicOverriddenBody = Field(default_factory=MicOverriddenBody)


class ServerPushEvent(SignalingServerMessage):
    type: Literal["push_event"]
    body: PushEventBody = Field(default_factory=PushEventBody)


class ServerPushError(SignalingServerMessage):
    type: Literal["push_error"]
    body: PushErrorBody = Field(default_factory=PushErrorBody)


class ServerPushSubscriptionAck(SignalingServerMessage):
    type: Literal["push_subscription_ack"]
    body: PushAckBody = Field(default_factory=PushAckBody)


class ServerPushUpdateAck(SignalingServerMessage):
    type: Literal["push_update_ack"]
    body: PushAckBody = Field(default_factory=PushAckBody)


class ServerTelemetryMetadata(SignalingServerMessage):
    type: Literal["telemetry_metadata"]
    body: TelemetryMetadataBody = Field(default_factory=TelemetryMetadataBody)


class ServerTimedMetadata(SignalingServerMessage):
    type: Literal["timed_metadata"]
    body: TimedMetadataBody = Field(default_factory=TimedMetadataBody)


class ServerClose(SignalingServerMessage):
    type: Literal["close"]
    body: SessionOnlyBody = Field(default_factory=SessionOnlyBody)


class ServerMalformed(SignalingServerMessage):
    type: Literal["malformed"]
    body: EmptyBody = Field(default_factory=EmptyBody)


class ServerUnknown(SignalingServerMessage):
    type: Literal["unknown"]
    body: EmptyBody = Field(default_factory=EmptyBody)


CLIENT_MESSAGE_MODELS: Mapping[str, type[SignalingClientMessage]] = MappingProxyType(
    {
        "live_view": ClientLiveView,
        "playback": ClientPlayback,
        "activate_session": ClientActivateSession,
        "extend_stream_duration": ClientExtendStreamDuration,
        "sdp": ClientSdp,
        "ice": ClientIce,
        "ice_removed": ClientIceRemoved,
        "rpc": ClientRpc,
        "mic_enable": ClientMicEnable,
        "ping": ClientPing,
        "close": ClientClose,
        "pre_roll_request": ClientPreRollRequest,
        "notification": ClientNotification,
        "push_subscribe": ClientPushSubscribe,
        "push_unsubscribe": ClientPushUnsubscribe,
        "push_update": ClientPushUpdate,
        "push_heartbeat": ClientPushHeartbeat,
        "push_subscribe_requested_notification": ClientPushSubscribeRequestedNotification,
        "stream_options": ClientStreamOptions,
        "camera_options": ClientCameraOptions,
    }
)

SERVER_MESSAGE_MODELS: Mapping[str, type[SignalingServerMessage]] = MappingProxyType(
    {
        "session_created": ServerSessionCreated,
        "session_started": ServerSessionStarted,
        "stream_info": ServerStreamInfo,
        "stream_duration_warning": ServerStreamDurationWarning,
        "sdp": ServerSdp,
        "ice": ServerIce,
        "ice_restart": ServerIceRestart,
        "ice_removed": ServerIceRemoved,
        "pong": ServerPong,
        "preroll_response": ServerPrerollResponse,
        "rpc": ServerRpc,
        "notification": ServerNotification,
        "mic_overridden": ServerMicOverridden,
        "push_event": ServerPushEvent,
        "push_error": ServerPushError,
        "push_subscription_ack": ServerPushSubscriptionAck,
        "push_update_ack": ServerPushUpdateAck,
        "telemetry_metadata": ServerTelemetryMetadata,
        "timed_metadata": ServerTimedMetadata,
        "close": ServerClose,
        "malformed": ServerMalformed,
        "unknown": ServerUnknown,
    }
)


def _decode(raw: str | bytes) -> dict[str, Any]:
    """Decode one frame into a JSON object without echoing its contents."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SignalingProtocolError(
            "Signaling frame is not valid JSON", kind="invalid_json"
        ) from None
    if not isinstance(data, dict):
        raise SignalingProtocolError("Signaling frame must be a JSON object", kind="invalid_json")
    return cast(dict[str, Any], data)


def _parse_envelope(raw: str | bytes) -> tuple[str, dict[str, Any]]:
    data = _decode(raw)
    if "method" in data:
        raise SignalingProtocolError(
            "The signaling dialog envelope is not supported", kind="unsupported_envelope"
        )
    message_type = data.get("type")
    if not isinstance(message_type, str):
        raise SignalingProtocolError(
            "Signaling envelope requires a string type", kind="invalid_json"
        )
    body = data.get("body", {})
    if not isinstance(body, dict):
        raise SignalingProtocolError(
            "Signaling body must be an object",
            kind="invalid_body",
            message_type=message_type,
        )
    return message_type, cast(dict[str, Any], body)


def parse_client_message(raw: str | bytes) -> SignalingClientMessage:
    """Parse one client→server frame through the client registry."""
    message_type, body = _parse_envelope(raw)
    model = CLIENT_MESSAGE_MODELS.get(message_type)
    if model is None:
        raise SignalingProtocolError(
            f"Unknown client signaling message type '{message_type}'",
            kind="unknown_message_type",
            message_type=message_type,
        )
    try:
        return model.model_validate({"type": message_type, "body": body})
    except ValidationError:
        raise SignalingProtocolError(
            f"Invalid body for client signaling message '{message_type}'",
            kind="invalid_body",
            message_type=message_type,
        ) from None


def parse_server_message(raw: str | bytes) -> SignalingServerMessage:
    """Parse one server→client frame through the server registry."""
    message_type, body = _parse_envelope(raw)
    model = SERVER_MESSAGE_MODELS.get(message_type)
    if model is None:
        raise SignalingProtocolError(
            f"Unknown server signaling message type '{message_type}'",
            kind="unknown_message_type",
            message_type=message_type,
        )
    try:
        return model.model_validate({"type": message_type, "body": body})
    except ValidationError:
        raise SignalingProtocolError(
            f"Invalid body for server signaling message '{message_type}'",
            kind="invalid_body",
            message_type=message_type,
        ) from None


def to_wire_dict(
    message: SignalingClientMessage | SignalingServerMessage,
    *,
    exclude_none: bool = False,
) -> dict[str, Any]:
    """Serialise a message back to the wire shape without inventing fields."""
    data: dict[str, Any] = message.model_dump(
        mode="json",
        by_alias=True,
        exclude_unset=True,
        exclude_none=exclude_none,
    )
    return data


def to_wire_json(
    message: SignalingClientMessage | SignalingServerMessage,
    *,
    exclude_none: bool = False,
) -> str:
    """Serialise a message to compact JSON."""
    return json.dumps(to_wire_dict(message, exclude_none=exclude_none), separators=(",", ":"))


# ---------------------------------------------------------------------------
# E2EE boundary
# ---------------------------------------------------------------------------


def _as_mapping(body: SignalingBody | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(body, BaseModel):
        data: dict[str, Any] = body.model_dump(mode="python")
        return data
    return body


def e2ee_markers(body: SignalingBody | Mapping[str, Any]) -> tuple[str, ...]:
    """Return the names of the explicit E2EE markers present in a body.

    Only marker *names* are returned (for example ``"is_e2ee"`` or
    ``"session_info.type=encrypted"``); no body value is ever returned.
    """
    raw = _as_mapping(body)
    markers: list[str] = []
    for key in _E2EE_VALUE_KEYS:
        if raw.get(key):
            markers.append(key)
    for key in _E2EE_NESTED_KEYS:
        nested = raw.get(key)
        if not isinstance(nested, Mapping):
            continue
        nested_type = nested.get("type")
        if isinstance(nested_type, str) and any(
            marker in nested_type.lower() for marker in _E2EE_TYPE_MARKERS
        ):
            markers.append(f"{key}.type={nested_type}")
    return tuple(markers)


def is_e2ee_message(message: SignalingClientMessage | SignalingServerMessage) -> bool:
    """Whether this message carries an explicit E2EE marker."""
    return bool(e2ee_markers(message.body))


# ---------------------------------------------------------------------------
# Session state machine
# ---------------------------------------------------------------------------


class SignalingState(StrEnum):
    """The documented live-view session states."""

    CONNECTED = "connected"
    REQUESTED = "requested"
    CREATED = "created"
    STARTED = "started"
    STREAMING = "streaming"
    CLOSED = "closed"
    FAILED = "failed"


_TERMINAL_STATES = frozenset({SignalingState.CLOSED, SignalingState.FAILED})
_STREAMING_ONLY_TYPES = frozenset(
    {"sdp", "ice", "ice_removed", "ice_restart", "stream_duration_warning"}
)
_ALWAYS_TOLERATED_TYPES = frozenset({"pong", "unknown"})


class SignalingSessionMachine:
    """A pure in-memory state machine for the documented session order.

    ``CONNECTED → REQUESTED → CREATED → STARTED → STREAMING`` is the only
    forward path.  ``pong`` and ``unknown`` are tolerated at any open state;
    ``close`` is terminal; ``malformed`` moves to ``FAILED`` and raises.
    """

    def __init__(self) -> None:
        self.state: SignalingState = SignalingState.CONNECTED
        self.session_id: str | None = None
        self.stream_info_seen = False

    def request(self, message: SignalingClientMessage) -> SignalingState:
        """Record an initial ``live_view`` or ``playback`` request."""
        if self.state is not SignalingState.CONNECTED:
            raise SignalingProtocolError(
                f"Unexpected '{message.type}' in state {self.state.value}; "
                "only one request is allowed",
                kind="unexpected_message",
                message_type=message.type,
            )
        if not isinstance(message, (ClientLiveView, ClientPlayback)):
            raise SignalingProtocolError(
                f"Unexpected request type '{message.type}'; expected live_view or playback",
                kind="unexpected_message",
                message_type=message.type,
            )
        if not message.body.doorbot_id:
            raise SignalingProtocolError(
                "The live-view request requires a non-empty doorbot_id",
                kind="invalid_body",
                message_type=message.type,
            )
        self.state = SignalingState.REQUESTED
        return self.state

    def apply(self, message: SignalingServerMessage) -> SignalingState:
        """Apply one server message and return the resulting state."""
        if not isinstance(message, SignalingServerMessage):
            raise SignalingProtocolError(
                "Only server messages can be applied to the session",
                kind="unexpected_message",
            )
        message_type = message.type
        if self.state in _TERMINAL_STATES:
            raise SignalingProtocolError(
                f"Unexpected '{message_type}' in terminal state {self.state.value}",
                kind="unexpected_message",
                message_type=message_type,
            )
        markers = e2ee_markers(message.body)
        if markers:
            raise RingE2eeUnsupportedError()
        if message_type in _ALWAYS_TOLERATED_TYPES:
            return self.state
        if message_type == "close":
            self.state = SignalingState.CLOSED
            return self.state
        if message_type == "malformed":
            self.state = SignalingState.FAILED
            raise SignalingProtocolError(
                "The signaling server reported a malformed message",
                kind="unexpected_message",
                message_type=message_type,
            )
        if isinstance(message, ServerSessionCreated):
            self._require(message_type, {SignalingState.REQUESTED})
            self.session_id = message.body.session_id
            self.state = SignalingState.CREATED
        elif isinstance(message, ServerSessionStarted):
            self._require(message_type, {SignalingState.CREATED})
            self.state = SignalingState.STARTED
        elif isinstance(message, ServerStreamInfo):
            self._require(message_type, {SignalingState.STARTED, SignalingState.STREAMING})
            self.state = SignalingState.STREAMING
            self.stream_info_seen = True
        elif message_type in _STREAMING_ONLY_TYPES:
            self._require(message_type, {SignalingState.STREAMING})
        return self.state

    def _require(self, message_type: str, allowed: set[SignalingState]) -> None:
        if self.state not in allowed:
            expected = ", ".join(sorted(state.value for state in allowed))
            raise SignalingProtocolError(
                f"Unexpected '{message_type}' in state {self.state.value}; "
                f"expected one of: {expected}",
                kind="unexpected_message",
                message_type=message_type,
            )


# ---------------------------------------------------------------------------
# Transport-injected client
# ---------------------------------------------------------------------------


class SignalingTransport(Protocol):
    """The minimal transport the signaling client needs."""

    async def connect(self, url: str, headers: Mapping[str, str]) -> None:
        """Open the transport with the exact builder-produced headers."""
        ...

    async def send_text(self, text: str) -> None:
        """Send one text frame."""
        ...

    async def receive_text(self) -> str | bytes | None:
        """Receive one frame, or ``None`` when the peer closed."""
        ...

    async def close(self) -> None:
        """Close the transport."""
        ...


class RingSignalingClient:
    """A single-attempt SignalR client with no retries or heartbeats.

    Token material lives only inside ``RingSignalingHeaders`` (where it is
    excluded from ``repr``); this object never logs headers or message bodies.
    """

    def __init__(
        self,
        headers: RingSignalingHeaders,
        transport: SignalingTransport,
        endpoint: str = SIGNALING_ENDPOINT,
        stream_options: dict[str, Any] | None = None,
    ) -> None:
        self._headers = headers
        self._transport = transport
        self._endpoint = endpoint
        self._stream_options = stream_options
        self._machine = SignalingSessionMachine()
        self._opened = False
        self._closed = False

    async def open(self) -> None:
        """Connect using the #74 header builder's exact mapping."""
        if self._opened:
            return
        await self._transport.connect(self._endpoint, self._headers.as_dict())
        self._opened = True
        logger.debug("Ring signaling connected to %s", self._endpoint)

    async def request_live_view(
        self,
        doorbot_id: int | str,
        entry_point: str,
        dialog_id: str | None = None,
    ) -> None:
        """Send one ``live_view`` request."""
        message = ClientLiveView(
            type="live_view",
            body=StreamRequestBody(
                doorbot_id=doorbot_id,
                dialog_id=dialog_id,
                entry_point=entry_point,
                stream_options=self._stream_options,
            ),
        )
        self._machine.request(message)
        await self._transport.send_text(to_wire_json(message, exclude_none=True))

    async def request_playback(
        self,
        doorbot_id: int | str,
        entry_point: str,
        session_id: str | None = None,
    ) -> None:
        """Send one ``playback`` request."""
        message = ClientPlayback(
            type="playback",
            body=StreamRequestBody(
                doorbot_id=doorbot_id,
                session_id=session_id,
                entry_point=entry_point,
            ),
        )
        self._machine.request(message)
        await self._transport.send_text(to_wire_json(message, exclude_none=True))

    async def receive(self) -> SignalingServerMessage | None:
        """Receive and parse one server frame."""
        raw = await self._transport.receive_text()
        if raw is None:
            return None
        return parse_server_message(raw)

    async def run_until_streaming(self, max_messages: int = 50) -> SignalingState:
        """Drive the session to ``STREAMING`` (or a terminal state)."""
        for _ in range(max_messages):
            message = await self.receive()
            if message is None:
                raise SignalingProtocolError(
                    "Signaling transport closed before streaming began",
                    kind="unexpected_message",
                )
            logger.debug("Ring signaling received %s", message.type)
            try:
                state = self._machine.apply(message)
            except RingE2eeUnsupportedError:
                markers = e2ee_markers(message.body)
                logger.warning(
                    "Ring signaling session requires E2EE (%s); reporting and skipping",
                    ", ".join(markers),
                )
                await self.close()
                raise
            if state in {SignalingState.STREAMING, SignalingState.CLOSED, SignalingState.FAILED}:
                return state
        raise SignalingProtocolError(
            f"Did not reach streaming within {max_messages} messages",
            kind="unexpected_message",
        )

    async def close(self) -> None:
        """Close the transport once; repeated calls are harmless."""
        if self._closed:
            return
        self._closed = True
        await self._transport.close()


# ---------------------------------------------------------------------------
# Live-source decision (no production caller in this issue)
# ---------------------------------------------------------------------------


class LiveSource(StrEnum):
    """The documented live-source fallback chain."""

    WEBRTC = "webrtc"
    GO2RTC = "go2rtc"
    SNAPSHOT = "snapshot"


@dataclass(frozen=True)
class LiveSourcePlan:
    """A chosen live source and its ASCII snake-token reason."""

    kind: LiveSource
    reason: str


def plan_live_source(
    config: RingConfig,
    *,
    e2ee_seen: bool = False,
    bridge_available: bool = True,
) -> LiveSourcePlan:
    """Choose native WebRTC, the ``ring:`` go2rtc source, or snapshot polling.

    The default remains ``GO2RTC``: ``webrtc_live`` is opt-in, an E2EE session
    is never decoded, and a missing bridge degrades to snapshot polling.
    """
    if not bridge_available:
        return LiveSourcePlan(LiveSource.SNAPSHOT, "bridge_unavailable")
    if config.webrtc_live:
        if e2ee_seen:
            return LiveSourcePlan(LiveSource.GO2RTC, "e2ee_unsupported")
        return LiveSourcePlan(LiveSource.WEBRTC, "webrtc_live_enabled")
    return LiveSourcePlan(LiveSource.GO2RTC, "webrtc_live_disabled")


# ---------------------------------------------------------------------------
# Capture redaction
# ---------------------------------------------------------------------------


def _redact_value(value: Any, key: str | None, max_value_chars: int) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v, str(k), max_value_chars) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item, key, max_value_chars) for item in value]
    if isinstance(value, (int, float)) and key in _REDACT_NUMBER_KEYS:
        return value
    if isinstance(value, str) and key is not None:
        if key in _REDACT_KEEP_KEYS or key in _REDACT_STRING_KEYS:
            return value[:max_value_chars]
        return f"<redacted:str:{len(value)}>"
    if isinstance(value, (int, float)):
        return "<redacted:number>"
    return "<redacted>"


def redact_frame(raw: str | bytes, *, max_value_chars: int = 64) -> str:
    """Return a shape-only JSON rendering of one capture frame.

    Keeps the envelope keys and the shape allowlist, keeps booleans/nulls
    everywhere, keeps numbers only for ``seconds_remaining``, and replaces
    every other value with a length-only marker.  Pure: no I/O.
    """
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return f"<unparseable frame: {len(text)} chars>"
    redacted = _redact_value(parsed, None, max_value_chars)
    return json.dumps(redacted, separators=(",", ":"), sort_keys=True)
