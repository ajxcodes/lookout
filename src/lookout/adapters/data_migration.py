"""Backup-first, one-time migration of legacy Lookout data onto the persistent root.

The runtime image used to write its SQLite database, event clips, snapshots, and
sidecars to the container writable layer (``/app/data``). This stdlib-only module
copies that rescue tree onto the mounted persistent volume. Every stale destination
entry is copied into ``<destination>/backups/pre-migration-<UTC>/`` before anything
is replaced, so a failure at any point leaves the destination byte-identical. The
source is never modified.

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

if __name__ == "__main__":
    # Executing this file as a script puts its package directory first on
    # ``sys.path``, where the sibling ``tempfile.py`` adapter shadows the stdlib
    # module of the same name. Drop it so the import below resolves to stdlib.
    _module_dir = Path(__file__).resolve().parent
    sys.path[:] = [entry for entry in sys.path if Path(entry or ".").resolve() != _module_dir]

import tempfile  # noqa: E402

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
    skipped: list[dict[str, str]] = field(default_factory=list)
    vanished: list[str] = field(default_factory=list)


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

    source_uri = source.resolve().as_uri() + "?mode=ro"
    source_conn = sqlite3.connect(source_uri, uri=True)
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


def _lexists(path: Path) -> bool:
    """Return whether ``path`` exists, treating a broken symlink as present."""
    return path.exists() or path.is_symlink()


def _remove_path(path: Path) -> None:
    """Remove a file, symlink, or directory tree if present."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _copy_metadata(source: Path, destination: Path) -> None:
    """Best-effort preservation of mode, timestamps, and ownership."""
    try:
        shutil.copystat(source, destination)
        stat = source.stat()
        os.chown(destination, stat.st_uid, stat.st_gid)
    except OSError:
        pass


def _copy_file(source: Path, destination: Path) -> None:
    """Copy one file preserving mode, timestamps, and best-effort ownership."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    _copy_metadata(source, destination)


def _copy_tree(
    source: Path,
    destination: Path,
    skipped: list[dict[str, str]] | None = None,
) -> None:
    """Copy a directory tree, optionally recording unreadable/vanished entries.

    With ``skipped=None`` the copy is strict and every error propagates. With a
    list, ``PermissionError`` and ``FileNotFoundError`` are recorded and the copy
    continues with the remaining siblings; other ``OSError`` values still raise.
    """
    try:
        with os.scandir(source) as iterator:
            entries = list(iterator)
    except (PermissionError, FileNotFoundError) as err:
        if skipped is None:
            raise
        _remove_path(destination)
        skipped.append({"path": str(source), "error": str(err)})
        return

    destination.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        child = Path(entry.path)
        target = destination / entry.name
        try:
            if entry.is_symlink():
                os.symlink(os.readlink(child), target)
            elif entry.is_dir(follow_symlinks=False):
                _copy_tree(child, target, skipped)
            else:
                _copy_file(child, target)
        except (PermissionError, FileNotFoundError) as err:
            if skipped is None:
                raise
            _remove_path(target)
            skipped.append({"path": str(child), "error": str(err)})
    _copy_metadata(source, destination)


def _existing_items(plan: MigrationPlan) -> list[tuple[Path, Path]]:
    """Return ``(current, backup)`` pairs for destination entries to back up."""
    entries: list[tuple[Path, Path]] = []
    db_path = plan.destination_database
    if _lexists(db_path):
        entries.append((db_path, plan.backup_dir / plan.database))
    for suffix in ("-wal", "-shm"):
        sidecar = plan.destination / f"{plan.database}{suffix}"
        if _lexists(sidecar):
            entries.append((sidecar, plan.backup_dir / f"{plan.database}{suffix}"))
    for name in (*ITEM_DIRS, *ITEM_FILES):
        path = plan.destination / name
        if _lexists(path):
            entries.append((path, plan.backup_dir / name))
    return entries


def _source_items(plan: MigrationPlan) -> list[tuple[Path, Path]]:
    """Return ``(source, destination)`` pairs for source entries to install."""
    entries: list[tuple[Path, Path]] = []
    if _lexists(plan.source_database):
        entries.append((plan.source_database, plan.destination_database))
    for name in (*ITEM_DIRS, *ITEM_FILES):
        path = plan.source / name
        if _lexists(path):
            entries.append((path, plan.destination / name))
    return entries


def _write_json(path: Path, payload: Mapping[str, object]) -> None:
    """Atomically write ``payload`` as JSON to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _verify_database(path: Path) -> None:
    """Raise ``MigrationError`` unless the SQLite database at ``path`` is sound."""
    try:
        connection = sqlite3.connect(str(path))
        try:
            row = connection.execute("PRAGMA integrity_check").fetchone()
        finally:
            connection.close()
    except sqlite3.Error as err:
        raise MigrationError(f"SQLite integrity check failed for {path}: {err}") from err
    if not row or row[0] != "ok":
        raise MigrationError(f"SQLite integrity check failed for {path}: {row!r}")


