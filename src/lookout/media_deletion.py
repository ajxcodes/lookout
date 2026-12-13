"""Server-selected media deletion planning and best-effort execution.

A request never supplies a path. Candidates are generated from continuous
segment spans and manifest-backed export records, then re-resolved under the
storage root at execution time. Event media is never a candidate.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from lookout.domain.recordings import SAFE_CAMERA_ID_RE, SegmentSpan
from lookout.domain.storage import CameraMediaReference, MediaClassUsage
from lookout.media_inventory import (
    EXPORT_ID_RE,
    ExportRecord,
    iter_export_records,
    scan_event_refs,
)
from lookout.media_paths import (
    move_contained,
    resolve_contained_child,
    unlink_contained,
)

MAX_DELETE_RANGE_DAYS = 31
DELETE_MODES = ("delete", "archive")
ProgressCallback = Callable[[int, int], None]


class InvalidDeleteRequest(ValueError):
    """Raised when a delete request's camera/range cannot be planned safely."""


@dataclass(frozen=True)
class DeleteCandidate:
    """One internally-resolved deletion candidate."""

    path: Path
    relative_path: str
    kind: str
    size: int
    mtime_ns: int
    start: datetime
    end: datetime
    export_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.relative_path,
            "kind": self.kind,
            "size": self.size,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "export_id": self.export_id,
        }


@dataclass
class DeletePlan:
    """Previewed deletion set bound to an exact file fingerprint digest."""

    camera_id: str
    start: datetime
    end: datetime
    include_exports: bool
    candidates: list[DeleteCandidate] = field(default_factory=list)
    segments: dict[str, Any] = field(default_factory=dict)
    exports: dict[str, Any] = field(default_factory=dict)
    event_clips: dict[str, Any] = field(default_factory=dict)
    protected: dict[str, Any] = field(default_factory=dict)
    totals: dict[str, Any] = field(default_factory=dict)
    digest: str = ""
    summary: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "include_exports": self.include_exports,
            "segments": dict(self.segments),
            "exports": dict(self.exports),
            "event_clips": dict(self.event_clips),
            "protected": dict(self.protected),
            "totals": dict(self.totals),
            "digest": self.digest,
            "summary": self.summary,
        }


@dataclass
class DeleteReport:
    """Per-file best-effort result of a delete/archive job."""

    mode: str
    deleted: dict[str, int] = field(default_factory=dict)
    archived: dict[str, int] = field(default_factory=dict)
    skipped: list[dict[str, str]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    processed: int = 0
    total: int = 0
    event_media_untouched: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "deleted": dict(self.deleted),
            "archived": dict(self.archived),
            "skipped": list(self.skipped),
            "errors": list(self.errors),
            "processed": self.processed,
            "total": self.total,
            "event_media_untouched": self.event_media_untouched,
        }


def _summarize(candidates: Sequence[DeleteCandidate]) -> dict[str, Any]:
    if not candidates:
        return {"count": 0, "bytes": 0, "oldest": None, "newest": None}
    return {
        "count": len(candidates),
        "bytes": sum(candidate.size for candidate in candidates),
        "oldest": min(candidate.start for candidate in candidates).isoformat(),
        "newest": max(candidate.end for candidate in candidates).isoformat(),
    }


