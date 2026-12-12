"""Read-time projection of a stored story payload onto its actual media bounds.

The ingest-time clamp from #235 only protects stories written after 0.10.2.
Stories persisted before that still carry a 10 s window over a shorter MP4, so
this module re-applies the same invariant when an event is serialized for read.

Invariants
----------
* **Shrink only.** ``window.start`` moves forward to the media start and
  ``window.end`` moves back to the media end. A story that already fits its
  media is returned unchanged, never expanded.
* **No synthesis.** Timeline actions, relationships and tracks are filtered or
  edge-clamped; no action, relationship, track or window is invented.
* **Pure and non-destructive.** The payload is deep-copied before any edit, so
  the stored row (``event.metadata["story"]``) is never rewritten.
* **Evidence-based partial flag.** ``partial``/``partial_reason`` change only
  when the projection actually clamped something, and an existing non-empty
  ``partial_reason`` is preserved because it is more specific.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from lookout.domain.frame_window import MediaBounds

# A timestamp this close to an edge is clamped to the edge, not dropped.
# Matches ``lookout.domain.story._WINDOW_EDGE_TOLERANCE_SECONDS``.
_WINDOW_EDGE_TOLERANCE_SECONDS = 0.001
_DEFAULT_REASON = "clamped_to_media"


def clamp_story_to_media(
    story: Mapping[str, Any],
    bounds: MediaBounds,
    *,
    reason: str = _DEFAULT_REASON,
) -> dict[str, Any]:
    """Return a copy of ``story`` clamped to ``bounds`` without expanding it.

    ``window.start``/``window.end`` are clamped with ``max``/``min`` and the
    duration is recomputed from the clamped edges. Timeline entries outside the
    effective span are dropped and track edges are clamped; a near-edge
    timestamp (1 ms tolerance) is clamped rather than dropped. A missing
    ``window`` is never synthesized: timeline and track timestamps are still
    bounded by the media span but no window object is added. Malformed or
    missing timestamps are left untouched instead of raising.
    """
    projected: dict[str, Any] = copy.deepcopy(dict(story))
    media_start = _as_utc(bounds.start)
    media_end = _as_utc(bounds.end)
    if media_end < media_start:
        return projected

    tolerance = timedelta(seconds=_WINDOW_EDGE_TOLERANCE_SECONDS)
    changed = False

    span_start = media_start
    span_end = media_end

    window = projected.get("window")
    window_start_value = window.get("start") if isinstance(window, dict) else None
    window_end_value = window.get("end") if isinstance(window, dict) else None
    parsed_start = _parse_moment(window_start_value)
    parsed_end = _parse_moment(window_end_value)
    if isinstance(window, dict) and parsed_start is not None and parsed_end is not None:
        clamped_start = max(parsed_start, media_start)
        clamped_end = min(parsed_end, media_end)
        if clamped_end < clamped_start:
            # A stored window disjoint from the media collapses to the nearest
            # media edge; the projection can only shorten.
            clamped_start = clamped_end = media_end if parsed_start >= media_end else media_start
        if clamped_start != parsed_start:
            window["start"] = clamped_start.isoformat()
            changed = True
        if clamped_end != parsed_end:
            window["end"] = clamped_end.isoformat()
            changed = True
        if clamped_start != parsed_start or clamped_end != parsed_end:
            window["duration_seconds"] = round((clamped_end - clamped_start).total_seconds(), 3)
        span_start = clamped_start
        span_end = clamped_end

    timeline = projected.get("timeline")
    if isinstance(timeline, list):
        bounded_actions: list[Any] = []
        for entry in timeline:
            if not isinstance(entry, dict):
                bounded_actions.append(entry)
                continue
            moment = _parse_moment(entry.get("at"))
            if moment is None:
                bounded_actions.append(entry)
                continue
            if moment < span_start - tolerance or moment > span_end + tolerance:
                changed = True
                continue
            clamped = _clamp(moment, span_start, span_end)
            if clamped != moment:
                entry["at"] = clamped.isoformat()
                changed = True
            bounded_actions.append(entry)
        if len(bounded_actions) != len(timeline):
            projected["timeline"] = bounded_actions

    relationships = projected.get("relationships")
    if isinstance(relationships, list):
        bounded_relationships: list[Any] = []
        for entry in relationships:
            if not isinstance(entry, dict):
                bounded_relationships.append(entry)
                continue
            moment = _parse_moment(entry.get("at"))
            if moment is None:
                bounded_relationships.append(entry)
                continue
            if moment < span_start - tolerance or moment > span_end + tolerance:
                changed = True
                continue
            clamped = _clamp(moment, span_start, span_end)
            if clamped != moment:
                entry["at"] = clamped.isoformat()
                changed = True
            bounded_relationships.append(entry)
        if len(bounded_relationships) != len(relationships):
            projected["relationships"] = bounded_relationships

    tracks = projected.get("tracks")
    if isinstance(tracks, list):
        bounded_tracks: list[Any] = []
        for track in tracks:
            if not isinstance(track, dict):
                bounded_tracks.append(track)
                continue
            first_at = _parse_moment(track.get("first_at"))
            last_at = _parse_moment(track.get("last_at"))
            if first_at is None or last_at is None:
                bounded_tracks.append(track)
                continue
            if last_at < span_start - tolerance or first_at > span_end + tolerance:
                changed = True
                continue
            clamped_first = _clamp(first_at, span_start, span_end)
            clamped_last = _clamp(last_at, span_start, span_end)
            if clamped_last < clamped_first:
                changed = True
                continue
            if clamped_first != first_at:
                track["first_at"] = clamped_first.isoformat()
                changed = True
            if clamped_last != last_at:
                track["last_at"] = clamped_last.isoformat()
                changed = True
            bounded_tracks.append(track)
        if len(bounded_tracks) != len(tracks):
            projected["tracks"] = bounded_tracks

    if changed:
        projected["partial"] = True
        if not projected.get("partial_reason"):
            projected["partial_reason"] = reason
    return projected


def _parse_moment(value: Any) -> datetime | None:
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


def _clamp(moment: datetime, start: datetime, end: datetime) -> datetime:
    """Clamp one instant to an inclusive span."""
    return min(max(moment, start), end)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