def _backup_destination_entry(current: Path, backup: Path) -> None:
    """Copy one destination entry into the backup without touching the original."""
    backup.parent.mkdir(parents=True, exist_ok=True)
    if current.is_dir() and not current.is_symlink():
        _copy_tree(current, backup, skipped=None)
    else:
        _copy_file(current, backup)


def _backup_destination(plan: MigrationPlan) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Copy every destination entry into the backup; never move or delete one."""
    backed_up: list[tuple[Path, Path]] = []
    vanished: list[str] = []
    for current, backup in _existing_items(plan):
        try:
            _backup_destination_entry(current, backup)
        except FileNotFoundError:
            _remove_path(backup)
            vanished.append(str(current))
            continue
        backed_up.append((current, backup))
    backup_database = plan.backup_dir / plan.database
    if _lexists(backup_database):
        _verify_database(backup_database)
    return backed_up, vanished


def _stage_source(
    plan: MigrationPlan,
    staging: Path,
    skipped: list[dict[str, str]],
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Copy the rescue tree into ``staging``; unreadable entries are recorded."""
    staged: list[tuple[Path, Path]] = []
    staged_items: list[str] = []
    for source, destination in _source_items(plan):
        staged_path = staging / destination.name
        if source == plan.source_database:
            try:
                _sqlite_backup(source, staged_path)
            except (OSError, sqlite3.Error) as err:
                raise MigrationError(
                    f"Cannot read migration source database {source}: {err}"
                ) from err
            staged.append((staged_path, destination))
            staged_items.append(str(source))
        elif source.is_dir():
            _copy_tree(source, staged_path, skipped)
            if _lexists(staged_path):
                staged.append((staged_path, destination))
                staged_items.append(str(source))
        else:
            try:
                _copy_file(source, staged_path)
            except (PermissionError, FileNotFoundError) as err:
                _remove_path(staged_path)
                skipped.append({"path": str(source), "error": str(err)})
                continue
            staged.append((staged_path, destination))
            staged_items.append(str(source))
    return staged, staged_items


