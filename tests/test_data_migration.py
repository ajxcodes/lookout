"""Tests for the backup-first legacy storage migration."""

import sqlite3
from pathlib import Path

import pytest

from lookout.adapters.data_migration import (
    MigrationError,
    build_migration_plan,
    migrate_storage_data,
)

DATABASE = "lookout.db"


def _write_marker_db(path: Path, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE camera_events (id TEXT PRIMARY KEY, marker TEXT)")
        conn.execute("INSERT INTO camera_events VALUES (?, ?)", (marker, marker))
        conn.commit()
    finally:
        conn.close()


def _read_markers(path: Path) -> list[tuple[str]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT marker FROM camera_events").fetchall()
    finally:
        conn.close()


def test_migration_backs_up_stale_destination_and_copies_source(tmp_path: Path) -> None:
    """TR-15: stale destination is backed up before the rescue copy is installed."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")

    result = migrate_storage_data(source, destination)

    assert result.migrated is True
    assert result.plan is not None
    backup_dir = result.plan.backup_dir
    assert (backup_dir / DATABASE).is_file()
    assert (backup_dir / "events" / "stale.mp4").is_file()
    assert (destination / "events" / "fresh.mp4").is_file()
    assert not (destination / "events" / "stale.mp4").exists()
    assert _read_markers(destination / DATABASE) == [("fresh",)]
    assert (source / "events" / "fresh.mp4").is_file()
    assert _read_markers(source / DATABASE) == [("fresh",)]
    assert (destination / "storage-migration.json").is_file()


def test_migration_second_run_is_noop_and_force_creates_new_backup(tmp_path: Path) -> None:
    """TR-16: the marker makes a second run a no-op; --force backs up again."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")

    first = migrate_storage_data(source, destination)
    assert first.migrated is True
    backup_root = destination / "backups"
    assert len([p for p in backup_root.iterdir() if p.is_dir()]) == 1

    second = migrate_storage_data(source, destination)
    assert second.migrated is False
    assert len([p for p in backup_root.iterdir() if p.is_dir()]) == 1

    forced = migrate_storage_data(source, destination, force=True)
    assert forced.migrated is True
    assert len([p for p in backup_root.iterdir() if p.is_dir()]) == 2


def test_migration_dry_run_writes_nothing(tmp_path: Path) -> None:
    """TR-17: --dry-run reports the plan without writing."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")

    result = migrate_storage_data(source, destination, dry_run=True)

    assert result.migrated is False
    assert not (destination / "backups").exists()
    assert not (destination / "storage-migration.json").exists()


def test_migration_missing_source_raises(tmp_path: Path) -> None:
    """TR-18: a missing source raises and writes nothing to the destination."""
    source = tmp_path / "missing"
    destination = tmp_path / "data"

    with pytest.raises(MigrationError):
        migrate_storage_data(source, destination)

    assert not (destination / "backups").exists()
    assert not (destination / "storage-migration.json").exists()


def test_build_migration_plan_uses_timestamped_backup(tmp_path: Path) -> None:
    """The plan names a timestamped pre-migration backup under the root."""
    plan = build_migration_plan(tmp_path / "src", tmp_path / "dest")

    assert plan.backup_dir.parent == tmp_path / "dest" / "backups"
    assert plan.backup_dir.name.startswith("pre-migration-")
