"""Typed async client for the Ring EVM history and cloud-media endpoints.

This module is deliberately self-contained: it depends only on ``httpx``,
``pydantic``, ``lookout.config.schema`` and the standard library so that
``ring_native`` can import it without a module cycle. It does **not** cut the
media plane over — the existing ``device.async_history()`` + go2rtc + snapshot
chain remains the fallback for every unconfirmed behaviour.

The request body and pagination below are pinned *candidates*, not confirmed
protocol facts. See ``docs/reverse-engineering/ring-evm-history-status.md``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from lookout.config.schema import RingConfig

logger = logging.getLogger(__name__)

# A signed media URL is a credential. httpx logs every request at INFO, so pin
# its logger above INFO before any media request can run.
logging.getLogger("httpx").setLevel(logging.WARNING)

EVM_HISTORY_PATH = "evm/v3/history/events"
EVM_ACTIVITY_FEED_PATH = "evm/v2/activity_feed/events"
EVM_EVENT_PATH = "evm/v2/history/events/{event_id}"
DEFAULT_EVM_USER_AGENT = "android:com.ringapp"
MAX_MEDIA_BYTES = 64 * 1024 * 1024

# Audit markers only: these record which probe candidate pinned the request
# shape in ``docs/reverse-engineering/ring-evm-history-status.md``. They are
# never read when building a request.
# The measured history event-query candidates were all rejected, so no history
# request is pinned. The activity feed was accepted with the shipped #77 GET.
PINNED_HISTORY_PROBE_CANDIDATE: str | None = None
PINNED_FEED_PROBE_CANDIDATE: str | None = "feed_repro"

_SNAPSHOT_URL_KEYS = ("url", "snapshotUrl", "snapshot_url", "thumbnailUrl", "thumbnail_url")
_MAX_SNAPSHOT_URL_DEPTH = 4


class MediaKind(StrEnum):
    """Classification of a Ring cloud media reference."""

    MP4 = "mp4"
    HLS = "hls"
    DASH = "dash"
    WEBM = "webm"
    UNKNOWN = "unknown"


def media_kind_for(content_type: str | None) -> MediaKind:
    """Classify a MIME content type (case/parameters tolerated)."""
    if not content_type:
        return MediaKind.UNKNOWN
    normalized = content_type.split(";", 1)[0].strip().lower()
    if normalized in {"video/mp4", "application/mp4"}:
        return MediaKind.MP4
    if normalized in {
        "application/x-mpegurl",
        "application/vnd.apple.mpegurl",
        "audio/mpegurl",
        "audio/x-mpegurl",
    }:
        return MediaKind.HLS
    if normalized == "application/dash+xml":
        return MediaKind.DASH
    if normalized == "video/webm":
        return MediaKind.WEBM
    return MediaKind.UNKNOWN


def is_mp4_payload(content: bytes) -> bool:
    """Return whether ``content`` carries an MP4 ``ftyp`` box near the start."""
    return b"ftyp" in content[:64]


def redact_url(url: str) -> str:
    """Strip userinfo, query and fragment from a URL, keeping host and path.

    Non-URL strings are returned unchanged. This is the single URL sanitiser
    used before any diagnostic or metadata value is persisted.
    """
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


@dataclass(frozen=True)
class MediaProbe:
    """Outcome of validating a media reference without exposing its URL."""

    kind: MediaKind
    content_type: str | None = None
    content: bytes | None = None
    reason: str | None = None

    @property
    def usable(self) -> bool:
        """Whether the probe carries validated MP4 bytes."""
        return self.content is not None and self.kind is MediaKind.MP4


class RingEvmError(RuntimeError):
    """Raised when a Ring EVM request fails (message is always fixed text)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        status_code: int | None = None,
        content_type: str | None = None,
    ) -> None:
        super().__init__(message)
        # Typed, non-sensitive diagnostics: never a URL, body, token or device id.
        self.reason = reason
        self.status_code = status_code
        self.content_type = content_type


class RingEvmAuthError(RingEvmError):
    """Raised when the Ring EVM access token is missing or rejected."""


class RingEvmResponseError(RingEvmError):
    """Raised when a Ring EVM response cannot be interpreted."""


