"""Backup-first, one-time migration of legacy Lookout data onto the persistent root.

The runtime image used to write its SQLite database, event clips, snapshots, and
sidecars to the container writable layer (``/app/data``). This stdlib-only module
copies that rescue tree onto the mounted persistent volume, moving any stale
destination history into ``<destination>/backups/pre-migration-<UTC>/`` first so
nothing is lost. The source is never modified.

It runs both as ``lookout migrate-storage`` and standalone:

    python /tmp/data_migration.py --source /app/data --dest /data
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_SOURCE = Path("/app/data")
DEFAULT_DATABASE = "lookout.db"
MIGRATION_MARKER = "storage-migration.json"
BACKUP_ROOT = "backups"
ITEM_DIRS = ("events", "snapshots", "sidecars")
ITEM_FILES = ("ha_sync_state.json",)


class MigrationError(RuntimeError):
    """Raised when the storage migration cannot be planned or completed safely."""


@dataclass
class MigrationPlan:
    """Resolved source/destination layout and timestamped backup location."""

    source: Path
    destination: Path
    database: str
    backup_dir: Path
    timestamp: str

    @property
    def source_database(self) -> Path:
        return self.source / self.database

    @property
    def destination_database(self) -> Path:
        return self.destination / self.database

    @property
    def marker_path(self) -> Path:
        return self.destination / MIGRATION_MARKER


@dataclass
class MigrationResult:
    """Outcome of a migration attempt."""

    migrated: bool
    dry_run: bool = False
    plan: MigrationPlan | None = None
    backed_up: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)


def _timestamp(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")


def build_migration_plan(
    source: str | Path,
    destination: str | Path,
    database: str = DEFAULT_DATABASE,
    now: datetime | None = None,
) -> MigrationPlan:
    """Build the layout for migrating ``source`` onto ``destination``."""
    src = Path(source).expanduser()
    dest = Path(destination).expanduser()
    stamp = _timestamp(now)
    backup_dir = dest / BACKUP_ROOT / f"pre-migration-{stamp}"
    suffix = 1
    while backup_dir.exists():
        backup_dir = dest / BACKUP_ROOT / f"pre-migration-{stamp}-{suffix}"
        suffix += 1
    return MigrationPlan(
        source=src,
        destination=dest,
        database=database,
        backup_dir=backup_dir,
        timestamp=stamp,
    )


def _sqlite_backup(source: Path, destination: Path) -> None:
    """Copy ``source`` to ``destination`` through SQLite's consistent backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()

    source_conn = sqlite3.connect(str(source))
    try:
        destination_conn = sqlite3.connect(str(destination))
        try:
            source_conn.backup(destination_conn)
            row = destination_conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                raise MigrationError(f"SQLite integrity check failed: {row!r}")
        finally:
            destination_conn.close()
    finally:
        source_conn.close()


def _existing_items(plan: MigrationPlan) -> list[tuple[Path, Path]]:
    """Return ``(current, backup)`` pairs for destination entries to back up."""
    entries: list[tuple[Path, Path]] = []
    db_path = plan.destination_database
    if db_path.exists():
        entries.append((db_path, plan.backup_dir / plan.database))
    for suffix in ("-wal", "-shm"):
        sidecar = plan.destination / f"{plan.database}{suffix}"
        if sidecar.exists():
            entries.append((sidecar, plan.backup_dir / f"{plan.database}{suffix}"))
    for name in (*ITEM_DIRS, *ITEM_FILES):
        path = plan.destination / name
        if path.exists():
            entries.append((path, plan.backup_dir / name))
    return entries


