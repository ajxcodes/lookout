"""Filesystem index for continuous-recording segments.

Paths are always serialised relative to the storage root; the adapter never
returns an absolute host path.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from lookout.domain.recordings import (
    SAFE_CAMERA_ID_RE,
    SEGMENT_DATE_RE,
    SegmentSpan,
    parse_segment_start,
)


class InvalidRecordingQuery(ValueError):
    """Raised when a camera id or date cannot be used to scan the index."""


def _safe_relative(seg: Path, base: Path) -> Path | None:
    try:
        resolved = seg.resolve()
        base_resolved = base.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved != base_resolved and base_resolved not in resolved.parents:
        return None
    try:
        return resolved.relative_to(base_resolved)
    except ValueError:
        return None


def _matches_day(relative: str, parsed: datetime | None, day: str | None) -> bool:
    if day is None:
        return True
    if parsed is not None and parsed.date().isoformat() == day:
        return True
    if day in relative:
        return True
    return day.replace("-", "/") in relative


def collect_segments(
    base: str | Path,
    *,
    camera_id: str | None = None,
    day: str | None = None,
    segment_seconds: int = 60,
    now: datetime | None = None,
) -> list[SegmentSpan]:
    """Scan ``<base>/continuous`` and return sorted spans for a camera/day."""
    if camera_id is not None and not SAFE_CAMERA_ID_RE.match(camera_id):
        raise InvalidRecordingQuery("camera_id contains an unsafe path segment")
    if day is not None and not SEGMENT_DATE_RE.match(day):
        raise InvalidRecordingQuery("date must be YYYY-MM-DD")

    base_path = Path(base)
    continuous = base_path / "continuous"
    if not continuous.is_dir():
        return []

    current = now or datetime.now().astimezone()
    roots = (
        [continuous / camera_id]
        if camera_id
        else sorted(entry for entry in continuous.iterdir() if entry.is_dir())
    )

    candidates: list[tuple[SegmentSpan, bool]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for seg in root.rglob("*.mp4"):
            if not seg.is_file():
                continue
            relative = _safe_relative(seg, base_path)
            if relative is None:
                continue
            rel_posix = relative.as_posix()
            parts = rel_posix.split("/")
            if len(parts) < 3 or parts[0] != "continuous":
                continue
            span_camera = parts[1]
            try:
                stat = seg.stat()
            except OSError:
                continue
            parsed = parse_segment_start(seg.name)
            if not _matches_day(rel_posix, parsed, day):
                continue
            start = parsed or datetime.fromtimestamp(stat.st_mtime).astimezone()
            temporary = SegmentSpan(
                camera_id=span_camera,
                path=rel_posix,
                media_uri=f"/media/{rel_posix}",
                start=start,
                end=start,
                duration=0.0,
                size=stat.st_size,
                mtime=stat.st_mtime,
                in_progress=False,
            )
            candidates.append((temporary, parsed is not None))

    by_camera: dict[str, list[SegmentSpan]] = {}
    for span, _parsed in candidates:
        by_camera.setdefault(span.camera_id, []).append(span)

    spans: list[SegmentSpan] = []
    for camera_spans in by_camera.values():
        camera_spans.sort(key=lambda item: (item.start, item.path))
        newest_index = len(camera_spans) - 1
        for index, span in enumerate(camera_spans):
            cap = span.start + timedelta(seconds=max(1, segment_seconds))
            if index + 1 < len(camera_spans):
                next_start = camera_spans[index + 1].start
                end = min(next_start, cap) if next_start > span.start else cap
            else:
                written = datetime.fromtimestamp(span.mtime).astimezone()
                end = min(written, cap) if written > span.start else span.start
            if end < span.start:
                end = span.start
            age = current.timestamp() - span.mtime
            in_progress = (
                index == newest_index and max(5.0, float(max(1, segment_seconds)) / 4.0) > age >= 0
            )
            spans.append(
                replace(
                    span,
                    end=end,
                    duration=(end - span.start).total_seconds(),
                    in_progress=in_progress,
                )
            )

    spans.sort(key=lambda item: (item.start, item.path))
    return spans
