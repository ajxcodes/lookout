"""Pure value objects and interval math for continuous recordings.

The module is deliberately stdlib-only: adapters compose it, and the web layer
serialises the resulting value objects without ever exposing host paths.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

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


def coverage_window(spans: Iterable[object]) -> tuple[datetime, datetime] | None:
    """Return the first start and last end for one camera, or ``None``.

    A camera with no usable spans has no coverage window at all, which is what
    lets the synchronized review tell "no media" apart from "a gap".
    """
    pairs = _pairs(spans)
    if not pairs:
        return None
    return (pairs[0][0], max(end for _start, end in pairs))


def union_window(
    windows: Iterable[tuple[datetime, datetime] | None],
) -> tuple[datetime, datetime] | None:
    """Return the earliest start and latest end across camera windows."""
    valid = [window for window in windows if window is not None]
    if not valid:
        return None
    return (min(window[0] for window in valid), max(window[1] for window in valid))


def intersect_windows(
    windows: Iterable[tuple[datetime, datetime] | None],
) -> tuple[datetime, datetime] | None:
    """Return the latest start and earliest end, or ``None`` when they do not overlap."""
    valid = [window for window in windows if window is not None]
    if not valid:
        return None
    start = max(window[0] for window in valid)
    end = min(window[1] for window in valid)
    if end <= start:
        return None
    return (start, end)


def clock_skew_seconds(
    spans: Iterable[SegmentSpan],
    *,
    noise_seconds: float = 1.0,
    max_abs_seconds: float = 300.0,
) -> float | None:
    """Measure how far the recorder clock runs from the storage host clock.

    Each closed span contributes ``end - mtime``: the filename-derived end
    compared with the host time at which the file was last written. The newest
    span is excluded because the index derives its ``end`` from that same
    ``mtime`` and therefore carries no independent comparison. Positive values
    mean the recorder clock leads the storage clock. ``None`` means nothing was
    measurable; values inside the noise floor report ``0.0``.
    """
    ordered = sorted(spans, key=lambda span: (span.start, span.path))
    if len(ordered) < 2:
        return None
    samples: list[float] = []
    for span in ordered[:-1]:
        if span.in_progress:
            continue
        if span.end.tzinfo is None:
            continue
        try:
            closed = span.end.timestamp()
            written = float(span.mtime)
        except (TypeError, ValueError):
            continue
        sample = closed - written
        if abs(sample) > max_abs_seconds:
            continue
        samples.append(sample)
    if not samples:
        return None
    value = median(samples)
    if abs(value) < noise_seconds:
        return 0.0
    return round(value, 3)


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
