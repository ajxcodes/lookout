"""Named event searches that survive reloads.

A saved search is *data*: the canonical filter object a viewer rebuilds from its
own controls. It is deliberately independent of the event table, so applying it
always goes through the same ``api/events`` parameters a manual interaction
would use. Relative time presets are stored as tokens (:data:`TIME_PRESETS`),
never as frozen instants, so reopening yesterday's "last 24h" search resolves a
fresh window while a custom range keeps its absolute UTC bounds.

This module imports only the standard library, :mod:`lookout.domain.models` and
:mod:`lookout.domain.event_filters`, keeping the domain free of adapter and web
framework dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

from lookout.domain.event_filters import resolve_event_filter
from lookout.domain.models import ThreatLevel

#: Relative/custom time tokens accepted by a saved search.
TIME_PRESETS: tuple[str, ...] = ("any", "hour", "day", "24h", "custom")

#: Operator-supplied text is trimmed and capped before it is persisted.
NAME_MAX_LENGTH = 80
QUERY_MAX_LENGTH = 500
ZONE_MAX_LENGTH = 80
ENTITY_MAX_LENGTH = 120
CAMERA_ID_MAX_LENGTH = 120

#: Top-level and nested keys the strict parser accepts.
_FILTER_FIELDS = frozenset(
    {
        "version",
        "filter",
        "category",
        "query",
        "camera_ids",
        "zone_id",
        "entity",
        "min_threat",
        "time",
    }
)
_TIME_FIELDS = frozenset({"preset", "start", "end"})
_QUERY_MARKER = "saved"


class SavedSearchError(ValueError):
    """A saved search fails validation and the route maps it to HTTP 422."""


class DuplicateSavedSearchNameError(SavedSearchError):
    """A saved search name already exists (case-insensitively)."""


def _utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC instant."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_moment(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into an aware UTC instant."""
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str):
        try:
            return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _optional_moment(value: Any, *, field_name: str) -> datetime | None:
    """Return ``None`` for an absent value, otherwise a parsed UTC instant."""
    if value is None:
        return None
    moment = _parse_moment(value)
    if moment is None:
        raise SavedSearchError(f"Saved search {field_name} must be an ISO-8601 timestamp")
    return moment


def _normalize_text(value: Any, *, limit: int) -> str:
    """Collapse whitespace, trim, and cap operator text at ``limit``."""
    return " ".join(str(value or "").split())[:limit]


def normalize_saved_search_name(value: Any) -> str:
    """Return the trimmed, whitespace-collapsed display name."""
    name = " ".join(str(value or "").split())
    if not name:
        raise SavedSearchError("A saved search needs a name")
    if len(name) > NAME_MAX_LENGTH:
        raise SavedSearchError(f"A saved search name is limited to {NAME_MAX_LENGTH} characters")
    return name


def saved_search_name_key(name: str) -> str:
    """Return the case-insensitive uniqueness key for a display name."""
    return normalize_saved_search_name(name).casefold()


