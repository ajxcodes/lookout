"""Pure value objects and interval math for continuous recordings.

The module is deliberately stdlib-only: adapters compose it, and the web layer
serialises the resulting value objects without ever exposing host paths.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

SEGMENT_NAME_FORMAT = "%Y-%m-%d_%H-%M-%S"
SEGMENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SAFE_CAMERA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class SegmentSpan:
    """One continuous-recording segment expressed with relative paths only."""

    camera_id: str
    path: str
    media_uri: str
    start: datetime
    end: datetime
    duration: float
    size: int
    mtime: float
    in_progress: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "camera_id": self.camera_id,
            "path": self.path,
            "media_uri": self.media_uri,
            "size": self.size,
            "mtime": self.mtime,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "duration": self.duration,
            "in_progress": self.in_progress,
        }


def parse_segment_start(name: str) -> datetime | None:
    """Parse ``%Y-%m-%d_%H-%M-%S`` from a file name or path.

    A naive timestamp is interpreted in the process-local zone (the way FFmpeg
    ``-strftime 1`` writes it) and returned timezone-aware. Legacy nested names
    such as ``12-00-00.mp4`` do not parse and return ``None``.
    """
    stem = name.rsplit("/", 1)[-1]
    if stem.lower().endswith(".mp4"):
        stem = stem[:-4]
    try:
        parsed = datetime.strptime(stem, SEGMENT_NAME_FORMAT)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone()


def _start_of(item: object) -> datetime | None:
    value = getattr(item, "start", None)
    if value is None and isinstance(item, dict):
        value = item.get("start")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) else None


def _end_of(item: object) -> datetime | None:
    value = getattr(item, "end", None)
    if value is None and isinstance(item, dict):
        value = item.get("end")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) else None


def _pairs(items: Iterable[object]) -> list[tuple[datetime, datetime]]:
    pairs: list[tuple[datetime, datetime]] = []
    for item in items or []:
        start = _start_of(item)
        end = _end_of(item)
        if start is None or end is None or end <= start:
            continue
        pairs.append((start, end))
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def merge_intervals(spans: Iterable[object]) -> list[dict[str, str]]:
    """Merge recorded spans into sorted, non-overlapping ``{start, end}`` rows."""
    merged: list[list[datetime]] = []
    for start, end in _pairs(spans):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [{"start": start.isoformat(), "end": end.isoformat()} for start, end in merged]


def gaps_between(spans: Iterable[object]) -> list[dict[str, str]]:
    """Return the uncovered holes *between* the first and last recorded span."""
    merged = merge_intervals(spans)
    gaps: list[dict[str, str]] = []
    for previous, current in zip(merged, merged[1:], strict=False):
        previous_end = datetime.fromisoformat(previous["end"])
        current_start = datetime.fromisoformat(current["start"])
        if current_start > previous_end:
            gaps.append(
                {
                    "start": previous_end.isoformat(),
                    "end": current_start.isoformat(),
                }
            )
    return gaps


def span_at(spans: Sequence[SegmentSpan], instant: datetime) -> SegmentSpan | None:
    """Return the span containing ``instant`` (start inclusive, end exclusive)."""
    for span in spans:
        if span.start <= instant < span.end:
            return span
    return None


def select_covering_spans(
    spans: Sequence[SegmentSpan], start: datetime, end: datetime
) -> list[SegmentSpan]:
    """Return spans overlapping ``[start, end)`` in chronological order."""
    if end <= start:
        return []
    return [span for span in spans if span.end > start and span.start < end]


def uncovered_ranges(
    spans_with_actual_end: Iterable[object],
    start: datetime,
    end: datetime,
    tolerance: float = 0.5,
) -> list[dict[str, str]]:
    """Return holes in ``[start, end)`` given spans with probed actual ends."""
    if end <= start:
        return []
    cursor = start
    holes: list[dict[str, str]] = []
    tolerance_delta = timedelta(seconds=max(0.0, tolerance))
    for span_start, span_end in _pairs(spans_with_actual_end):
        if span_end <= cursor:
            continue
        if span_start >= end:
            break
        if span_start > cursor + tolerance_delta:
            holes.append({"start": cursor.isoformat(), "end": span_start.isoformat()})
        if span_end > cursor:
            cursor = span_end
        if cursor >= end - tolerance_delta:
            break
    if cursor < end - tolerance_delta:
        holes.append({"start": cursor.isoformat(), "end": end.isoformat()})
    return holes
