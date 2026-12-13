"""Read-only media inventory, export manifests, and event-reference resolution.

This module lives at the package top level rather than under ``adapters`` so it
adds no tracked sibling-adapter edge. It never returns absolute host paths from
public payloads; paths are internal only.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.recordings_index import collect_segments
from lookout.domain.storage import CameraMediaReference, MediaClassUsage
from lookout.media_paths import is_within_root, resolve_relative_media_path

EXPORT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
EXPORT_MANIFEST_SUFFIX = ".json"


@dataclass(frozen=True)
class ExportRecord:
    """One finished export attributed by its durable sidecar manifest."""

    export_id: str
    camera_id: str
    start: datetime
    end: datetime
    size: int
    created_at: datetime | None
    path: Path

    def as_dict(self) -> dict[str, Any]:
        return {
            "export_id": self.export_id,
            "camera_id": self.camera_id,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "size": self.size,
            "created_at": (self.created_at.isoformat() if self.created_at is not None else None),
        }


def _manifest_path(exports_dir: str | Path, export_id: str) -> Path:
    return Path(exports_dir) / f"{export_id}{EXPORT_MANIFEST_SUFFIX}"


def read_export_manifest(exports_dir: str | Path, export_id: str) -> ExportRecord | None:
    """Read one export manifest, returning ``None`` when it is missing/invalid."""
    if not EXPORT_ID_RE.match(export_id):
        return None
    directory = Path(exports_dir)
    manifest = _manifest_path(directory, export_id)
    media = directory / f"{export_id}.mp4"
    if not manifest.is_file() or not media.is_file():
        return None
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("export_id") not in (None, export_id):
        return None
    camera_id = payload.get("camera_id")
    start_raw = payload.get("start")
    end_raw = payload.get("end")
    if not isinstance(camera_id, str) or not camera_id:
        return None
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return None
    try:
        start = datetime.fromisoformat(start_raw)
        end = datetime.fromisoformat(end_raw)
        size = int(payload.get("size") or media.stat().st_size)
    except (TypeError, ValueError, OSError):
        return None
    if end <= start:
        return None
    created_raw = payload.get("created_at")
    created_at: datetime | None = None
    if isinstance(created_raw, str):
        try:
            created_at = datetime.fromisoformat(created_raw)
        except ValueError:
            created_at = None
    return ExportRecord(
        export_id=export_id,
        camera_id=camera_id,
        start=start,
        end=end,
        size=size,
        created_at=created_at,
        path=media,
    )


def iter_export_records(exports_dir: str | Path) -> list[ExportRecord]:
    """Return every manifest-backed finished export, oldest start first."""
    directory = Path(exports_dir)
    if not directory.is_dir():
        return []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    records: list[ExportRecord] = []
    for entry in entries:
        if not entry.is_file() or entry.suffix != EXPORT_MANIFEST_SUFFIX:
            continue
        export_id = entry.stem
        record = read_export_manifest(directory, export_id)
        if record is not None:
            records.append(record)
    records.sort(key=lambda record: (record.start, record.export_id))
    return records


def write_export_manifest(
    exports_dir: str | Path,
    export_id: str,
    camera_id: str,
    start: datetime,
    end: datetime,
    size: int,
) -> bool:
    """Atomically write ``exports/<id>.json`` after the finished ``.mp4`` exists."""
    if not EXPORT_ID_RE.match(export_id):
        return False
    directory = Path(exports_dir)
    media = directory / f"{export_id}.mp4"
    if not media.is_file():
        return False
    payload = {
        "export_id": export_id,
        "camera_id": camera_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "size": int(size),
        "created_at": datetime.now(UTC).isoformat(),
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        temp = directory / f".{export_id}.{uuid.uuid4().hex}.tmp"
        temp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        with suppress(OSError):
            os.chmod(temp, 0o600)
        os.replace(temp, _manifest_path(directory, export_id))
    except OSError:
        return False
    return True


def scan_continuous(
    base_path: str | Path,
    camera_id: str,
    now: datetime | None = None,
) -> MediaClassUsage:
    """Summarize one camera's continuous segments using the browser index."""
    spans = collect_segments(base_path, camera_id=camera_id, now=now)
    count = 0
    total = 0
    oldest: datetime | None = None
    newest: datetime | None = None
    in_progress = 0
    for span in spans:
        count += 1
        total += span.size
        oldest = span.start if oldest is None else min(oldest, span.start)
        newest = span.end if newest is None else max(newest, span.end)
        if span.in_progress:
            in_progress += 1
    return MediaClassUsage(
        count=count,
        bytes=total,
        oldest_at=oldest,
        newest_at=newest,
        in_progress_count=in_progress,
    )


