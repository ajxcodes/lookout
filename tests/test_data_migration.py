"""Tests for the backup-first legacy storage migration."""

import contextlib
import io
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import lookout.adapters.data_migration as dm
from lookout.adapters.data_migration import (
    MigrationError,
    build_migration_plan,
    main,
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


def _snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    """Map every entry under ``root`` to its kind, bytes (files), and mode."""
    state: dict[str, tuple[object, ...]] = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        if path.is_dir():
            state[relative] = ("dir", path.stat().st_mode)
        else:
            state[relative] = ("file", path.read_bytes(), path.stat().st_mode)
    return state


def _copy_live_wal_database(workspace: Path, target: Path, marker: str) -> None:
    """Copy a WAL-mode database while its writer is open, then stop the writer."""
    live = workspace / "live-wal"
    live.mkdir()
    conn = sqlite3.connect(live / DATABASE)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE camera_events (id TEXT PRIMARY KEY, marker TEXT)")
        conn.execute("INSERT INTO camera_events VALUES (?, ?)", (marker, marker))
        conn.commit()
        assert (live / f"{DATABASE}-wal").exists()
        target.mkdir(parents=True, exist_ok=True)
        for name in (DATABASE, f"{DATABASE}-wal", f"{DATABASE}-shm"):
            shutil.copy2(live / name, target / name)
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


def test_destination_wal_is_backed_up_and_replaced(tmp_path: Path) -> None:
    """TR-1: a destination WAL present at start is backed up and replaced."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _copy_live_wal_database(tmp_path, destination, "stale")
    assert (destination / f"{DATABASE}-wal").exists()
    (destination / "events").mkdir()
    (destination / "events" / "stale.mp4").write_bytes(b"stale")

    result = migrate_storage_data(source, destination)

    assert result.migrated is True
    assert result.plan is not None
    assert _read_markers(destination / DATABASE) == [("fresh",)]
    assert _read_markers(result.plan.backup_dir / DATABASE) == [("stale",)]
    assert not (destination / f"{DATABASE}-wal").exists()
    assert not (destination / f"{DATABASE}-shm").exists()


def test_vanished_destination_sidecar_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-2: a sidecar that vanishes after planning is recorded, not fatal."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _write_marker_db(destination / DATABASE, "stale")
    phantom = destination / f"{DATABASE}-wal"
    original = dm._existing_items

    def existing_with_phantom(plan: dm.MigrationPlan) -> list[tuple[Path, Path]]:
        return [*original(plan), (phantom, plan.backup_dir / f"{DATABASE}-wal")]

    monkeypatch.setattr(dm, "_existing_items", existing_with_phantom)

    result = migrate_storage_data(source, destination)

    assert str(phantom) in result.vanished
    assert result.migrated is True
    assert (destination / "storage-migration.json").exists()


def test_failure_during_backup_leaves_destination_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-3: a failure while copying the backup leaves the destination intact."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")
    before = _snapshot(destination)
    original = dm._backup_destination_entry
    calls = [0]

    def flaky(current: Path, backup: Path) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("simulated backup failure")
        original(current, backup)

    monkeypatch.setattr(dm, "_backup_destination_entry", flaky)

    with pytest.raises(OSError, match="simulated backup failure"):
        migrate_storage_data(source, destination)

    assert _snapshot(destination) == before
    assert not (destination / "storage-migration.json").exists()
    assert not (destination / "backups").exists()


def test_failure_during_commit_rolls_back_destination_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-4: a mid-run commit failure restores the destination exactly."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")
    (destination / "snapshots").mkdir()
    (destination / "snapshots" / "stale.jpg").write_bytes(b"stale-snapshot")
    before = _snapshot(destination)
    original = dm._install_staged_item
    calls = [0]

    def flaky(staged: Path, target: Path) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("simulated mid-run failure")
        original(staged, target)

    monkeypatch.setattr(dm, "_install_staged_item", flaky)

    with pytest.raises(OSError, match="simulated mid-run failure"):
        migrate_storage_data(source, destination)

    assert _snapshot(destination) == before
    assert not (destination / "storage-migration.json").exists()
    assert not (destination / "backups").exists()


def test_unreadable_source_file_is_reported_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-5: an unreadable source file is skipped and named in the manifest."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    (source / "sidecars").mkdir()
    (source / "sidecars" / "cam_sidecar.json").write_text("{}", encoding="utf-8")
    original = dm._copy_file

    def flaky_copy(src: Path, dest: Path) -> None:
        if src.name == "cam_sidecar.json":
            raise PermissionError("simulated unreadable source file")
        original(src, dest)

    monkeypatch.setattr(dm, "_copy_file", flaky_copy)

    result = migrate_storage_data(source, destination)

    assert result.migrated is True
    assert any(Path(item["path"]).name == "cam_sidecar.json" for item in result.skipped)
    assert result.plan is not None
    manifest = json.loads((result.plan.backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert any(Path(item["path"]).name == "cam_sidecar.json" for item in manifest["skipped"])
    assert (destination / "events" / "fresh.mp4").exists()
    assert (destination / "storage-migration.json").exists()


def test_cli_exits_nonzero_when_source_files_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-6: skipped source files make the CLI exit 2 and print each path."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    (source / "sidecars").mkdir()
    (source / "sidecars" / "cam_sidecar.json").write_text("{}", encoding="utf-8")
    original = dm._copy_file

    def flaky_copy(src: Path, dest: Path) -> None:
        if src.name == "cam_sidecar.json":
            raise PermissionError("simulated unreadable source file")
        original(src, dest)

    monkeypatch.setattr(dm, "_copy_file", flaky_copy)

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        code = main(["--source", str(source), "--dest", str(destination)])

    assert code == 2
    assert "cam_sidecar.json" in stderr.getvalue()
    assert (destination / "storage-migration.json").exists()


def test_migration_is_idempotent_and_manifest_is_written_on_success(
    tmp_path: Path,
) -> None:
    """TR-7: a successful run writes one manifest; the marker makes reruns no-ops."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")
    backup_root = destination / "backups"

    first = migrate_storage_data(source, destination)
    assert first.migrated is True
    backups = [path for path in backup_root.iterdir() if path.is_dir()]
    assert len(backups) == 1
    assert (backups[0] / "manifest.json").is_file()

    second = migrate_storage_data(source, destination)
    assert second.migrated is False
    assert len([path for path in backup_root.iterdir() if path.is_dir()]) == 1

    forced = migrate_storage_data(source, destination, force=True)
    assert forced.migrated is True
    assert len([path for path in backup_root.iterdir() if path.is_dir()]) == 2


