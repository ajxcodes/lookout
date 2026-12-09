"""Inert, offline parser for Ring OS push-notification (FCM/ADM) payloads.

The OS push plane documented in ``docs/reverse-engineering/ring-protocol-notes.md``
§11 is **separate** from the SignalR in-app ``push_event`` stream pinned by #77
(``lookout.adapters.ring_evm.event_from_push_body``). This module only parses a
captured payload that a caller already has; it never subscribes to FCM or ADM,
never registers a token, and never talks to Amazon Identity.

No version-to-format mapping is committed: representation (flat/namespaced keys
vs nested ``PushData`` objects) is detected structurally, and every version is
parsed the same way. Unknown versions are stored verbatim with a typed warning so
an unrecognised future payload can never stop ingest.

No FCM/ADM SDK dependency is added; the module imports only the standard library,
``pydantic`` and ``lookout.domain.models``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Self, TypeVar, cast
from urllib.parse import urlsplit, urlunsplit

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from lookout.domain.models import CameraEvent, DetectionMetrics, EventCategory, ThreatLevel

logger = logging.getLogger(__name__)

PUSH_EVENT_ID_PREFIX = "ring-push-"
EGRESS_EVENT_TYPES = frozenset({"motion", "ding", "person", "sound"})

_MAX_TEXT_LENGTH = 512
_MAX_EXTRA_ITEMS = 128
_MAX_DEPTH = 6
_SECRET_KEY_MARKERS = (
    "token",
    "signature",
    "authorization",
    "cookie",
    "credential",
    "password",
    "secret",
)

# Canonical namespace names mapped to every observed top-level spelling. The
# snake_case spelling comes first so a payload carrying both forms is stable.
_NAMESPACE_KEYS: dict[str, tuple[str, ...]] = {
    "android_config": ("android_config", "androidConfig"),
    "analytics": ("analytics", "analyticsData"),
    "img": ("img", "imgData"),
    "video": ("video",),
    "navigation": ("navigation",),
    "data": ("data",),
}
_NAMESPACE_ALIASES: dict[str, str] = {
    alias: namespace for namespace, aliases in _NAMESPACE_KEYS.items() for alias in aliases
}

_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

_LOCAL_MEDIA_PREFIX = "media/"

_CATEGORY_TOKENS: tuple[tuple[frozenset[str], EventCategory], ...] = (
    (frozenset({"package"}), EventCategory.PACKAGE_EVENT),
    (frozenset({"courier", "delivery"}), EventCategory.COURIER_DELIVERY),
    (frozenset({"vehicle", "car"}), EventCategory.VEHICLE),
    (frozenset({"animal", "pet", "dog", "cat"}), EventCategory.ANIMAL_WILDLIFE),
    (frozenset({"person", "human"}), EventCategory.UNKNOWN_VISITOR),
)

# The only category tokens that map onto EventProcessingService.classify_event_types().
_CATEGORY_EGRESS: dict[str, str] = {
    "person": "person",
    "human": "person",
}


class PayloadVersion(StrEnum):
    """Known ``PushData`` schema versions; ``UNKNOWN`` keeps future payloads safe."""

    TWO = "2.0.0"
    TWO_PW_SUPPORT = "2.0.1"
    TWO_PHASE_2 = "2.1.0"
    TWO_PHASE_3 = "2.2.0"
    TWO_PHASE_4 = "2.3.0"
    TWO_PHASE_5 = "2.4.0"
    UNKNOWN = "unknown"


class PushTransport(StrEnum):
    """OS push transport; never inferred from payload content."""

    FCM = "fcm"
    ADM = "adm"
    UNKNOWN = "unknown"


class PushRepresentation(StrEnum):
    """Structural shape of the parsed payload."""

    FLAT = "flat"
    NESTED = "nested"
    MIXED = "mixed"
    EMPTY = "empty"


class UiStyle(StrEnum):
    """Android notification presentation style."""

    SILENT = "silent"
    FULLSCREEN = "fullscreen"
    UNKNOWN = "unknown"


class KnownChannel(StrEnum):
    """The 25 observed ``RingNotificationChannel$Id`` normalised names (§11.3)."""

    ALARM = "alarm"
    ALARM_CRITICAL = "alarm_critical"
    CALL = "call"
    COMMUNITY = "community"
    DAILY_HIGHLIGHTS = "daily_highlights"
    DEVICE_STATUS = "device_status"
    DEVICE_STATUS_CRITICAL = "device_status_critical"
    DING = "ding"
    FIRST_PARTY_APPS = "first_party_apps"
    GEOFENCE = "geofence"
    KEY_DELIVERY = "key_delivery"
    MAILBOX_SENSOR = "mailbox_sensor"
    MEMORABLE_MOMENTS = "memorable_moments"
    MISCELLANEOUS = "miscellaneous"
    MOTION = "motion"
    OTHER = "other"
    SEARCH_PARTY = "search_party"
    SEARCH_PARTY_CRITICAL = "search_party_critical"
    SENSOR_ALERT = "sensor_alert"
    SHARED_USER_ACCESS = "shared_user_access"
    SMART_LIGHTING = "smart_lighting"
    UNLOCK = "unlock"
    VEHICLE_ROUTINE = "vehicle_routine"
    VEHICLE_SECURITY = "vehicle_security"
    WATCHWRIGHT = "watchwright"


class MappingConfidence(StrEnum):
    """Confidence label attached to every channel-table row."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ParseWarning(StrEnum):
    """Typed, non-fatal parser outcomes (never an exception)."""

    NOT_A_MAPPING = "not_a_mapping"
    INVALID_JSON = "invalid_json"
    EMPTY_PAYLOAD = "empty_payload"
    MISSING_VERSION = "missing_version"
    UNKNOWN_VERSION = "unknown_version"
    INVALID_NAMESPACE = "invalid_namespace"
    INVALID_FIELD = "invalid_field"
    PARSE_FAILED = "parse_failed"
    TRUNCATED = "truncated"