@dataclass(frozen=True)
class SavedSearchTimeRange:
    """A relative preset, or a custom absolute UTC window."""

    preset: str = "any"
    start: datetime | None = None
    end: datetime | None = None

    def __post_init__(self) -> None:
        preset = str(self.preset or "any").strip().lower()
        if preset not in TIME_PRESETS:
            raise SavedSearchError(f"Unknown saved search time preset: {self.preset!r}")
        start = _optional_moment(self.start, field_name="start")
        end = _optional_moment(self.end, field_name="end")
        if preset == "custom":
            if start is None or end is None:
                raise SavedSearchError("A custom saved search range needs both start and end")
            if start >= end:
                raise SavedSearchError("A custom saved search range must end after it starts")
        else:
            if start is not None or end is not None:
                raise SavedSearchError(
                    f"The {preset!r} saved search preset does not accept timestamps"
                )
            start = None
            end = None
        object.__setattr__(self, "preset", preset)
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, strict: bool = True) -> SavedSearchTimeRange:
        """Parse a nested time mapping, rejecting unknown keys in strict mode."""
        if not isinstance(data, Mapping):
            raise SavedSearchError("Saved search time must be an object")
        if strict:
            unknown = sorted(str(key) for key in data if key not in _TIME_FIELDS)
            if unknown:
                raise SavedSearchError(f"Unknown saved search time field(s): {', '.join(unknown)}")
        return cls(
            preset=str(data.get("preset") or "any"),
            start=data.get("start"),
            end=data.get("end"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe time object (non-custom presets keep null bounds)."""
        return {
            "preset": self.preset,
            "start": self.start.isoformat() if self.start is not None else None,
            "end": self.end.isoformat() if self.end is not None else None,
        }


def resolve_time_window(
    time_range: SavedSearchTimeRange,
    now: datetime,
    day_start: datetime | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Resolve a saved time range into one concrete ``(start, end)`` window.

    Relative presets roll forward from ``now``; a custom range keeps its stored
    UTC instants. ``day_start`` lets a caller pin the browser-local midnight for
    the ``day`` preset (the server falls back to midnight UTC).
    """
    preset = time_range.preset
    if preset == "any":
        return None, None
    current = _utc(now)
    if preset == "hour":
        return current - timedelta(hours=1), current
    if preset == "24h":
        return current - timedelta(days=1), current
    if preset == "day":
        start = (
            _utc(day_start)
            if day_start is not None
            else current.replace(hour=0, minute=0, second=0, microsecond=0)
        )
        return start, start + timedelta(days=1)
    return time_range.start, time_range.end


@dataclass(frozen=True)
class SavedSearchFilters:
    """Canonical filter state of one named saved search.

    ``filter_key`` holds one resolved chip/category token. ``None`` means "the
    default chip" (the viewer stores its ``all`` selection as no token).
    """

    version: int = 1
    filter_key: str | None = None
    query: str = ""
    camera_ids: tuple[str, ...] = ()
    zone_id: str = ""
    entity: str = ""
    min_threat: int | None = None
    time: SavedSearchTimeRange = field(default_factory=SavedSearchTimeRange)

    def __post_init__(self) -> None:
        version = int(self.version or 1)
        if version < 1:
            raise SavedSearchError("A saved search version must be positive")

        threat: int | None = self.min_threat
        if threat is not None:
            try:
                level = ThreatLevel(int(threat))
            except (TypeError, ValueError) as exc:
                raise SavedSearchError(f"Unknown minimum threat level: {threat!r}") from exc
            threat = None if level is ThreatLevel.INFO else int(level)

        token = _normalize_text(self.filter_key, limit=120)
        try:
            spec = resolve_event_filter(token or None, min_threat=threat)
        except ValueError as exc:
            raise SavedSearchError(str(exc)) from exc
        canonical_filter = spec.key if token else None

        raw_cameras = self.camera_ids
        if isinstance(raw_cameras, str):
            raw_cameras = (raw_cameras,)
        cameras: list[str] = []
        seen: set[str] = set()
        for raw_camera in raw_cameras or ():
            camera_id = _normalize_text(raw_camera, limit=CAMERA_ID_MAX_LENGTH)
            if not camera_id or camera_id in seen:
                continue
            seen.add(camera_id)
            cameras.append(camera_id)

        time_range = self.time
        if isinstance(time_range, Mapping):
            time_range = SavedSearchTimeRange.from_dict(time_range)
        if not isinstance(time_range, SavedSearchTimeRange):
            raise SavedSearchError("Saved search time must be a time range")

        object.__setattr__(self, "version", version)
        object.__setattr__(self, "filter_key", canonical_filter)
        object.__setattr__(self, "query", _normalize_text(self.query, limit=QUERY_MAX_LENGTH))
        object.__setattr__(self, "camera_ids", tuple(cameras))
        object.__setattr__(self, "zone_id", _normalize_text(self.zone_id, limit=ZONE_MAX_LENGTH))
        object.__setattr__(self, "entity", _normalize_text(self.entity, limit=ENTITY_MAX_LENGTH))
        object.__setattr__(self, "min_threat", threat)
        object.__setattr__(self, "time", time_range)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, strict: bool = True) -> SavedSearchFilters:
        """Parse a JSON/query mapping.

        Strict mode rejects unknown top-level and nested time keys; tolerant mode
        ignores them so a shared URL with extra parameters still applies. A
        legacy ``category`` key is folded into ``filter`` and supplying both is
        rejected.
        """
        if not isinstance(data, Mapping):
            raise SavedSearchError("Saved search filters must be an object")
        if strict:
            unknown = sorted(str(key) for key in data if key not in _FILTER_FIELDS)
            if unknown:
                raise SavedSearchError(
                    f"Unknown saved search filter field(s): {', '.join(unknown)}"
                )

        filter_value = data.get("filter")
        category_value = data.get("category")
        if filter_value is not None and category_value is not None:
            raise SavedSearchError("Supply either 'filter' or 'category', not both")
        if filter_value is None:
            filter_value = category_value

        raw_cameras = data.get("camera_ids") or []
        if isinstance(raw_cameras, str):
            camera_ids: Sequence[Any] = (raw_cameras,)
        elif isinstance(raw_cameras, Sequence):
            camera_ids = raw_cameras
        else:
            raise SavedSearchError("Saved search camera_ids must be a list")

        raw_time = data.get("time", "any")
        if isinstance(raw_time, Mapping):
            time_range = SavedSearchTimeRange.from_dict(raw_time, strict=strict)
        elif raw_time is None:
            time_range = SavedSearchTimeRange()
        elif isinstance(raw_time, str):
            time_range = SavedSearchTimeRange(preset=raw_time)
        else:
            raise SavedSearchError("Saved search time must be an object or a preset token")

        return cls(
            version=int(data.get("version", 1) or 1),
            filter_key=str(filter_value) if filter_value is not None else None,
            query=str(data.get("query") or ""),
            camera_ids=tuple(str(item) for item in camera_ids),
            zone_id=str(data.get("zone_id") or ""),
            entity=str(data.get("entity") or ""),
            min_threat=data.get("min_threat"),
            time=time_range,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the canonical JSON-safe filter object."""
        return {
            "version": self.version,
            "filter": self.filter_key,
            "query": self.query,
            "camera_ids": list(self.camera_ids),
            "zone_id": self.zone_id,
            "entity": self.entity,
            "min_threat": self.min_threat,
            "time": self.time.to_dict(),
        }

    def to_query_params(self) -> list[tuple[str, str]]:
        """Return the canonical ordered query parameters, including ``saved=1``."""
        params: list[tuple[str, str]] = []
        if self.filter_key:
            params.append(("filter", self.filter_key))
        if self.query:
            params.append(("query", self.query))
        for camera_id in self.camera_ids:
            params.append(("camera_ids", camera_id))
        if self.zone_id:
            params.append(("zone_id", self.zone_id))
        if self.entity:
            params.append(("entity", self.entity))
        if self.min_threat is not None:
            params.append(("min_threat", str(self.min_threat)))
        if self.time.preset != "any":
            params.append(("time", self.time.preset))
        if self.time.preset == "custom":
            if self.time.start is not None:
                params.append(("start_time", self.time.start.isoformat()))
            if self.time.end is not None:
                params.append(("end_time", self.time.end.isoformat()))
        params.append((_QUERY_MARKER, "1"))
        return params

    def to_query_string(self) -> str:
        """Return the canonical share query string."""
        return urlencode(self.to_query_params())


def _first_value(raw: Mapping[str, Sequence[str]], key: str) -> str | None:
    values = raw.get(key)
    if not values:
        return None
    value = values[0]
    return value if value != "" else None


def has_saved_search_params(query: str | Mapping[str, Sequence[str]]) -> bool:
    """Return True when the query carries the ``saved=1`` marker."""
    raw = parse_qs(query, keep_blank_values=True) if isinstance(query, str) else query
    value = _first_value(raw, _QUERY_MARKER)
    return value == "1"


def filters_from_query_params(
    query: str | Mapping[str, Sequence[str]],
) -> SavedSearchFilters:
    """Rebuild canonical filters from a saved-search query string.

    Unknown keys are ignored, a legacy ``category`` parameter is folded into
    ``filter``, and malformed values raise :class:`SavedSearchError`.
    """
    raw = parse_qs(query, keep_blank_values=True) if isinstance(query, str) else query
    filter_value = _first_value(raw, "filter") or _first_value(raw, "category")
    raw_min_threat = _first_value(raw, "min_threat")
    try:
        min_threat = int(raw_min_threat) if raw_min_threat is not None else None
    except ValueError as exc:
        raise SavedSearchError(f"Unknown minimum threat level: {raw_min_threat!r}") from exc

    time_preset = _first_value(raw, "time") or "any"
    return SavedSearchFilters.from_dict(
        {
            "version": int(_first_value(raw, "version") or 1),
            "filter": filter_value,
            "query": _first_value(raw, "query") or "",
            "camera_ids": list(raw.get("camera_ids") or []),
            "zone_id": _first_value(raw, "zone_id") or "",
            "entity": _first_value(raw, "entity") or "",
            "min_threat": min_threat,
            "time": {
                "preset": time_preset,
                "start": _first_value(raw, "start_time"),
                "end": _first_value(raw, "end_time"),
            },
        },
        strict=False,
    )


@dataclass(frozen=True)
class SavedEventSearch:
    """One persisted, installation-scoped named search."""

    id: str
    name: str
    filters: SavedSearchFilters
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", normalize_saved_search_name(self.name))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe record the viewer and API consume."""
        return {
            "id": self.id,
            "name": self.name,
            "filters": self.filters.to_dict(),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


def new_saved_search(
    name: str,
    filters: SavedSearchFilters,
    now: datetime | None = None,
    search_id: str | None = None,
) -> SavedEventSearch:
    """Build a new record with a generated ID and a single UTC instant."""
    moment = _utc(now) if now is not None else datetime.now(UTC)
    return SavedEventSearch(
        id=search_id or uuid4().hex,
        name=normalize_saved_search_name(name),
        filters=filters,
        created_at=moment,
        updated_at=moment,
    )


def renamed_saved_search(
    search: SavedEventSearch,
    name: str,
    now: datetime | None = None,
) -> SavedEventSearch:
    """Return a copy with a new name, preserving ID, filters and creation time."""
    moment = _utc(now) if now is not None else datetime.now(UTC)
    return replace(search, name=normalize_saved_search_name(name), updated_at=moment)


def duplicated_saved_search(
    search: SavedEventSearch,
    name: str,
    now: datetime | None = None,
) -> SavedEventSearch:
    """Return a new record with a deep copy of the filters and a fresh ID."""
    copied_filters = SavedSearchFilters.from_dict(search.filters.to_dict())
    return new_saved_search(name, copied_filters, now=now)


__all__ = [
    "CAMERA_ID_MAX_LENGTH",
    "DuplicateSavedSearchNameError",
    "ENTITY_MAX_LENGTH",
    "NAME_MAX_LENGTH",
    "QUERY_MAX_LENGTH",
    "SavedEventSearch",
    "SavedSearchError",
    "SavedSearchFilters",
    "SavedSearchTimeRange",
    "TIME_PRESETS",
    "ZONE_MAX_LENGTH",
    "duplicated_saved_search",
    "filters_from_query_params",
    "has_saved_search_params",
    "new_saved_search",
    "normalize_saved_search_name",
    "renamed_saved_search",
    "resolve_time_window",
    "saved_search_name_key",
]