def test_unreadable_source_database_aborts_before_destination_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-8: an unreadable source database aborts without touching the destination."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")
    before = _snapshot(destination)

    def broken(source_path: Path, destination_path: Path) -> None:
        raise sqlite3.OperationalError("unreadable source database")

    monkeypatch.setattr(dm, "_sqlite_backup", broken)

    with pytest.raises(MigrationError, match="source database"):
        migrate_storage_data(source, destination)

    assert _snapshot(destination) == before
    assert not (destination / "storage-migration.json").exists()
    assert not (destination / "backups").exists()


def test_failed_forced_migration_restores_existing_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-9: a failed --force run restores the pre-existing marker exactly."""
    source = tmp_path / "app-data"
    destination = tmp_path / "data"
    _write_marker_db(source / DATABASE, "fresh")
    (source / "events").mkdir(parents=True)
    (source / "events" / "fresh.mp4").write_bytes(b"fresh")
    _write_marker_db(destination / DATABASE, "stale")
    (destination / "events").mkdir(parents=True)
    (destination / "events" / "stale.mp4").write_bytes(b"stale")
    marker = destination / "storage-migration.json"
    marker.write_text(
        json.dumps(
            {
                "created_at": "20260101T000000Z",
                "backup_dir": str(destination / "backups" / "pre-migration-old"),
                "source": str(source),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    marker_bytes = marker.read_bytes()
    before = _snapshot(destination)

    def flaky(staged: Path, target: Path) -> None:
        raise OSError("simulated forced failure")

    monkeypatch.setattr(dm, "_install_staged_item", flaky)

    with pytest.raises(OSError, match="simulated forced failure"):
        migrate_storage_data(source, destination, force=True)

    assert marker.read_bytes() == marker_bytes
    assert _snapshot(destination) == before
    assert not (destination / "backups").exists()