def scan_exports(
    base_path: str | Path,
    camera_id: str | None = None,
) -> tuple[dict[str, MediaClassUsage], dict[str, int]]:
    """Attribute manifest-backed exports per camera and report legacy files.

    Only ``exports/<32 hex>.mp4`` files with a valid manifest are attributed. A
    legacy ``.mp4`` without a manifest (or with a non-hex name) is counted in the
    returned ``unattributed`` ``{"count", "bytes"}`` map instead of being
    guessed from its filename.
    """
    directory = Path(base_path) / "exports"
    grouped: dict[str, dict[str, Any]] = {}
    unattributed = {"count": 0, "bytes": 0}
    if not directory.is_dir():
        return {}, unattributed
    try:
        entries = [entry for entry in directory.iterdir() if entry.is_file()]
    except OSError:
        return {}, unattributed
    for entry in entries:
        if entry.suffix != ".mp4":
            continue
        export_id = entry.stem
        record = (
            read_export_manifest(directory, export_id) if EXPORT_ID_RE.match(export_id) else None
        )
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        if record is None:
            unattributed["count"] += 1
            unattributed["bytes"] += size
            continue
        if camera_id is not None and record.camera_id != camera_id:
            continue
        bucket = grouped.setdefault(
            record.camera_id,
            {
                "count": 0,
                "bytes": 0,
                "oldest_at": None,
                "newest_at": None,
            },
        )
        bucket["count"] += 1
        bucket["bytes"] += size
        oldest = bucket["oldest_at"]
        newest = bucket["newest_at"]
        bucket["oldest_at"] = record.start if oldest is None else min(oldest, record.start)
        bucket["newest_at"] = record.end if newest is None else max(newest, record.end)
    return (
        {
            key: MediaClassUsage(
                count=value["count"],
                bytes=value["bytes"],
                oldest_at=value["oldest_at"],
                newest_at=value["newest_at"],
            )
            for key, value in grouped.items()
        },
        unattributed,
    )


def _event_path(base: Path, raw: str) -> Path | None:
    text = raw[7:] if raw.startswith("file://") else raw
    text = text.strip()
    if not text:
        return None
    if text.startswith("/media/"):
        return resolve_relative_media_path(base, text)
    direct = Path(text)
    if direct.is_absolute():
        try:
            resolved = direct.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        roots = [base / "events", base / "snapshots"]
        if not any(is_within_root(resolved, root) for root in roots):
            return None
        return resolved
    resolved_path = resolve_relative_media_path(base, text)
    if resolved_path is None:
        return None
    roots = [base / "events", base / "snapshots"]
    if not any(is_within_root(resolved_path, root) for root in roots):
        return None
    return resolved_path


def scan_event_refs(
    base_path: str | Path,
    references: Sequence[CameraMediaReference] | Iterable[CameraMediaReference],
) -> MediaClassUsage:
    """Resolve persisted event media references under ``events``/``snapshots``.

    The same physical file referenced by more than one row is counted once.
    Missing references increment ``missing_count``; symlinks or paths outside
    the two event roots are ignored.
    """
    base = Path(base_path)
    seen: set[Path] = set()
    count = 0
    total = 0
    oldest: datetime | None = None
    newest: datetime | None = None
    missing = 0
    for reference in references:
        for uri in (reference.media_uri, reference.snapshot_uri):
            if not uri:
                continue
            resolved = _event_path(base, uri)
            if resolved is None or not resolved.is_file():
                missing += 1
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                size = resolved.stat().st_size
            except OSError:
                missing += 1
                continue
            count += 1
            total += size
            oldest = reference.at if oldest is None else min(oldest, reference.at)
            newest = reference.at if newest is None else max(newest, reference.at)
    return MediaClassUsage(
        count=count,
        bytes=total,
        oldest_at=oldest,
        newest_at=newest,
        missing_count=missing,
    )