@dataclass(frozen=True)
class ChannelMapping:
    """One confidence-labelled channel hint for Lookout's existing egress."""

    channel: KnownChannel
    egress: frozenset[str]
    confidence: MappingConfidence


CHANNEL_MAPPINGS: dict[KnownChannel, ChannelMapping] = {
    KnownChannel.MOTION: ChannelMapping(
        KnownChannel.MOTION, frozenset({"motion"}), MappingConfidence.HIGH
    ),
    KnownChannel.DING: ChannelMapping(
        KnownChannel.DING, frozenset({"ding"}), MappingConfidence.HIGH
    ),
    KnownChannel.CALL: ChannelMapping(
        KnownChannel.CALL, frozenset({"ding"}), MappingConfidence.MEDIUM
    ),
    KnownChannel.ALARM: ChannelMapping(KnownChannel.ALARM, frozenset(), MappingConfidence.MEDIUM),
    KnownChannel.ALARM_CRITICAL: ChannelMapping(
        KnownChannel.ALARM_CRITICAL, frozenset(), MappingConfidence.MEDIUM
    ),
    KnownChannel.SENSOR_ALERT: ChannelMapping(
        KnownChannel.SENSOR_ALERT, frozenset(), MappingConfidence.MEDIUM
    ),
    KnownChannel.DEVICE_STATUS: ChannelMapping(
        KnownChannel.DEVICE_STATUS, frozenset(), MappingConfidence.MEDIUM
    ),
    KnownChannel.DEVICE_STATUS_CRITICAL: ChannelMapping(
        KnownChannel.DEVICE_STATUS_CRITICAL, frozenset(), MappingConfidence.MEDIUM
    ),
    KnownChannel.SMART_LIGHTING: ChannelMapping(
        KnownChannel.SMART_LIGHTING, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.GEOFENCE: ChannelMapping(
        KnownChannel.GEOFENCE, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.KEY_DELIVERY: ChannelMapping(
        KnownChannel.KEY_DELIVERY, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.COMMUNITY: ChannelMapping(
        KnownChannel.COMMUNITY, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.SEARCH_PARTY: ChannelMapping(
        KnownChannel.SEARCH_PARTY, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.SEARCH_PARTY_CRITICAL: ChannelMapping(
        KnownChannel.SEARCH_PARTY_CRITICAL, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.VEHICLE_ROUTINE: ChannelMapping(
        KnownChannel.VEHICLE_ROUTINE, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.VEHICLE_SECURITY: ChannelMapping(
        KnownChannel.VEHICLE_SECURITY, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.WATCHWRIGHT: ChannelMapping(
        KnownChannel.WATCHWRIGHT, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.DAILY_HIGHLIGHTS: ChannelMapping(
        KnownChannel.DAILY_HIGHLIGHTS, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.FIRST_PARTY_APPS: ChannelMapping(
        KnownChannel.FIRST_PARTY_APPS, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.MAILBOX_SENSOR: ChannelMapping(
        KnownChannel.MAILBOX_SENSOR, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.MEMORABLE_MOMENTS: ChannelMapping(
        KnownChannel.MEMORABLE_MOMENTS, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.MISCELLANEOUS: ChannelMapping(
        KnownChannel.MISCELLANEOUS, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.OTHER: ChannelMapping(KnownChannel.OTHER, frozenset(), MappingConfidence.LOW),
    KnownChannel.SHARED_USER_ACCESS: ChannelMapping(
        KnownChannel.SHARED_USER_ACCESS, frozenset(), MappingConfidence.LOW
    ),
    KnownChannel.UNLOCK: ChannelMapping(KnownChannel.UNLOCK, frozenset(), MappingConfidence.LOW),
}


def redact_push_url(url: str) -> str:
    """Strip userinfo, query and fragment from a URL, keeping scheme/host/path."""
    if not isinstance(url, str) or "://" not in url:
        return url
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.hostname or ""
    if not host:
        return url
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _cap_text(value: str) -> str:
    """Bound a free-text value so a hostile payload cannot bloat diagnostics."""
    if len(value) <= _MAX_TEXT_LENGTH:
        return value
    return value[:_MAX_TEXT_LENGTH] + "..."


def _is_secret_key(key: str) -> bool:
    """Return whether a key name carries a credential marker."""
    lowered = key.lower()
    return any(marker in lowered for marker in _SECRET_KEY_MARKERS)


def _sanitise_value(value: Any, *, depth: int = 0) -> Any:
    """Redact and bound an arbitrary value before it is stored or dumped."""
    if depth >= _MAX_DEPTH:
        return "<truncated>"
    if isinstance(value, str):
        text = value.value if isinstance(value, StrEnum) else value
        return _cap_text(redact_push_url(text))
    if isinstance(value, Mapping):
        sanitised: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_EXTRA_ITEMS:
                break
            text_key = str(key)
            if _is_secret_key(text_key):
                continue
            sanitised[text_key] = _sanitise_value(item, depth=depth + 1)
        return sanitised
    if isinstance(value, list | tuple):
        return [_sanitise_value(item, depth=depth + 1) for item in value[:_MAX_EXTRA_ITEMS]]
    return value


def _snake_case(key: str) -> str:
    """Normalise one wire key to canonical snake_case."""
    text = re.sub(r"[^0-9A-Za-z]+", "_", str(key).strip())
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    return text.strip("_").lower()


def _normalise_namespace_key(namespace: str, key: str) -> str:
    """Map one namespace-field spelling onto the canonical snake_case name."""
    normalised = _snake_case(key)
    if normalised == "minicategory":
        normalised = "mini_category"
    if namespace == "android_config" and normalised == "channel":
        normalised = "notification_channel"
    return normalised


def _normalise_namespace_keys(namespace: str, block: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise every field key in one namespace and drop credential-named keys."""
    normalised: dict[str, Any] = {}
    for key, value in block.items():
        text_key = str(key)
        if _is_secret_key(text_key):
            continue
        normalised[_normalise_namespace_key(namespace, text_key)] = value
    return normalised


def _coerce_transport(value: str | PushTransport | None) -> PushTransport:
    """Resolve the caller-supplied transport; never inferred from the payload."""
    if isinstance(value, PushTransport):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == PushTransport.FCM.value:
            return PushTransport.FCM
        if lowered == PushTransport.ADM.value:
            return PushTransport.ADM
    return PushTransport.UNKNOWN


def _coerce_bool(value: Any) -> bool | str | None:
    """Apply the strict expandable allowlist, preserving unparsable strings."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_VALUES:
            return True
        if token in _FALSE_VALUES:
            return False
        return value
    return cast(bool | str | None, value)


def _coerce_ui_style(value: Any) -> UiStyle:
    """Map a wire ui-style onto the known enum, defaulting to ``UNKNOWN``."""
    if isinstance(value, UiStyle):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token == UiStyle.SILENT.value:
            return UiStyle.SILENT
        if token == UiStyle.FULLSCREEN.value:
            return UiStyle.FULLSCREEN
    return UiStyle.UNKNOWN


def _parse_datetime_value(value: str | int | float | None) -> datetime | None:
    """Parse ISO-8601 or epoch seconds/milliseconds; return ``None`` on failure."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return _datetime_from_epoch(float(value))
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return _datetime_from_epoch(float(text))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _datetime_from_epoch(seconds: float) -> datetime | None:
    """Convert epoch seconds or milliseconds to an aware UTC datetime."""
    if seconds > 1e12:
        seconds = seconds / 1000.0
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _split_flat(key: str) -> tuple[str | None, str]:
    """Split ``namespace:leaf`` on the first colon, keeping later colons in the leaf."""
    prefix, separator, leaf = key.partition(":")
    if not separator:
        return None, key
    return _NAMESPACE_ALIASES.get(prefix), leaf


def _flat_namespace(key: str) -> str | None:
    """Return the canonical namespace for a ``namespace:leaf`` flat key."""
    return _split_flat(key)[0]


def _detect_representation(payload: Mapping[str, Any]) -> PushRepresentation:
    """Detect the representation structurally; never from the version string."""
    nested = any(
        isinstance(key, str) and key in _NAMESPACE_ALIASES and isinstance(value, Mapping)
        for key, value in payload.items()
    )
    flat = any(isinstance(key, str) and _flat_namespace(key) is not None for key in payload)
    if nested and flat:
        return PushRepresentation.MIXED
    if nested:
        return PushRepresentation.NESTED
    if flat:
        return PushRepresentation.FLAT
    return PushRepresentation.EMPTY


ModelT = TypeVar("ModelT", bound=BaseModel)


def _validate_lenient(  # noqa: UP047 - mypy targets Python 3.11
    model: type[ModelT],
    data: Mapping[str, Any],
    *,
    namespace: str,
    warnings: list[ParseWarning],
    failed_fields: list[str],
) -> ModelT:
    """Validate a namespace block, salvaging coercible fields on failure."""
    try:
        return model.model_validate(dict(data))
    except ValidationError:
        accepted: dict[str, Any] = {}
        for key, value in data.items():
            if key not in model.model_fields:
                accepted[key] = value
                continue
            try:
                model.model_validate({key: value})
            except ValidationError:
                warnings.append(ParseWarning.INVALID_FIELD)
                failed_fields.append(f"{namespace}.{key}")
                continue
            accepted[key] = value
        try:
            return model.model_validate(accepted)
        except ValidationError:
            warnings.append(ParseWarning.PARSE_FAILED)
            return model()


def _dedupe_warnings(warnings: list[ParseWarning]) -> tuple[ParseWarning, ...]:
    """Return warnings in first-seen order, without duplicates."""
    return tuple(dict.fromkeys(warnings))


class AndroidConfig(BaseModel):
    """The ``android_config`` block of a Ring push payload."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    title: str | None = None
    body: str | None = None
    tag: str | None = None
    notification_channel: str | None = Field(
        default=None,
        validation_alias=AliasChoices("notificationChannel", "channel", "notification_channel"),
    )
    category: str | None = None
    group_key: str | None = Field(
        default=None, validation_alias=AliasChoices("groupKey", "group_key")
    )
    expandable: bool | str | None = None
    expandable_text: str | None = Field(
        default=None, validation_alias=AliasChoices("expandableText", "expandable_text")
    )
    notification_count: int | None = Field(
        default=None, validation_alias=AliasChoices("notificationCount", "notification_count")
    )
    ui_style: UiStyle = Field(
        default=UiStyle.UNKNOWN, validation_alias=AliasChoices("uiStyle", "ui_style")
    )

    @field_validator("expandable", mode="before")
    @classmethod
    def _validate_expandable(cls, value: Any) -> bool | str | None:
        return _coerce_bool(value)

    @field_validator("ui_style", mode="before")
    @classmethod
    def _validate_ui_style(cls, value: Any) -> UiStyle:
        return _coerce_ui_style(value)


class AnalyticsData(BaseModel):
    """The ``analytics`` block of a Ring push payload."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    server_id: str | None = Field(
        default=None, validation_alias=AliasChoices("serverId", "server_id")
    )
    server_correlation_id: str | None = Field(
        default=None, validation_alias=AliasChoices("serverCorrelationId", "server_correlation_id")
    )
    subcategory: str | None = None
    mini_category: str | None = Field(
        default=None,
        validation_alias=AliasChoices("miniCategory", "minicategory", "mini_category"),
    )
    sent_at: str | int | float | None = Field(
        default=None, validation_alias=AliasChoices("sentAt", "sent_at")
    )
    triggered_at: str | int | float | None = Field(
        default=None, validation_alias=AliasChoices("triggeredAt", "triggered_at")
    )
    referring_item_type: str | None = Field(
        default=None, validation_alias=AliasChoices("referringItemType", "referring_item_type")
    )
    referring_item_id: str | None = Field(
        default=None, validation_alias=AliasChoices("referringItemId", "referring_item_id")
    )

    def sent_at_datetime(self) -> datetime | None:
        """Return ``sent_at`` as an aware datetime, or ``None``."""
        return _parse_datetime_value(self.sent_at)

    def triggered_at_datetime(self) -> datetime | None:
        """Return ``triggered_at`` as an aware datetime, or ``None``."""
        return _parse_datetime_value(self.triggered_at)


class ImgData(BaseModel):
    """The ``img`` block; URLs are redacted before storage."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    url: str | None = None
    snapshot_url: str | None = Field(
        default=None, validation_alias=AliasChoices("snapshotUrl", "snapshot_url")
    )
    snapshot_uuid: str | None = Field(
        default=None, validation_alias=AliasChoices("snapshotUuid", "snapshot_uuid")
    )

    @model_validator(mode="after")
    def _redact_urls(self) -> Self:
        if self.url:
            self.url = redact_push_url(self.url)
        if self.snapshot_url:
            self.snapshot_url = redact_push_url(self.snapshot_url)
        return self


class VideoData(BaseModel):
    """The ``video`` block; animation URLs are redacted before storage."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    animation_url: str | None = Field(
        default=None, validation_alias=AliasChoices("animationUrl", "animation_url")
    )
    animation_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("animationBaseUrl", "animation_base_url")
    )

    @model_validator(mode="after")
    def _redact_urls(self) -> Self:
        if self.animation_url:
            self.animation_url = redact_push_url(self.animation_url)
        if self.animation_base_url:
            self.animation_base_url = redact_push_url(self.animation_base_url)
        return self


class Navigation(BaseModel):
    """The ``navigation`` block; values are preserved verbatim except URL redaction."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    deeplink: str | bool | None = None
    external: str | bool | None = None
    web: str | bool | None = None

    @model_validator(mode="after")
    def _redact_urls(self) -> Self:
        for name in ("deeplink", "external", "web"):
            value = getattr(self, name)
            if isinstance(value, str):
                setattr(self, name, redact_push_url(value))
        return self


class ExtraData(BaseModel):
    """The ``data`` block of a Ring push payload."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str | None = None
    kind: str | None = None
    name: str | None = None
    product_name: str | None = Field(
        default=None, validation_alias=AliasChoices("product_name", "productName")
    )
    url: str | None = None
    url_title: str | None = Field(
        default=None, validation_alias=AliasChoices("url_title", "urlTitle")
    )
    zid: str | None = None
    device: dict[str, Any] | str | None = None
    location: dict[str, Any] | str | None = None

    @field_validator("device", "location", mode="before")
    @classmethod
    def _coerce_embedded_object(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{") and text.endswith("}"):
                try:
                    decoded = json.loads(text)
                except (TypeError, ValueError):
                    return value
                if isinstance(decoded, Mapping):
                    return dict(decoded)
        return value

    @model_validator(mode="after")
    def _redact_url(self) -> Self:
        if self.url:
            self.url = redact_push_url(self.url)
        return self


class RingPushPayload(BaseModel):
    """Typed, redacted result of parsing one OS push payload."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    version: str | int | float | None = None
    schema_version: PayloadVersion = PayloadVersion.UNKNOWN
    representation: PushRepresentation = PushRepresentation.EMPTY
    transport: PushTransport = PushTransport.UNKNOWN
    android_config: AndroidConfig = Field(default_factory=AndroidConfig)
    analytics: AnalyticsData = Field(default_factory=AnalyticsData)
    img: ImgData = Field(default_factory=ImgData)
    video: VideoData = Field(default_factory=VideoData)
    navigation: Navigation = Field(default_factory=Navigation)
    data: ExtraData = Field(default_factory=ExtraData)
    extra: dict[str, Any] = Field(default_factory=dict)
    warnings: tuple[ParseWarning, ...] = ()
    failed_namespaces: tuple[str, ...] = ()
    failed_fields: tuple[str, ...] = ()
    parsed: bool = False

    def redacted_dump(self) -> dict[str, Any]:
        """Return a credential-free, bounded mapping for diagnostics/metadata."""
        return {
            "version": _sanitise_value(self.version),
            "schema_version": self.schema_version.value,
            "representation": self.representation.value,
            "transport": self.transport.value,
            "android_config": _sanitise_value(self.android_config.model_dump()),
            "analytics": _sanitise_value(self.analytics.model_dump()),
            "img": _sanitise_value(self.img.model_dump()),
            "video": _sanitise_value(self.video.model_dump()),
            "navigation": _sanitise_value(self.navigation.model_dump()),
            "data": _sanitise_value(self.data.model_dump()),
            "extra": _sanitise_value(self.extra),
        }


def _coerce_version(
    payload: Mapping[str, Any], warnings: list[ParseWarning]
) -> tuple[str | int | float | None, PayloadVersion]:
    """Store the raw version and map a known string; never raise."""
    if "version" not in payload:
        warnings.append(ParseWarning.MISSING_VERSION)
        return None, PayloadVersion.UNKNOWN
    value = payload["version"]
    if value is None:
        warnings.append(ParseWarning.MISSING_VERSION)
        return None, PayloadVersion.UNKNOWN
    if isinstance(value, str):
        if not value.strip():
            warnings.append(ParseWarning.MISSING_VERSION)
            return value, PayloadVersion.UNKNOWN
        try:
            return value, PayloadVersion(value)
        except ValueError:
            warnings.append(ParseWarning.UNKNOWN_VERSION)
            return value, PayloadVersion.UNKNOWN
    if isinstance(value, bool):
        warnings.append(ParseWarning.UNKNOWN_VERSION)
        return None, PayloadVersion.UNKNOWN
    if isinstance(value, int | float):
        warnings.append(ParseWarning.UNKNOWN_VERSION)
        return value, PayloadVersion.UNKNOWN
    warnings.append(ParseWarning.UNKNOWN_VERSION)
    return None, PayloadVersion.UNKNOWN


def _as_mapping(
    payload: Mapping[str, Any] | str | None, warnings: list[ParseWarning]
) -> Mapping[str, Any] | None:
    """Coerce the input into a mapping, recording a typed warning on failure."""
    if payload is None:
        warnings.append(ParseWarning.NOT_A_MAPPING)
        return None
    if isinstance(payload, str):
        try:
            decoded = json.loads(payload)
        except (TypeError, ValueError):
            warnings.append(ParseWarning.INVALID_JSON)
            return None
        if not isinstance(decoded, Mapping):
            warnings.append(ParseWarning.NOT_A_MAPPING)
            return None
        return cast(Mapping[str, Any], decoded)
    if not isinstance(payload, Mapping):
        warnings.append(ParseWarning.NOT_A_MAPPING)
        return None
    return payload


def _empty_payload(*, transport: PushTransport, warnings: list[ParseWarning]) -> RingPushPayload:
    """Build the typed empty result used for every non-fatal input failure."""
    return RingPushPayload(
        version=None,
        schema_version=PayloadVersion.UNKNOWN,
        representation=PushRepresentation.EMPTY,
        transport=transport,
        warnings=_dedupe_warnings(warnings),
        parsed=False,
    )


def parse_push_payload(
    payload: Mapping[str, Any] | str | None,
    *,
    transport: str | PushTransport | None = None,
) -> RingPushPayload:
    """Parse flat or nested Ring OS push payloads without ever raising.

    ``payload`` may be a mapping, a JSON string, or ``None``. The transport is
    caller-supplied and never inferred. Every field failure becomes a typed
    warning; unknown versions still parse every namespace.
    """
    resolved_transport = _coerce_transport(transport)
    warnings: list[ParseWarning] = []
    try:
        mapping = _as_mapping(payload, warnings)
        if mapping is None:
            return _empty_payload(transport=resolved_transport, warnings=warnings)
        return _parse_mapping(mapping, transport=resolved_transport, warnings=warnings)
    except Exception:  # noqa: BLE001 - final guard: never let a payload kill ingest
        warnings.append(ParseWarning.PARSE_FAILED)
        return _empty_payload(transport=resolved_transport, warnings=warnings)


def _parse_mapping(
    payload: Mapping[str, Any], *, transport: PushTransport, warnings: list[ParseWarning]
) -> RingPushPayload:
    """Parse an already-coerced mapping into the typed payload."""
    raw = dict(payload.items())
    representation = _detect_representation(raw)
    if representation is PushRepresentation.EMPTY:
        warnings.append(ParseWarning.EMPTY_PAYLOAD)
    version, schema_version = _coerce_version(raw, warnings)

    consumed: set[str] = {"version"}
    nested_blocks: dict[str, Mapping[str, Any]] = {}
    invalid_namespaces: set[str] = set()
    for namespace, keys in _NAMESPACE_KEYS.items():
        for key in keys:
            if key not in raw:
                continue
            consumed.add(key)
            value = raw[key]
            if isinstance(value, Mapping):
                nested_blocks[namespace] = value
            else:
                invalid_namespaces.add(namespace)
            break

    flat_blocks: dict[str, dict[str, Any]] = {namespace: {} for namespace in _NAMESPACE_KEYS}
    for key, value in raw.items():
        if not isinstance(key, str) or key in consumed:
            continue
        flat_namespace, leaf = _split_flat(key)
        if flat_namespace is None:
            continue
        consumed.add(key)
        if _is_secret_key(leaf):
            continue
        flat_blocks[flat_namespace][_normalise_namespace_key(flat_namespace, leaf)] = value

    failed_namespaces: list[str] = []
    failed_fields: list[str] = []
    blocks: dict[str, dict[str, Any]] = {}
    for namespace, block in flat_blocks.items():
        merged = dict(block)
        nested = nested_blocks.get(namespace)
        if nested is not None:
            merged.update(_normalise_namespace_keys(namespace, nested))
        blocks[namespace] = merged
        if namespace in invalid_namespaces:
            warnings.append(ParseWarning.INVALID_NAMESPACE)
            failed_namespaces.append(namespace)

    android_config = _validate_lenient(
        AndroidConfig,
        blocks["android_config"],
        namespace="android_config",
        warnings=warnings,
        failed_fields=failed_fields,
    )
    analytics = _validate_lenient(
        AnalyticsData,
        blocks["analytics"],
        namespace="analytics",
        warnings=warnings,
        failed_fields=failed_fields,
    )
    img = _validate_lenient(
        ImgData, blocks["img"], namespace="img", warnings=warnings, failed_fields=failed_fields
    )
    video = _validate_lenient(
        VideoData,
        blocks["video"],
        namespace="video",
        warnings=warnings,
        failed_fields=failed_fields,
    )
    navigation = _validate_lenient(
        Navigation,
        blocks["navigation"],
        namespace="navigation",
        warnings=warnings,
        failed_fields=failed_fields,
    )
    data = _validate_lenient(
        ExtraData,
        blocks["data"],
        namespace="data",
        warnings=warnings,
        failed_fields=failed_fields,
    )

    extra_raw = {key: value for key, value in raw.items() if key not in consumed}
    sanitised_extra = _sanitise_value(extra_raw)
    extra: dict[str, Any] = sanitised_extra if isinstance(sanitised_extra, dict) else {}

    return RingPushPayload(
        version=version,
        schema_version=schema_version,
        representation=representation,
        transport=transport,
        android_config=android_config,
        analytics=analytics,
        img=img,
        video=video,
        navigation=navigation,
        data=data,
        extra=extra,
        warnings=_dedupe_warnings(warnings),
        failed_namespaces=tuple(dict.fromkeys(failed_namespaces)),
        failed_fields=tuple(dict.fromkeys(failed_fields)),
        parsed=representation is not PushRepresentation.EMPTY,
    )


def normalise_channel_id(value: str | None) -> KnownChannel | None:
    """Normalise an observed channel-id spelling onto a known channel, or ``None``."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"[^0-9A-Za-z]+", "_", value.strip()).upper().strip("_")
    if not text:
        return None
    if text.startswith("RING_"):
        text = text[len("RING_") :]
    if text.endswith("_NOTIFICATION_CHANNEL"):
        text = text[: -len("_NOTIFICATION_CHANNEL")]
    if text.endswith("_CHANNEL"):
        text = text[: -len("_CHANNEL")]
    text = text.strip("_").lower()
    if not text:
        return None
    try:
        return KnownChannel(text)
    except ValueError:
        return None


def channel_mapping(value: str | None) -> ChannelMapping | None:
    """Return the confidence-labelled hint for a channel id, or ``None``."""
    channel = normalise_channel_id(value)
    if channel is None:
        return None
    return CHANNEL_MAPPINGS.get(channel)


def _category_tokens(value: str | None) -> set[str]:
    """Split a category value into lowercase alphanumeric tokens."""
    if not isinstance(value, str):
        return set()
    return {token for token in re.split(r"[^0-9a-z]+", value.lower()) if token}


def category_hint(value: str | None) -> EventCategory:
    """Map confirmed category tokens onto an existing ``EventCategory`` hint."""
    tokens = _category_tokens(value)
    for matched, category in _CATEGORY_TOKENS:
        if tokens & matched:
            return category
    return EventCategory.ABSTAINED


def egress_event_types(payload: RingPushPayload) -> frozenset[str]:
    """Return only egress types the existing notification vocabulary recognises."""
    egress: set[str] = set()
    mapping = channel_mapping(payload.android_config.notification_channel)
    if mapping is not None:
        egress.update(mapping.egress)
    for token in _category_tokens(payload.android_config.category):
        hinted = _CATEGORY_EGRESS.get(token)
        if hinted is not None:
            egress.add(hinted)
    return frozenset(egress & EGRESS_EVENT_TYPES)


def _local_media_uri(value: str | None) -> str | None:
    """Accept only a local ``media/`` server path, never an external URL."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or "://" in candidate or candidate.startswith("//"):
        return None
    if candidate.lstrip("/").startswith(_LOCAL_MEDIA_PREFIX):
        return candidate
    return None


def to_camera_event(
    payload: RingPushPayload,
    *,
    camera_id: str,
    event_id: str,
    timestamp: datetime | None = None,
    snapshot_uri: str | None = None,
    media_uri: str | None = None,
) -> CameraEvent:
    """Map a parsed payload onto existing ``CameraEvent`` fields only.

    Both identifiers come from the caller; this mapper never infers a Lookout
    camera from ``data.zid``/``data.device`` or an event id from
    ``analytics.server_id``. Remote URLs are discarded from the local media
    fields and the metadata is credential-free.
    """
    if not camera_id:
        raise ValueError("camera_id must be a non-empty string")
    if not event_id:
        raise ValueError("event_id must be a non-empty string")

    normalised_channel = normalise_channel_id(payload.android_config.notification_channel)
    title = payload.android_config.title
    summary = f"Ring push: {title}" if title else "Ring push notification"
    reference = payload.analytics.server_id or payload.data.id
    metadata: dict[str, Any] = {
        "source": "ring_push",
        "push": payload.redacted_dump(),
        "push_media": {
            "snapshot_available": bool(payload.img.snapshot_url or payload.img.url),
            "animation_available": bool(payload.video.animation_url),
        },
        "push_reference": reference,
        "push_channel": normalised_channel.value if normalised_channel is not None else None,
        "push_category": payload.android_config.category,
    }

    return CameraEvent(
        id=f"{PUSH_EVENT_ID_PREFIX}{event_id}",
        camera_id=camera_id,
        timestamp=timestamp or datetime.now(UTC),
        category=category_hint(payload.android_config.category or payload.data.kind),
        threat_level=ThreatLevel.LOW,
        summary=summary,
        metrics=DetectionMetrics(),
        media_uri=_local_media_uri(media_uri),
        snapshot_uri=_local_media_uri(snapshot_uri),
        metadata=metadata,
        native_provider="ring",
        native_event_id=event_id,
    )