class RingEvmCv(BaseModel):
    """CV block of a Ring EVM event (camelCase wire names or snake aliases)."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    person_detected: bool | None = Field(
        default=None, validation_alias=AliasChoices("personDetected", "person_detected")
    )
    other_motion: bool | None = Field(
        default=None, validation_alias=AliasChoices("otherMotion", "other_motion")
    )
    detection_type: str | None = Field(
        default=None, validation_alias=AliasChoices("detectionType", "detection_type")
    )
    profiles: list[Any] = Field(default_factory=list)
    detection_details: list[Any] | dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("detectionDetails", "detection_details")
    )


class RingCloudMedia(BaseModel):
    """A single Ring cloud media reference; the URL is never rendered."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    url: str | None = Field(default=None, repr=False)
    manifest_id: str | None = Field(
        default=None, validation_alias=AliasChoices("manifestId", "manifest_id")
    )
    file_type: str | None = Field(
        default=None, validation_alias=AliasChoices("fileType", "file_type")
    )
    file_family: str | None = Field(
        default=None, validation_alias=AliasChoices("fileFamily", "file_family")
    )
    custom_metadata: dict[str, Any] | None = Field(
        default=None, repr=False, validation_alias=AliasChoices("customMetadata", "custom_metadata")
    )
    is_e2ee: bool = Field(default=False, validation_alias=AliasChoices("isE2ee", "is_e2ee", "e2ee"))
    pre_roll_duration: float | None = Field(
        default=None, validation_alias=AliasChoices("preRollDuration", "pre_roll_duration")
    )
    playback_duration: float | None = Field(
        default=None, validation_alias=AliasChoices("playbackDuration", "playback_duration")
    )

    def media_kind(self) -> MediaKind:
        """Classify the media, falling back to the URL path suffix."""
        if self.file_type:
            kind = media_kind_for(self.file_type)
            if kind is not MediaKind.UNKNOWN:
                return kind
            label = self.file_type.strip().lower()
            if label in {kind.value for kind in MediaKind}:
                return MediaKind(label)
        if self.url:
            path = urlsplit(self.url).path.lower()
            for suffix, kind in (
                (".mp4", MediaKind.MP4),
                (".m3u8", MediaKind.HLS),
                (".mpd", MediaKind.DASH),
                (".webm", MediaKind.WEBM),
            ):
                if path.endswith(suffix):
                    return kind
        return MediaKind.UNKNOWN

    def public_descriptor(self) -> dict[str, Any]:
        """Return the URL-free descriptor safe for event metadata."""
        return {
            "available": bool(self.url),
            "kind": self.media_kind().value,
            "manifest_id": self.manifest_id,
            "file_type": self.file_type,
            "file_family": self.file_family,
            "is_e2ee": self.is_e2ee,
            "pre_roll_duration": self.pre_roll_duration,
            "playback_duration": self.playback_duration,
        }


def _first_snapshot_url(value: Any, *, depth: int = 0) -> str | None:
    """Return the first string under a known snapshot/thumbnail key.

    The walk is bounded so a hostile or deeply nested payload cannot recurse
    without limit. The value is returned to the caller for redaction; this
    helper never logs and never renders it.
    """
    if value is None or depth > _MAX_SNAPSHOT_URL_DEPTH:
        return None
    if isinstance(value, dict):
        for key in _SNAPSHOT_URL_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        for nested in value.values():
            found = _first_snapshot_url(nested, depth=depth + 1)
            if found:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for nested in value:
            found = _first_snapshot_url(nested, depth=depth + 1)
            if found:
                return found
    return None


_MEASURED_MEDIA_VISUALIZATIONS = (
    "cloud_media_visualization",
    "local_media_visualization",
)


def _measured_visualization_media(container: Any) -> list[dict[str, Any]]:
    """Return media rows under the measured visualization path.

    The live activity feed nests media at
    ``visualizations_with_context.visualizations.<kind>.media``. The walk is an
    explicit, bounded path: no generic deep search, and nothing outside the two
    named visualization kinds is read.
    """
    if not isinstance(container, dict):
        return []
    visualizations = container.get("visualizations")
    if not isinstance(visualizations, dict):
        return []
    rows: list[dict[str, Any]] = []
    for kind in _MEASURED_MEDIA_VISUALIZATIONS:
        visualization = visualizations.get(kind)
        if not isinstance(visualization, dict):
            continue
        media = visualization.get("media")
        if isinstance(media, list):
            rows.extend(item for item in media if isinstance(item, dict))
    return rows


