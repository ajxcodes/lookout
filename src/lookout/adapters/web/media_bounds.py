"""Resolve the persisted media span of an event clip for write and read paths.

The write path (:func:`resolve_media_bounds`) clamps a freshly recorded clip so
a shortened file is the tail of the stored window. The read path
(:func:`resolve_story_media_bounds`) anchors the probed duration at the stored
story window start, so a pre-0.10.2 story whose window overshoots its media is
projected onto the real clip without ever expanding a shorter story.

Nothing here imports ``app.py``; the module stays a leaf beside the serializer.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lookout.domain.frame_window import MediaBounds, TimeWindow
from lookout.media_paths import media_path_candidates

logger = logging.getLogger(__name__)

DurationProbe = Callable[[Any], Any]

# A probed file this much shorter than the stored extent is a truncated clip.
_PROBE_SHORTFALL_SECONDS = 0.05


@dataclass(frozen=True)
class MediaBoundsResolution:
    """A resolved media span and whether its duration could not be established."""

    bounds: MediaBounds | None
    duration_unavailable: bool = False


def parse_moment(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into an aware UTC instant."""
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return _as_utc(parsed)
    return None


def window_from_payload(payload: Any) -> TimeWindow | None:
    """Read a stored ``window`` payload as a :class:`TimeWindow`, if valid."""
    if not isinstance(payload, dict):
        return None
    start = parse_moment(payload.get("start"))
    end = parse_moment(payload.get("end"))
    if start is None or end is None or end <= start:
        return None
    try:
        extended_before = float(payload.get("extended_before", 0.0) or 0.0)
        extended_after = float(payload.get("extended_after", 0.0) or 0.0)
    except (TypeError, ValueError):
        extended_before = extended_after = 0.0
    return TimeWindow(
        start=start,
        end=end,
        extended_before=extended_before,
        extended_after=extended_after,
    )


def stored_clip_extent(event: Any) -> tuple[datetime, datetime] | None:
    """Return the stored clip span from ``clip_started_at``/``clip_duration_seconds``."""
    metadata = _metadata(event)
    started = parse_moment(
        metadata.get("clip_started_at") or getattr(event, "clip_started_at", None)
    )
    raw_duration = metadata.get("clip_duration_seconds") or getattr(
        event, "clip_duration_seconds", None
    )
    duration = 0.0
    if raw_duration is not None:
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError):
            duration = 0.0
    if started is None or duration <= 0:
        return None
    return started, started + timedelta(seconds=duration)


def media_file_for(event: Any, media_dir: str | Path | None) -> Path | None:
    """Return the stored media file for an event, if one exists."""
    media_uri = getattr(event, "media_uri", None)
    if not media_uri:
        return None
    if media_dir is None:
        raw = media_uri[7:] if str(media_uri).startswith("file://") else str(media_uri)
        path = Path(raw)
        return path if path.is_absolute() and path.is_file() else None
    for candidate in media_path_candidates(str(media_uri), media_dir):
        if candidate.is_file():
            return candidate
    return None