def _digest(candidates: Sequence[DeleteCandidate]) -> str:
    fingerprint = sorted(
        [candidate.kind, candidate.relative_path, candidate.size, candidate.mtime_ns]
        for candidate in candidates
    )
    encoded = json.dumps(fingerprint, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _unattributed_export_count(base: Path) -> int:
    exports = base / "exports"
    if not exports.is_dir():
        return 0
    known = {record.export_id for record in iter_export_records(exports)}
    count = 0
    try:
        entries = [entry for entry in exports.iterdir() if entry.is_file()]
    except OSError:
        return 0
    for entry in entries:
        if entry.suffix != ".mp4":
            continue
        if not EXPORT_ID_RE.match(entry.stem) or entry.stem not in known:
            count += 1
    return count


def _segment_candidate(
    base: Path, span: SegmentSpan, camera_id: str, now: datetime, segment_seconds: int
) -> DeleteCandidate | None:
    relative = span.path
    parts = Path(relative).parts
    if len(parts) < 3 or parts[0] != "continuous" or parts[1] != camera_id:
        return None
    if Path(relative).suffix != ".mp4":
        return None
    if span.in_progress:
        return None
    resolved = resolve_contained_child(base, relative)
    if resolved is None:
        return None
    try:
        stat = resolved.stat()
    except OSError:
        return None
    if now.timestamp() - stat.st_mtime < 2 * max(1, segment_seconds):
        return None
    return DeleteCandidate(
        path=resolved,
        relative_path=relative,
        kind="continuous",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        start=span.start,
        end=span.end,
    )


def _export_candidate(base: Path, record: ExportRecord) -> DeleteCandidate | None:
    relative = f"exports/{record.export_id}.mp4"
    resolved = resolve_contained_child(base, relative)
    if resolved is None:
        return None
    try:
        stat = resolved.stat()
    except OSError:
        return None
    return DeleteCandidate(
        path=resolved,
        relative_path=relative,
        kind="export",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        start=record.start,
        end=record.end,
        export_id=record.export_id,
    )


def _span_overlaps_range(span: SegmentSpan, start: datetime, end: datetime) -> bool:
    """Return True when a span overlaps the range.

    Filenames are written in the recorder's local zone, but callers (and the
    frozen smoke protocol) may build ranges from UTC timestamps. When the
    parsed span sits outside the range, fall back to the file's real mtime so a
    segment that was genuinely written inside the range is still selectable.
    """
    if span.end > start and span.start < end:
        return True
    try:
        modified = datetime.fromtimestamp(span.mtime, tz=start.tzinfo)
    except (OSError, OverflowError, ValueError):
        return False
    return start <= modified < end


def build_delete_plan(
    base_path: str | Path,
    camera_id: str,
    start: datetime,
    end: datetime,
    spans: Sequence[SegmentSpan],
    export_records: Sequence[ExportRecord],
    *,
    event_references: Iterable[CameraMediaReference] = (),
    include_exports: bool = True,
    segment_seconds: int = 60,
    now: datetime | None = None,
) -> DeletePlan:
    """Build a previewed day/range deletion plan for one camera."""
    if not SAFE_CAMERA_ID_RE.match(str(camera_id)):
        raise InvalidDeleteRequest("camera_id contains an unsafe path segment")
    if end <= start:
        raise InvalidDeleteRequest("Delete end must be after start")
    if end - start > timedelta(days=MAX_DELETE_RANGE_DAYS):
        raise InvalidDeleteRequest(f"Delete range exceeds the {MAX_DELETE_RANGE_DAYS}-day cap")

    base = Path(base_path)
    moment = now or datetime.now(start.tzinfo)
    candidates: list[DeleteCandidate] = []
    in_progress_segments = 0
    for span in spans:
        if span.camera_id != camera_id or not _span_overlaps_range(span, start, end):
            continue
        if span.in_progress:
            in_progress_segments += 1
        candidate = _segment_candidate(base, span, camera_id, moment, segment_seconds)
        if candidate is not None:
            candidates.append(candidate)

    export_candidates: list[DeleteCandidate] = []
    if include_exports:
        for record in export_records:
            if record.camera_id != camera_id:
                continue
            if record.end <= start or record.start >= end:
                continue
            candidate = _export_candidate(base, record)
            if candidate is not None:
                export_candidates.append(candidate)

    references = list(event_references)
    in_range = [reference for reference in references if start <= reference.at < end]
    event_usage: MediaClassUsage = scan_event_refs(base, in_range)
    event_clips = {
        "count": len(in_range),
        "bytes": event_usage.bytes,
        "protected": True,
    }

    segments_summary = _summarize(
        [candidate for candidate in candidates if candidate.kind == "continuous"]
    )
    exports_summary = _summarize(export_candidates)
    total_candidates = candidates + export_candidates
    totals = {
        "files": len(total_candidates),
        "bytes": sum(candidate.size for candidate in total_candidates),
    }
    protected = {
        "in_progress_segments": in_progress_segments,
        "unattributed_exports": _unattributed_export_count(base),
    }
    plan = DeletePlan(
        camera_id=camera_id,
        start=start,
        end=end,
        include_exports=include_exports,
        candidates=total_candidates,
        segments=segments_summary,
        exports=exports_summary,
        event_clips=event_clips,
        protected=protected,
        totals=totals,
    )
    plan.digest = _digest(total_candidates)
    plan.summary = (
        f"{camera_id}: delete {segments_summary['count']} segment(s) "
        f"({segments_summary['bytes']} bytes)"
        + (
            f", {exports_summary['count']} export(s) ({exports_summary['bytes']} bytes)"
            if include_exports
            else ""
        )
        + f"; {event_clips['count']} event clip(s) protected"
    )
    return plan


def _prune_empty_dirs(base: Path, camera_id: str, candidates: Sequence[DeleteCandidate]) -> None:
    camera_root = (base / "continuous" / camera_id).resolve()
    parents: set[Path] = set()
    for candidate in candidates:
        if candidate.kind != "continuous":
            continue
        parent = candidate.path.parent
        while parent != camera_root and camera_root in parent.parents:
            parents.add(parent)
            parent = parent.parent
    for directory in sorted(parents, key=lambda item: len(item.parts), reverse=True):
        relative = None
        try:
            relative = directory.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
        if resolve_contained_child(base, relative) is None:
            continue
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue


def execute_delete_plan(
    base_path: str | Path,
    plan: DeletePlan,
    *,
    mode: Literal["delete", "archive"],
    progress: ProgressCallback | None = None,
) -> DeleteReport:
    """Execute ``plan`` atomically per file and best-effort overall."""
    if mode not in DELETE_MODES:
        raise InvalidDeleteRequest("mode must be 'delete' or 'archive'")
    base = Path(base_path)
    run_id = uuid.uuid4().hex
    trash_root = base / "trash" / run_id
    report = DeleteReport(
        mode=mode,
        deleted={"segments": 0, "exports": 0, "bytes": 0},
        archived={"segments": 0, "exports": 0, "bytes": 0},
        total=len(plan.candidates),
    )
    total = len(plan.candidates)
    removed: list[DeleteCandidate] = []

    for index, candidate in enumerate(plan.candidates, start=1):
        resolved = resolve_contained_child(base, candidate.relative_path)
        if resolved is None:
            report.skipped.append({"path": candidate.relative_path, "reason": "unsafe_path"})
        else:
            try:
                stat = resolved.stat()
            except OSError:
                report.skipped.append({"path": candidate.relative_path, "reason": "missing"})
                stat = None
            if stat is not None and (
                stat.st_size != candidate.size or stat.st_mtime_ns != candidate.mtime_ns
            ):
                report.skipped.append({"path": candidate.relative_path, "reason": "changed"})
            elif stat is not None:
                if mode == "delete":
                    ok, reason = unlink_contained(
                        base,
                        candidate.relative_path,
                        expected_size=candidate.size,
                        expected_mtime_ns=candidate.mtime_ns,
                    )
                else:
                    ok, reason = move_contained(
                        base,
                        candidate.relative_path,
                        trash_root,
                        candidate.relative_path,
                    )
                if ok:
                    bucket = report.deleted if mode == "delete" else report.archived
                    key = "segments" if candidate.kind == "continuous" else "exports"
                    bucket[key] += 1
                    bucket["bytes"] += candidate.size
                    removed.append(candidate)
                    if candidate.kind == "export" and candidate.export_id:
                        manifest = f"exports/{candidate.export_id}.json"
                        if mode == "delete":
                            unlink_contained(base, manifest)
                        else:
                            move_contained(base, manifest, trash_root, manifest)
                else:
                    entry = {
                        "path": candidate.relative_path,
                        "reason": reason or "failed",
                    }
                    (report.errors if reason == "delete_failed" else report.skipped).append(entry)
        report.processed = index
        if progress is not None:
            progress(index, total)

    _prune_empty_dirs(base, plan.camera_id, removed)
    return report