class RingEvmEvent(BaseModel):
    """A Ring EVM history event, tolerating camelCase and snake-case fields."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    event_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("eventId", "event_id", "id"),
        coerce_numbers_to_str=True,
    )
    source_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("sourceId", "source_id"),
        coerce_numbers_to_str=True,
    )
    source_type: str | None = Field(
        default=None, validation_alias=AliasChoices("sourceType", "source_type")
    )
    event_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("eventType", "event_type", "type"),
    )
    subtype: str | None = Field(default=None)
    start_time: str | int | float | None = Field(
        default=None, validation_alias=AliasChoices("startTime", "start_time")
    )
    end_time: str | int | float | None = Field(
        default=None, validation_alias=AliasChoices("endTime", "end_time")
    )
    duration_ms: int | float | None = Field(
        default=None, validation_alias=AliasChoices("durationMs", "duration_ms")
    )
    state: str | None = Field(default=None)
    is_active: bool | None = Field(
        default=None, validation_alias=AliasChoices("isActive", "is_active")
    )
    is_favorite: bool | None = Field(
        default=None, validation_alias=AliasChoices("isFavorite", "is_favorite")
    )
    is_watched: bool | None = Field(
        default=None, validation_alias=AliasChoices("isWatched", "is_watched")
    )
    low_confidence: bool | None = Field(
        default=None, validation_alias=AliasChoices("lowConfidence", "low_confidence")
    )
    cv: RingEvmCv | None = Field(default=None)
    media: list[RingCloudMedia] = Field(
        default_factory=list, validation_alias=AliasChoices("media", "medias")
    )
    visualizations: list[Any] | dict[str, Any] | None = Field(default=None, repr=False)
    # The measured feed envelope carries signed media URLs inside this block;
    # keep it typed and out of the repr so a raw URL can never be rendered.
    visualizations_with_context: dict[str, Any] | None = Field(default=None, repr=False)
    device: dict[str, Any] | None = Field(default=None, repr=False)
    credentials: Any | None = Field(default=None, repr=False, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _lift_measured_media(cls, data: Any) -> Any:
        """Surface the measured nested media as the event's media list."""
        if not isinstance(data, dict):
            return data
        if data.get("media") or data.get("medias"):
            return data
        measured = _measured_visualization_media(data.get("visualizations_with_context"))
        if not measured:
            return data
        return {**data, "media": measured}

    @property
    def started_at(self) -> datetime | None:
        """Return the event start time as an aware UTC datetime."""
        return _parse_evm_time(self.start_time)

    def snapshot_url(self) -> str | None:
        """Return the first visualization/thumbnail URL without rendering it."""
        return _first_snapshot_url(self.visualizations)

    def primary_media(self) -> RingCloudMedia | None:
        """Return the best downloadable, non-E2EE media reference."""
        candidates = [media for media in self.media if media.url and not media.is_e2ee]
        if not candidates:
            return None
        order = {
            MediaKind.MP4: 0,
            MediaKind.HLS: 1,
            MediaKind.DASH: 2,
            MediaKind.WEBM: 3,
            MediaKind.UNKNOWN: 4,
        }
        return min(candidates, key=lambda media: order[media.media_kind()])


def event_from_push_body(body: dict[str, Any] | None) -> RingEvmEvent | None:
    """Map a SignalR ``push_event`` body onto the typed EVM event model.

    The push transport is **not** implemented; this inert mapper only pins the
    event-plane parity described in
    ``docs/reverse-engineering/ring-push-event-status.md``. It never logs and
    never returns a payload dictionary.
    """
    if not isinstance(body, dict):
        return None
    raw_event = body.get("event")
    if not isinstance(raw_event, dict):
        return None
    candidates = dict(raw_event)
    if not candidates.get("sourceId") and not candidates.get("source_id"):
        for device_key in ("deviceData", "device_data"):
            device_data = body.get(device_key)
            if not isinstance(device_data, dict):
                continue
            for id_key in ("deviceId", "device_id", "id"):
                device_id = device_data.get(id_key)
                if device_id:
                    candidates["sourceId"] = str(device_id)
                    break
            if candidates.get("sourceId"):
                break
    try:
        event = RingEvmEvent.model_validate(candidates)
    except ValueError:
        return None
    if not event.event_id:
        return None
    return event