class CachedDurationProbe:
    """Async duration probe cache keyed by resolved path, size and mtime.

    Only positive durations are cached, so a transient probe failure is retried
    on the next read instead of silently pinning a story to a stale bound.
    """

    def __init__(self, probe: DurationProbe) -> None:
        self._probe = probe
        self._cache: dict[tuple[str, int, int], float] = {}

    async def __call__(self, path: Any) -> float | None:
        try:
            stat = Path(path).stat()
            key = (str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = (str(path), -1, -1)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        duration = await _probe_duration(self._probe, path)
        if duration is not None:
            self._cache[key] = duration
        return duration


async def resolve_media_bounds(
    event: Any,
    media_dir: str | Path | None,
    duration_probe: DurationProbe | None = None,
    *,
    stored_window: Any = None,
) -> MediaBoundsResolution:
    """Resolve the persisted media span with the write path's fallback order.

    Fallbacks are, in order: the stored clip extent when the event carries no
    media URI, the stored window when the file exists but cannot be probed, the
    stored extent, then no bounds. A shortened file is the tail of the stored
    window (write-path parity with ``app.py``'s ingest clamp).
    """
    metadata = _metadata(event)
    extent = stored_clip_extent(event)
    window = window_from_payload(
        stored_window if stored_window is not None else metadata.get("window")
    )
    media_uri = getattr(event, "media_uri", None)
    if not media_uri:
        # No saved media file: an explicit clip window is still a known bound.
        if extent is not None:
            return MediaBoundsResolution(MediaBounds(extent[0], extent[1]), False)
        return MediaBoundsResolution(None, False)

    media_file = media_file_for(event, media_dir)
    if media_file is not None:
        duration = await _probe_duration(duration_probe, media_file)
        if duration is not None:
            if extent is not None:
                start = extent[0]
                requested_duration = (extent[1] - extent[0]).total_seconds()
                if duration < requested_duration - _PROBE_SHORTFALL_SECONDS:
                    # A shortened file is the tail of the stored window.
                    start = extent[1] - timedelta(seconds=duration)
            else:
                start = parse_moment(
                    metadata.get("clip_started_at")
                    or getattr(event, "clip_started_at", None)
                    or getattr(event, "timestamp", None)
                ) or datetime.now(UTC)
            return MediaBoundsResolution(
                MediaBounds(start=start, end=start + timedelta(seconds=duration)), False
            )
        # Probe failed: fall back to the stored window payload, then to the
        # metadata extent. The caller marks the story partial.
        if window is not None:
            return MediaBoundsResolution(
                MediaBounds(start=window.start, end=window.end), extent is None
            )
        if extent is not None:
            return MediaBoundsResolution(MediaBounds(extent[0], extent[1]), False)
        return MediaBoundsResolution(None, True)
    if extent is not None:
        return MediaBoundsResolution(MediaBounds(extent[0], extent[1]), False)
    if window is not None:
        return MediaBoundsResolution(MediaBounds(start=window.start, end=window.end), False)
    return MediaBoundsResolution(None, False)


async def resolve_story_media_bounds(
    event: Any,
    media_dir: str | Path | None,
    duration_probe: DurationProbe | None = None,
    *,
    stored_window: Any = None,
) -> MediaBounds | None:
    """Resolve the bounds a stored story may be projected onto at read time.

    The probed duration is anchored at the stored story window start (a
    shortened pre-0.10.2 file is the head of its stored window), so a shorter
    file clamps the tail and a longer file never expands the window. A deleted
    or unprobeable file falls back to the stored clip extent, then to the stored
    story window, then to no bounds.
    """
    metadata = _metadata(event)
    window = window_from_payload(
        stored_window if stored_window is not None else metadata.get("window")
    )
    media_uri = getattr(event, "media_uri", None)
    if media_uri:
        media_file = media_file_for(event, media_dir)
        if media_file is not None:
            duration = await _probe_duration(duration_probe, media_file)
            if duration is not None:
                start = _read_start(event, window)
                return MediaBounds(start=start, end=start + timedelta(seconds=duration))
    extent = stored_clip_extent(event)
    if extent is not None:
        return MediaBounds(start=extent[0], end=extent[1])
    if window is not None:
        return MediaBounds(start=window.start, end=window.end)
    return None


async def _probe_duration(probe: Any, path: Any) -> float | None:
    """Run a sync or async duration probe, normalizing failures to ``None``."""
    if probe is None:
        return None
    try:
        async_call = type(probe).__call__
    except AttributeError:
        async_call = None
    is_async = inspect.iscoroutinefunction(probe) or inspect.iscoroutinefunction(async_call)
    try:
        result = probe(path) if is_async else await asyncio.to_thread(probe, path)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # noqa: BLE001 - probing is best effort
        logger.debug("Media duration probe failed for %s: %s", path, exc)
        return None
    if result is None:
        return None
    try:
        duration = float(result)
    except (TypeError, ValueError):
        return None
    return duration if duration > 0 else None


def _read_start(event: Any, window: TimeWindow | None) -> datetime:
    """Pick the anchor for a read-time probed duration."""
    if window is not None:
        return window.start
    extent = stored_clip_extent(event)
    if extent is not None:
        return extent[0]
    metadata = _metadata(event)
    return parse_moment(
        metadata.get("clip_started_at")
        or getattr(event, "clip_started_at", None)
        or getattr(event, "timestamp", None)
    ) or datetime.now(UTC)


def _metadata(event: Any) -> dict[str, Any]:
    metadata = getattr(event, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
