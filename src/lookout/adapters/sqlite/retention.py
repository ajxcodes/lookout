"""Media retention worker enforcing tiered retention policies and file pruning."""

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.domain.models import ThreatLevel
from lookout.media_paths import is_within_root, media_file_size, media_path_candidates

logger = logging.getLogger(__name__)


@dataclass
class RetentionResult:
    """Outcome of a media retention purge run."""

    events_purged: int = 0
    files_deleted: int = 0
    bytes_freed: int = 0


class MediaRetentionWorker:
    """Automated retention worker enforcing tiered retention and media cleanup."""

    def __init__(
        self,
        repository: SqliteEventRepository,
        routine_retention_days: int = 7,
        critical_retention_days: int = 30,
        audit_logger: AuditLogger | None = None,
        check_interval_seconds: float = 3600.0,
        *,
        base_path: str | Path | None = None,
    ) -> None:
        self.repository = repository
        self.routine_retention_days = routine_retention_days
        self.critical_retention_days = critical_retention_days
        self.audit_logger = audit_logger or AuditLogger(connection_manager=repository.manager)
        self.check_interval_seconds = check_interval_seconds
        self.base_path = base_path
        self._task: asyncio.Task[None] | None = None
        self._running = False

    @property
    def running(self) -> bool:
        """Whether the background retention loop is currently running."""
        return self._running

    def _base_path(self) -> str | Path | None:
        if self.base_path is not None:
            return self.base_path
        return getattr(self.repository, "media_base_path", None)

    async def purge_expired(
        self, now: datetime | None = None, *, batch_size: int = 200
    ) -> RetentionResult:
        """Purge expired non-bookmarked events and their media in bounded batches."""
        ref_time = now or datetime.now(UTC)
        routine_cutoff = ref_time - timedelta(days=self.routine_retention_days)
        critical_cutoff = ref_time - timedelta(days=self.critical_retention_days)
        batch_size = max(1, int(batch_size))

        manager = self.repository.manager
        base_path = self._base_path()

        with contextlib.suppress(Exception):
            await self.backfill_media_assets(batch_size=batch_size)
        with contextlib.suppress(Exception):
            await self.sweep_orphan_gifs(now=ref_time, batch_size=batch_size)

        events_purged = 0
        files_deleted = 0
        bytes_freed = 0
        seen_paths: set[Path] = set()
        roots = (
            [Path(base_path) / "events", Path(base_path) / "snapshots"]
            if base_path is not None
            else []
        )

        while True:

            def _find_batch(conn: sqlite3.Connection) -> list[dict[str, Any]]:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT id, media_uri, snapshot_uri, metadata_json FROM camera_events
                    WHERE (bookmarked = 0 OR bookmarked IS NULL)
                      AND (
                        NOT json_valid(metadata_json)
                        OR json_extract(metadata_json, '$.bookmarked') IS NULL
                        OR json_extract(metadata_json, '$.bookmarked') = 0
                        OR json_extract(metadata_json, '$.bookmarked') = false
                      )
                      AND (
                        (threat_level < ? AND timestamp < ?)
                        OR (threat_level >= ? AND timestamp < ?)
                      )
                    ORDER BY timestamp ASC, id ASC
                    LIMIT ?;
                    """,
                    (
                        int(ThreatLevel.HIGH),
                        routine_cutoff.isoformat(),
                        int(ThreatLevel.HIGH),
                        critical_cutoff.isoformat(),
                        batch_size,
                    ),
                )
                return [dict(row) for row in cursor.fetchall()]

            batch = await manager.execute_read(_find_batch)
            if not batch:
                break
            ids = [str(row["id"]) for row in batch]

            file_candidates: set[str] = set()
            for row in batch:
                if row.get("media_uri"):
                    file_candidates.add(str(row["media_uri"]))
                if row.get("snapshot_uri"):
                    file_candidates.add(str(row["snapshot_uri"]))
                raw_meta = row.get("metadata_json")
                if raw_meta:
                    try:
                        meta = json.loads(raw_meta)
                    except (TypeError, ValueError):
                        meta = {}
                    if isinstance(meta, dict):
                        gif_uri = meta.get("gif_uri")
                        if isinstance(gif_uri, str) and gif_uri:
                            file_candidates.add(gif_uri)

            def _asset_paths(conn: sqlite3.Connection, ids: list[str] = ids) -> list[str]:
                placeholders = ",".join("?" for _ in ids)
                cursor = conn.cursor()
                cursor.execute(
                    f"SELECT file_path FROM media_assets WHERE event_id IN ({placeholders});",
                    ids,
                )
                return [str(row["file_path"]) for row in cursor.fetchall() if row["file_path"]]

            for path_str in await manager.execute_read(_asset_paths):
                file_candidates.add(path_str)

            for file_path_str in file_candidates:
                if base_path is not None:
                    candidates = media_path_candidates(file_path_str, base_path)
                else:
                    # Preserve the historical absolute-only behaviour when no
                    # storage root is wired: skip HTTP-style /media/... URIs.
                    raw_path = (
                        file_path_str[7:] if file_path_str.startswith("file://") else file_path_str
                    )
                    if raw_path.startswith("/media/"):
                        continue
                    candidates = [Path(raw_path)]

                for candidate in candidates:
                    if candidate in seen_paths:
                        continue
                    seen_paths.add(candidate)
                    if base_path is not None:
                        if not any(is_within_root(candidate, root) for root in roots):
                            continue
                        if candidate.is_symlink():
                            continue
                    try:
                        if candidate.is_file():
                            size = candidate.stat().st_size
                            candidate.unlink(missing_ok=True)
                            files_deleted += 1
                            bytes_freed += size
                    except OSError:
                        pass

            def _delete_batch(conn: sqlite3.Connection, ids: list[str] = ids) -> int:
                cursor = conn.cursor()
                placeholders = ",".join("?" for _ in ids)
                cursor.execute(
                    f"DELETE FROM media_assets WHERE event_id IN ({placeholders});",
                    ids,
                )
                cursor.execute(
                    f"DELETE FROM camera_events WHERE id IN ({placeholders});",
                    ids,
                )
                return cursor.rowcount

            purged = await manager.execute_write(_delete_batch)
            events_purged += purged
            if purged <= 0 or len(batch) < batch_size:
                break

        result = RetentionResult(
            events_purged=events_purged,
            files_deleted=files_deleted,
            bytes_freed=bytes_freed,
        )

        # Record audit log entry
        await self.audit_logger.log(
            action="retention_purge",
            entity_type="system",
            details={
                "events_purged": result.events_purged,
                "files_deleted": result.files_deleted,
                "bytes_freed": result.bytes_freed,
                "routine_cutoff": routine_cutoff.isoformat(),
                "critical_cutoff": critical_cutoff.isoformat(),
            },
        )

        return result

    async def backfill_media_asset_sizes(self, *, batch_size: int = 200) -> int:
        """Fill zero/missing ``file_size_bytes`` from disk in bounded pages."""
        manager = self.repository.manager
        batch_size = max(1, int(batch_size))
        base_path = self._base_path()
        updated = 0
        cursor_id = ""

        while True:

            def _read(conn: sqlite3.Connection, cursor_id: str = cursor_id) -> list[dict[str, Any]]:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, file_path FROM media_assets "
                    "WHERE (file_size_bytes IS NULL OR file_size_bytes = 0) "
                    "AND id > ? ORDER BY id LIMIT ?;",
                    (cursor_id, batch_size),
                )
                return [dict(row) for row in cursor.fetchall()]

            rows = await manager.execute_read(_read)
            if not rows:
                break

            updates: list[tuple[int, str]] = []
            for row in rows:
                size = media_file_size(row.get("file_path"), base_path)
                if size > 0:
                    updates.append((size, str(row["id"])))

            if updates:

                def _write(
                    conn: sqlite3.Connection, updates: list[tuple[int, str]] = updates
                ) -> None:
                    conn.executemany(
                        "UPDATE media_assets SET file_size_bytes = ? WHERE id = ?;",
                        updates,
                    )

                await manager.execute_write(_write)
                updated += len(updates)

            cursor_id = str(rows[-1]["id"])
            if len(rows) < batch_size:
                break

        return updated

    async def register_missing_gif_assets(self, *, batch_size: int = 200) -> int:
        """Insert missing ``gif`` asset rows for events carrying a ``gif_uri``."""
        manager = self.repository.manager
        batch_size = max(1, int(batch_size))
        base_path = self._base_path()
        registered = 0
        cursor_id = ""

        while True:

            def _read(conn: sqlite3.Connection, cursor_id: str = cursor_id) -> list[dict[str, Any]]:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT c.id, c.threat_level, c.timestamp, c.metadata_json
                    FROM camera_events c
                    WHERE c.id > ?
                      AND json_valid(c.metadata_json)
                      AND json_extract(c.metadata_json, '$.gif_uri') IS NOT NULL
                      AND json_extract(c.metadata_json, '$.gif_uri') != ''
                      AND NOT EXISTS (
                          SELECT 1 FROM media_assets a WHERE a.id = c.id || '-gif'
                      )
                    ORDER BY c.id
                    LIMIT ?;
                    """,
                    (cursor_id, batch_size),
                )
                return [dict(row) for row in cursor.fetchall()]

            rows = await manager.execute_read(_read)
            if not rows:
                break

            inserts: list[tuple[Any, ...]] = []
            for row in rows:
                try:
                    meta = json.loads(row.get("metadata_json") or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if not isinstance(meta, dict):
                    continue
                gif_uri = meta.get("gif_uri")
                if not isinstance(gif_uri, str) or not gif_uri:
                    continue
                try:
                    ts = datetime.fromisoformat(str(row["timestamp"]))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                except (TypeError, ValueError):
                    ts = None
                retention_days = 30 if int(row["threat_level"]) >= int(ThreatLevel.HIGH) else 7
                expires_at = (
                    (ts + timedelta(days=retention_days)).isoformat() if ts is not None else None
                )
                inserts.append(
                    (
                        f"{row['id']}-gif",
                        str(row["id"]),
                        "gif",
                        gif_uri,
                        media_file_size(gif_uri, base_path),
                        row["timestamp"],
                        expires_at,
                    )
                )

            if inserts:

                def _write(
                    conn: sqlite3.Connection, inserts: list[tuple[Any, ...]] = inserts
                ) -> int:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO media_assets (
                            id, event_id, asset_type, file_path, file_size_bytes,
                            created_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        inserts,
                    )
                    return len(inserts)

                registered += await manager.execute_write(_write)

            cursor_id = str(rows[-1]["id"])
            if len(rows) < batch_size:
                break

        return registered

    async def backfill_media_assets(self, *, batch_size: int = 200) -> int:
        """Register missing GIF assets then backfill zero/missing file sizes."""
        gifs = await self.register_missing_gif_assets(batch_size=batch_size)
        sizes = await self.backfill_media_asset_sizes(batch_size=batch_size)
        return gifs + sizes

    async def sweep_orphan_gifs(
        self,
        now: datetime | None = None,
        *,
        grace_seconds: float = 3600.0,
        batch_size: int = 200,
    ) -> int:
        """Remove unreferenced old ``.gif`` previews under ``<base>/events``."""
        base_path = self._base_path()
        if base_path is None:
            return 0
        events_dir = Path(base_path) / "events"
        if not events_dir.is_dir():
            return 0
        manager = self.repository.manager
        batch_size = max(1, int(batch_size))
        ref_time = now or datetime.now(UTC)
        cutoff = ref_time.timestamp() - max(0.0, float(grace_seconds))
        deleted = 0
        entries: Iterator[Path] = events_dir.glob("*.gif")

        while True:
            batch: list[Path] = []
            try:
                for entry in entries:
                    try:
                        if entry.is_symlink() or not entry.is_file():
                            continue
                        if entry.stat().st_mtime > cutoff:
                            continue
                    except OSError:
                        continue
                    batch.append(entry)
                    if len(batch) >= batch_size:
                        break
            except OSError:
                pass
            if not batch:
                break

            variants_by_path: dict[Path, set[str]] = {}
            all_refs: set[str] = set()
            for path in batch:
                try:
                    resolved = str(path.resolve())
                except OSError:
                    resolved = str(path)
                variants = {
                    str(path),
                    resolved,
                    f"/media/events/{path.name}",
                    f"/media/{path.name}",
                    f"events/{path.name}",
                    f"media/events/{path.name}",
                }
                variants_by_path[path] = variants
                all_refs.update(variants)
            ref_list = sorted(all_refs)
            placeholders = ",".join("?" for _ in ref_list)

            def _db_refs(
                conn: sqlite3.Connection,
                ref_list: list[str] = ref_list,
                placeholders: str = placeholders,
            ) -> set[str]:
                cursor = conn.cursor()
                found: set[str] = set()
                cursor.execute(
                    f"SELECT file_path FROM media_assets WHERE file_path IN ({placeholders});",
                    ref_list,
                )
                for row in cursor.fetchall():
                    if row["file_path"]:
                        found.add(str(row["file_path"]))
                cursor.execute(
                    "SELECT metadata_json FROM camera_events WHERE json_valid(metadata_json) "
                    f"AND json_extract(metadata_json, '$.gif_uri') IN ({placeholders});",
                    ref_list,
                )
                for row in cursor.fetchall():
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    if isinstance(meta, dict):
                        gif_uri = meta.get("gif_uri")
                        if isinstance(gif_uri, str) and gif_uri:
                            found.add(gif_uri)
                return found

            referenced = await manager.execute_read(_db_refs)
            for path in batch:
                if any(variant in referenced for variant in variants_by_path[path]):
                    continue
                if not is_within_root(path, events_dir):
                    continue
                if path.is_symlink():
                    continue
                try:
                    path.unlink(missing_ok=True)
                    deleted += 1
                except OSError:
                    pass

        return deleted

    async def _run_loop(self) -> None:
        """Background loop executing scheduled retention purges."""
        while self._running:
            with contextlib.suppress(Exception):
                await self.purge_expired()
            await asyncio.sleep(self.check_interval_seconds)

    def start(self) -> None:
        """Start background retention worker."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop background retention worker."""
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