@dataclass(frozen=True)
class RingEvmHistoryPage:
    """One page of Ring EVM history events."""

    events: tuple[RingEvmEvent, ...]
    next_page: int | None


def _parse_evm_time(value: Any) -> datetime | None:
    """Parse an ISO-8601 or epoch seconds/millis value into aware UTC."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)):
        number = float(value)
        if abs(number) >= 1e12:
            number /= 1000.0
        try:
            return datetime.fromtimestamp(number, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return _parse_evm_time(datetime.fromisoformat(stripped.replace("Z", "+00:00")))
        except ValueError:
            pass
        try:
            return _parse_evm_time(float(stripped))
        except ValueError:
            return None
    return None


def _format_evm_time(value: datetime) -> str:
    """Render a datetime as the pinned ISO-8601 ``Z`` request literal."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_event_dicts(body: Any) -> list[Any]:
    """Return the raw event list from a measured envelope or the legacy shapes.

    The measured activity-feed body is a JSON object whose ``events`` value is a
    **mapping keyed by event id**. That one measured shape is accepted alongside
    the bare list and the legacy ``events``/``items``/``data`` lists. No generic
    recursive search is performed: any other shape stays ``unexpected_shape``.
    """
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in ("events", "items", "data"):
            value = body.get(key)
            if isinstance(value, list):
                return value
        events = body.get("events")
        if isinstance(events, dict) and all(isinstance(item, dict) for item in events.values()):
            return list(events.values())
        raise RingEvmResponseError(
            "Ring EVM history response had no event list", reason="unexpected_shape"
        )
    raise RingEvmResponseError(
        "Ring EVM history response had an unexpected shape", reason="unexpected_shape"
    )


def _extract_single_event(body: Any) -> dict[str, Any] | None:
    """Return a single event dict from a bare object or ``event``/``data`` wrapper."""
    if not isinstance(body, dict):
        return None
    for key in ("event", "data"):
        nested = body.get(key)
        if isinstance(nested, dict):
            return nested
    return body


def _next_page(body: Any, *, page: int, limit: int) -> int | None:
    """Return the next page index, or ``None`` when the page is the last one.

    The wire pagination is unconfirmed; ``hasMore``, ``total`` and
    ``nextPageToken`` are all treated as evidence that another offset page
    exists. Overlapping rows are harmless because ``poll_events()`` dedups.
    """
    if not isinstance(body, dict):
        return None
    has_more = body.get("hasMore", body.get("has_more"))
    if has_more is True:
        return page + 1
    total = body.get("total")
    if isinstance(total, int) and not isinstance(total, bool) and (page + 1) * limit < total:
        return page + 1
    token = body.get("nextPageToken") or body.get("next_page_token")
    if token:
        return page + 1
    return None


def _parse_event_rows(payload: Any, *, device_id: str | None = None) -> list[RingEvmEvent]:
    """Parse raw event rows, optionally dropping rows from a foreign source."""
    events: list[RingEvmEvent] = []
    for raw in _extract_event_dicts(payload):
        if not isinstance(raw, dict):
            continue
        try:
            event = RingEvmEvent.model_validate(raw)
        except ValueError:
            continue
        if device_id is not None and event.source_id and str(event.source_id) != str(device_id):
            continue
        events.append(event)
    return events