def _install_staged_item(staged: Path, destination: Path) -> None:
    """Install one staged entry at its final destination on the same filesystem."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staged, destination)


def _commit_staged(
    plan: MigrationPlan,
    staged: list[tuple[Path, Path]],
    backed_up_pairs: list[tuple[Path, Path]],
    displaced: Path,
    backed_up: list[str],
    copied: list[str],
    skipped: list[dict[str, str]],
    vanished: list[str],
) -> None:
    """Displace originals, install staged entries, then write manifest and marker."""
    installed: list[Path] = []
    moved: list[tuple[Path, Path]] = []
    marker_existed = _lexists(plan.marker_path)
    marker_moved = False
    try:
        for current, _backup in backed_up_pairs:
            displaced_path = displaced / current.name
            try:
                os.replace(current, displaced_path)
            except FileNotFoundError:
                vanished.append(str(current))
                continue
            moved.append((current, displaced_path))
        if marker_existed:
            displaced_marker = displaced / MIGRATION_MARKER
            os.replace(plan.marker_path, displaced_marker)
            marker_moved = True
            moved.append((plan.marker_path, displaced_marker))
        for staged_path, destination_path in staged:
            if _lexists(destination_path):
                raise MigrationError(
                    f"Refusing to overwrite unbacked destination path: {destination_path}"
                )
            _install_staged_item(staged_path, destination_path)
            installed.append(destination_path)
        manifest = {
            "source": str(plan.source),
            "destination": str(plan.destination),
            "database": plan.database,
            "created_at": plan.timestamp,
            "backed_up": backed_up,
            "copied": copied,
            "skipped": skipped,
            "vanished": vanished,
        }
        _write_json(plan.backup_dir / "manifest.json", manifest)
        _write_json(
            plan.marker_path,
            {
                "created_at": plan.timestamp,
                "backup_dir": str(plan.backup_dir),
                "source": str(plan.source),
                "skipped": skipped,
            },
        )
    except BaseException:
        for installed_path in reversed(installed):
            _remove_path(installed_path)
        if marker_moved or not marker_existed:
            _remove_path(plan.marker_path)
        for original, displaced_path in reversed(moved):
            if _lexists(displaced_path):
                original.parent.mkdir(parents=True, exist_ok=True)
                os.replace(displaced_path, original)
        raise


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

    destination_existed = plan.destination.exists()
    backups_existed = (plan.destination / BACKUP_ROOT).exists()
    staging: Path | None = None
    displaced: Path | None = None
    backed_up: list[str] = []
    copied: list[str] = []
    skipped: list[dict[str, str]] = []
    vanished: list[str] = []
    try:
        plan.destination.mkdir(parents=True, exist_ok=True)
        plan.backup_dir.parent.mkdir(parents=True, exist_ok=True)
        plan.backup_dir.mkdir(parents=True, exist_ok=False)

        backed_up_pairs, vanished = _backup_destination(plan)
        backed_up = [str(current) for current, _ in backed_up_pairs]

        staging = Path(tempfile.mkdtemp(prefix=".migrate-storage-staging-", dir=plan.destination))
        staged, copied = _stage_source(plan, staging, skipped)

        backed_up_paths = {current for current, _ in backed_up_pairs}
        for suffix in ("-wal", "-shm"):
            sidecar = plan.destination / f"{plan.database}{suffix}"
            if _lexists(sidecar) and sidecar not in backed_up_paths:
                raise MigrationError(
                    f"Destination sidecar {sidecar} was not backed up; "
                    "refusing to replace the database"
                )

        displaced = Path(
            tempfile.mkdtemp(prefix=".migrate-storage-displaced-", dir=plan.destination)
        )
        _commit_staged(
            plan,
            staged,
            backed_up_pairs,
            displaced,
            backed_up,
            copied,
            skipped,
            vanished,
        )
    except BaseException:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if displaced is not None:
            shutil.rmtree(displaced, ignore_errors=True)
        shutil.rmtree(plan.backup_dir, ignore_errors=True)
        if not backups_existed:
            _remove_path(plan.destination / BACKUP_ROOT)
        if not destination_existed:
            _remove_path(plan.destination)
        raise

    if staging is not None:
        shutil.rmtree(staging, ignore_errors=True)
    if displaced is not None:
        shutil.rmtree(displaced, ignore_errors=True)

    return MigrationResult(
        migrated=True,
        plan=plan,
        backed_up=backed_up,
        copied=copied,
        skipped=skipped,
        vanished=vanished,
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
    if result.skipped:
        for skipped_entry in result.skipped:
            print(
                f"migrate-storage: skipped {skipped_entry['path']}: {skipped_entry['error']}",
                file=sys.stderr,
            )
        print(
            "migrate-storage: some source files were skipped; fix permissions and "
            "re-run with --force",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