def _source_items(plan: MigrationPlan) -> list[tuple[Path, Path]]:
    """Return ``(source, destination)`` pairs for source entries to install."""
    entries: list[tuple[Path, Path]] = []
    if plan.source_database.exists():
        entries.append((plan.source_database, plan.destination_database))
    for name in (*ITEM_DIRS, *ITEM_FILES):
        path = plan.source / name
        if path.exists():
            entries.append((path, plan.destination / name))
    return entries


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def migrate_storage_data(
    source: str | Path,
    destination: str | Path,
    *,
    database: str = DEFAULT_DATABASE,
    dry_run: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> MigrationResult:
    """Back up ``destination`` and install the legacy ``source`` data.

    A marker at the destination makes the operation idempotent: a second run
    returns ``migrated=False`` unless ``force`` is set. ``dry_run`` reports the
    plan without writing anything.
    """
    plan = build_migration_plan(source, destination, database=database, now=now)

    if not plan.source.is_dir():
        raise MigrationError(f"Migration source does not exist: {plan.source}")
    if plan.source.resolve() == plan.destination.resolve():
        raise MigrationError("Migration source and destination must differ")

    if plan.marker_path.exists() and not force:
        return MigrationResult(migrated=False, plan=plan)
    if dry_run:
        return MigrationResult(
            migrated=False,
            dry_run=True,
            plan=plan,
            backed_up=[str(current) for current, _ in _existing_items(plan)],
            copied=[str(src) for src, _ in _source_items(plan)],
        )

    plan.destination.mkdir(parents=True, exist_ok=True)
    plan.backup_dir.mkdir(parents=True, exist_ok=False)

    backed_up: list[str] = []
    moved: list[tuple[Path, Path]] = []
    try:
        for current, backup in _existing_items(plan):
            backup.parent.mkdir(parents=True, exist_ok=True)
            if current == plan.destination_database:
                _sqlite_backup(current, backup)
                current.unlink(missing_ok=True)
            else:
                shutil.move(str(current), str(backup))
            moved.append((current, backup))
            backed_up.append(str(current))

        # Remove WAL/SHM sidecars that were not part of the backup snapshot.
        for suffix in ("-wal", "-shm"):
            sidecar = plan.destination / f"{plan.database}{suffix}"
            sidecar.unlink(missing_ok=True)

        copied: list[str] = []
        for src, dest in _source_items(plan):
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src == plan.source_database:
                _sqlite_backup(src, dest)
            elif src.is_dir():
                shutil.copytree(src, dest)
            else:
                shutil.copy2(src, dest)
            copied.append(str(src))

        manifest = {
            "source": str(plan.source),
            "destination": str(plan.destination),
            "database": plan.database,
            "created_at": plan.timestamp,
            "backed_up": backed_up,
            "copied": copied,
        }
        _write_json(plan.backup_dir / "manifest.json", manifest)
        _write_json(
            plan.marker_path,
            {
                "created_at": plan.timestamp,
                "backup_dir": str(plan.backup_dir),
                "source": str(plan.source),
            },
        )
    except Exception:
        for _src, dest in reversed(list(_source_items(plan))):
            if dest.is_dir():
                shutil.rmtree(dest, ignore_errors=True)
            else:
                dest.unlink(missing_ok=True)
        for current, backup in reversed(moved):
            if backup.exists():
                current.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(backup), str(current))
        shutil.rmtree(plan.backup_dir, ignore_errors=True)
        raise

    return MigrationResult(
        migrated=True,
        plan=plan,
        backed_up=backed_up,
        copied=copied,
    )


def _fallback_data_root() -> Path:
    """Resolve the persistent root without requiring the installed package."""
    env_value = (os.environ.get("LOOKOUT_DATA_DIR") or "").strip()
    if env_value:
        return Path(env_value)
    container = Path("/data")
    return container if container.is_dir() else Path("./data")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the one-time storage migration."""
    parser = argparse.ArgumentParser(
        prog="lookout migrate-storage",
        description="Back up and migrate legacy Lookout data onto the persistent volume.",
    )
    parser.add_argument(
        "--source",
        default=str(DEFAULT_SOURCE),
        help="Legacy data directory (default: /app/data)",
    )
    parser.add_argument(
        "--dest",
        default=None,
        help="Persistent destination root (default: resolved data root)",
    )
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="Database filename")
    parser.add_argument("--dry-run", action="store_true", help="Report the plan without writing")
    parser.add_argument("--force", action="store_true", help="Re-run despite the marker")
    args = parser.parse_args(argv)

    destination = args.dest
    if destination is None:
        try:
            from lookout.storage_paths import resolve_data_root

            destination = str(resolve_data_root())
        except Exception:
            destination = str(_fallback_data_root())

    try:
        result = migrate_storage_data(
            args.source,
            destination,
            database=args.database,
            dry_run=args.dry_run,
            force=args.force,
        )
    except MigrationError as err:
        print(f"migrate-storage: {err}", file=sys.stderr)
        return 1

    if result.dry_run:
        plan = result.plan
        assert plan is not None
        print(f"Dry run: would migrate {plan.source} -> {plan.destination}")
        for item in result.copied:
            print(f"  would copy {item}")
        for item in result.backed_up:
            print(f"  would back up {item}")
        return 0

    if not result.migrated:
        print("migrate-storage: already migrated (use --force to run again)")
        return 0

    plan = result.plan
    assert plan is not None
    print(f"Migrated {plan.source} -> {plan.destination}")
    print(f"Backup: {plan.backup_dir}")
    print(f"Copied {len(result.copied)} item(s); backed up {len(result.backed_up)} item(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