class RingEvmClient:
    """Async Ring EVM history/media client with fixed, redacted error text."""

    def __init__(
        self,
        config: RingConfig | None = None,
        *,
        access_token: str | None = None,
        token_provider: Any | None = None,
        client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        hardware_id: str | None = None,
        user_agent: str | None = None,
        client_api_version: int | str | None = None,
    ) -> None:
        self._config = config or RingConfig()
        self._access_token = access_token
        self._token_provider = token_provider
        self._client = client
        self._owns_client = client is None
        self.base_url = (base_url or self._config.api_url).rstrip("/")
        self.timeout = float(timeout if timeout is not None else self._config.timeout_seconds)
        self._hardware_id = str(hardware_id) if hardware_id else None
        self._client_api_version = (
            str(client_api_version) if client_api_version is not None else None
        )
        self._user_agent = self._config.api_user_agent or user_agent or DEFAULT_EVM_USER_AGENT

    def __repr__(self) -> str:
        return f"RingEvmClient(base_url={self.base_url!r})"

    async def close(self) -> None:
        """Close the owned HTTP client (an injected client is never closed)."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout), follow_redirects=False
            )
            self._owns_client = True
        return self._client

    def _resolve_token(self) -> str | None:
        if self._access_token:
            return self._access_token
        if self._token_provider is None:
            return None
        try:
            token = self._token_provider()
        except Exception:  # noqa: BLE001 - a broken token source is auth failure
            return None
        return str(token) if token else None

    def _request_headers(self, *, json_body: bool) -> dict[str, str]:
        token = self._resolve_token()
        if not token:
            raise RingEvmAuthError(
                "Ring EVM access token is unavailable", reason="auth_unavailable"
            )
        headers = {
            "accept": "application/json",
            "authorization": f"Bearer {token}",
            "user-agent": self._user_agent,
        }
        if self._hardware_id:
            headers["hardware_id"] = self._hardware_id
        if self._client_api_version is not None:
            headers["client-api-version"] = self._client_api_version
        if json_body:
            headers["content-type"] = "application/json"
        return headers

    def _media_headers(self) -> dict[str, str]:
        # The signed URL is the only credential presented to the CDN; the Ring
        # bearer token must never accompany a media request.
        return {"accept": "*/*", "user-agent": self._user_agent}

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        status = response.status_code
        content_type = response.headers.get("content-type")
        if status in (401, 403):
            raise RingEvmAuthError(
                f"Ring EVM request was rejected (HTTP {status})",
                reason="auth_rejected",
                status_code=status,
                content_type=content_type,
            )
        if 300 <= status < 400:
            raise RingEvmResponseError(
                f"Ring EVM request was redirected (HTTP {status})",
                reason="redirected",
                status_code=status,
                content_type=content_type,
            )
        if status == 429:
            raise RingEvmResponseError(
                f"Ring EVM request was rate limited (HTTP {status})",
                reason="rate_limited",
                status_code=status,
                content_type=content_type,
            )
        if status >= 500:
            raise RingEvmResponseError(
                f"Ring EVM upstream failed (HTTP {status})",
                reason="upstream_failed",
                status_code=status,
                content_type=content_type,
            )
        if status >= 400:
            raise RingEvmResponseError(
                f"Ring EVM request was rejected (HTTP {status})",
                reason="http_rejected",
                status_code=status,
                content_type=content_type,
            )

    async def get_events(
        self,
        device_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        page: int = 0,
        limit: int = 50,
    ) -> RingEvmHistoryPage:
        """Fetch one page of Ring EVM history events."""
        page = max(0, int(page))
        limit = max(1, int(limit))
        body: dict[str, Any] = {
            "sourceId": str(device_id),
            "limit": limit,
            "offset": page * limit,
        }
        if since is not None:
            body["startTime"] = _format_evm_time(since)
        if until is not None:
            body["endTime"] = _format_evm_time(until)
        url = f"{self.base_url}/{EVM_HISTORY_PATH}"
        try:
            response = await self._http().post(
                url,
                json=body,
                headers=self._request_headers(json_body=True),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise RingEvmError(
                "Ring EVM history request failed: network error", reason="network_error"
            ) from exc
        self._raise_for_status(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RingEvmResponseError(
                "Ring EVM history response was not valid JSON",
                reason="non_json",
                content_type=response.headers.get("content-type"),
            ) from exc
        return RingEvmHistoryPage(
            events=tuple(_parse_event_rows(payload, device_id=device_id)),
            next_page=_next_page(payload, page=page, limit=limit),
        )

    async def get_activity_feed(
        self,
        device_id: str | None = None,
        *,
        since: datetime | None = None,
        page: int = 0,
        limit: int = 50,
    ) -> RingEvmHistoryPage:
        """Fetch one page of the Ring EVM activity feed (GET with query params)."""
        page = max(0, int(page))
        limit = max(1, int(limit))
        params: dict[str, Any] = {"limit": limit, "offset": page * limit}
        if device_id is not None:
            params["sourceId"] = str(device_id)
        if since is not None:
            params["startTime"] = _format_evm_time(since)
        url = f"{self.base_url}/{EVM_ACTIVITY_FEED_PATH}"
        try:
            response = await self._http().get(
                url,
                params=params,
                headers=self._request_headers(json_body=False),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise RingEvmError(
                "Ring EVM activity feed request failed: network error", reason="network_error"
            ) from exc
        self._raise_for_status(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RingEvmResponseError(
                "Ring EVM activity feed response was not valid JSON",
                reason="non_json",
                content_type=response.headers.get("content-type"),
            ) from exc
        return RingEvmHistoryPage(
            events=tuple(_parse_event_rows(payload, device_id=device_id)),
            next_page=_next_page(payload, page=page, limit=limit),
        )

    async def get_event(self, event_id: str) -> RingEvmEvent | None:
        """Fetch a single Ring EVM event by id, returning ``None`` for 404."""
        path = EVM_EVENT_PATH.format(event_id=quote(str(event_id), safe=""))
        url = f"{self.base_url}/{path}"
        try:
            response = await self._http().get(
                url,
                headers=self._request_headers(json_body=False),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise RingEvmError(
                "Ring EVM event request failed: network error", reason="network_error"
            ) from exc
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RingEvmResponseError(
                "Ring EVM event response was not valid JSON",
                reason="non_json",
                content_type=response.headers.get("content-type"),
            ) from exc
        raw = _extract_single_event(payload)
        if raw is None:
            raise RingEvmResponseError(
                "Ring EVM event response had an unexpected shape", reason="unexpected_shape"
            )
        try:
            return RingEvmEvent.model_validate(raw)
        except ValueError as exc:
            raise RingEvmResponseError(
                "Ring EVM event response was malformed", reason="malformed_event"
            ) from exc

    async def fetch_media(
        self, media: RingCloudMedia | None, *, max_bytes: int = MAX_MEDIA_BYTES
    ) -> MediaProbe:
        """Validate a media reference, downloading only content-typed MP4.

        The downloaded MP4 bytes are returned verbatim (never re-encoded), so
        any audio track Ring included is preserved for the caller.
        """
        if media is None or not media.url:
            return MediaProbe(kind=MediaKind.UNKNOWN, reason="missing_url")
        if media.is_e2ee:
            return MediaProbe(kind=MediaKind.UNKNOWN, reason="e2ee_unsupported")
        try:
            async with self._http().stream(
                "GET",
                media.url,
                headers=self._media_headers(),
                timeout=self.timeout,
                follow_redirects=True,
            ) as response:
                if response.status_code >= 400:
                    return MediaProbe(kind=MediaKind.UNKNOWN, reason="http_error")
                content_type = response.headers.get("content-type")
                kind = media_kind_for(content_type)
                if kind is not MediaKind.MP4:
                    reason = {
                        MediaKind.HLS: "hls_not_downloadable",
                        MediaKind.DASH: "dash_not_downloadable",
                        MediaKind.WEBM: "webm_not_mp4",
                    }.get(kind, "unsupported_content_type")
                    return MediaProbe(kind=kind, content_type=content_type, reason=reason)
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > max_bytes:
                        return MediaProbe(
                            kind=MediaKind.MP4,
                            content_type=content_type,
                            reason="media_too_large",
                        )
                payload = bytes(content)
                if not is_mp4_payload(payload):
                    return MediaProbe(
                        kind=MediaKind.MP4,
                        content_type=content_type,
                        reason="invalid_mp4_payload",
                    )
                return MediaProbe(kind=MediaKind.MP4, content_type="video/mp4", content=payload)
        except httpx.HTTPError:
            return MediaProbe(kind=MediaKind.UNKNOWN, reason="network_error")
