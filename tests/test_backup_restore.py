"""TR-7…TR-16, TR-25, TR-26: restore validation, rollback, and schema drift."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
import yaml
from backup_helpers import (
    SECRET_API_KEY,
    corrupt_member_deflate,
    export_instance,
    mark_members_encrypted,
    read_members,
    rewrite_archive,
    write_instance,
)

import lookout.backup as backup_module
from lookout.adapters.sqlite import SqliteEventRepository
from lookout.adapters.sqlite.schema import initialize_database
from lookout.backup import REQUIRED_SCHEMA, restore_archive
from lookout.config.loader import load_config


def _target(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "target"
    return root / "config.yaml", root / "data" / "lookout.db", root / "data"


def _codes(report: object) -> list[str]:
    return [issue.code for issue in report.issues]  # type: ignore[attr-defined]


def test_restore_round_trip_restores_config_events_and_entities_on_clean_instance(
    tmp_path: Path,
) -> None:
    """TR-7 (AC1): a clean instance receives config, events, entities, and a backup."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    config_path, database_path, data_dir = _target(tmp_path)

    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert report.valid, report.issues
    assert report.pre_restore_backup_path is not None
    assert report.pre_restore_backup_path.is_dir()

    restored = load_config(config_path)
    assert restored.cameras[0].id == "cam-1"
    assert restored.storage.base_path == str(data_dir)
    assert restored.storage.database_path == str(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert (
            connection.execute("SELECT count(*) FROM camera_events WHERE id='evt-1'").fetchone()[0]
            == 1
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM household_members WHERE id='ent-1'"
            ).fetchone()[0]
            == 1
        )
    finally:
        connection.close()


def test_restore_dry_run_lists_contents_without_writing_targets(tmp_path: Path) -> None:
    """TR-8 (AC1): dry-run reports files/version/counts and writes nothing."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    config_path, database_path, data_dir = _target(tmp_path)

    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
        dry_run=True,
    )
    assert report.valid, report.issues
    assert report.dry_run is True
    assert report.archive_version == 1
    assert "config.yaml" in report.files
    assert "database/lookout.db" in report.files
    assert report.database["counts"]["camera_events"] == 1
    assert not config_path.exists()
    assert not database_path.exists()


def test_restore_redacted_archive_preserves_existing_secrets(tmp_path: Path) -> None:
    """TR-9 (AC3): existing credentials survive; a clean target warns to re-enter."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target_root = tmp_path / "target"
    write_instance(
        target_root,
        system_name="Old Name",
        api_key="existing-api",
        ring_token="existing-ring",
        destination="https://hooks.example/existing",
    )
    config_path = target_root / "config.yaml"
    database_path = target_root / "data" / "lookout.db"

    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=target_root / "data",
    )
    assert report.valid, report.issues
    restored = load_config(config_path)
    assert restored.api_key == "existing-api"
    assert restored.ring.refresh_token == "existing-ring"
    assert restored.notification_targets[0].destination == "https://hooks.example/existing"
    assert restored.system_name == "Backup Test"

    clean_config, clean_database, clean_data = _target(tmp_path / "clean")
    clean = restore_archive(
        archive,
        config_path=clean_config,
        database_path=clean_database,
        data_dir=clean_data,
    )
    assert clean.valid, clean.issues
    clean_config_model = load_config(clean_config)
    assert clean_config_model.api_key is None
    assert clean_config_model.notification_targets[0].destination == "***REDACTED***"
    assert any("Credentials" in warning for warning in clean.warnings)


def test_restore_rejects_mismatched_app_version_before_writing(tmp_path: Path) -> None:
    """TR-10 (AC2): a future version is rejected with no target or backup writes."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    future = rewrite_archive(
        archive,
        tmp_path / "future.zip",
        manifest_update=lambda manifest: manifest.update({"app_version": "9.9.9"}),
    )
    config_path, database_path, data_dir = _target(tmp_path)
    config_path.parent.mkdir(parents=True)
    config_path.write_text("system_name: Existing\n", encoding="utf-8")
    database_path.parent.mkdir(parents=True)
    database_path.write_bytes(b"existing-database")
    before = (config_path.read_bytes(), database_path.read_bytes())

    report = restore_archive(
        future,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "version_unsupported" in _codes(report)
    assert (config_path.read_bytes(), database_path.read_bytes()) == before
    assert not (data_dir / "backups").exists()


def test_restore_rejects_corrupt_database_before_writing(tmp_path: Path) -> None:
    """TR-11 (AC2): non-SQLite bytes fail integrity before any target write."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    corrupt_bytes = bytearray(read_members(archive)["database/lookout.db"])
    corrupt_bytes[:16] = b"not-a-sqlite-db!!"
    corrupt = rewrite_archive(
        archive,
        tmp_path / "corrupt.zip",
        overrides={"database/lookout.db": bytes(corrupt_bytes)},
    )
    config_path, database_path, data_dir = _target(tmp_path)

    report = restore_archive(
        corrupt,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "db_integrity_failed" in _codes(report)
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_rejects_schema_mismatch_before_writing(tmp_path: Path) -> None:
    """TR-12 (AC2): a missing required table is named and nothing is written."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    broken = tmp_path / "broken.db"
    broken.write_bytes(read_members(archive)["database/lookout.db"])
    connection = sqlite3.connect(broken)
    try:
        connection.execute("DROP TABLE audit_log")
        connection.commit()
    finally:
        connection.close()
    dropped = rewrite_archive(
        archive,
        tmp_path / "dropped.zip",
        overrides={"database/lookout.db": broken.read_bytes()},
    )
    config_path, database_path, data_dir = _target(tmp_path)

    report = restore_archive(
        dropped,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    codes = _codes(report)
    assert "db_schema_mismatch" in codes
    issue = next(issue for issue in report.issues if issue.code == "db_schema_mismatch")
    assert "audit_log" in issue.detail
    assert not config_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_rejects_unsafe_archive_paths_and_target_path_conflicts(
    tmp_path: Path,
) -> None:
    """TR-13 (AC2, SR6): unexpected members and symlink/self targets are rejected."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    with_extra = rewrite_archive(
        archive,
        tmp_path / "extra.zip",
        extra_members={"unexpected.txt": b"not allowed", "../escape": b"traversal"},
    )
    config_path, database_path, data_dir = _target(tmp_path)
    unsafe = restore_archive(
        with_extra,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "unsafe_archive_path" in _codes(unsafe)
    assert not config_path.exists()

    same_target = tmp_path / "same.yaml"
    conflict = restore_archive(
        archive,
        config_path=same_target,
        database_path=same_target,
        data_dir=tmp_path / "same-data",
    )
    assert "path_conflict" in _codes(conflict)

    linked = tmp_path / "linked-config.yaml"
    real = tmp_path / "real-config.yaml"
    real.write_text("system_name: Real\n", encoding="utf-8")
    linked.symlink_to(real)
    symlinked = restore_archive(
        archive,
        config_path=linked,
        database_path=tmp_path / "symlink-data" / "lookout.db",
        data_dir=tmp_path / "symlink-data",
    )
    assert "path_conflict" in _codes(symlinked)
    assert real.read_text(encoding="utf-8") == "system_name: Real\n"


def test_inspect_and_restore_reject_unreadable_members_without_crashing(
    tmp_path: Path,
) -> None:
    """Regression (AC2, SR6): encrypted and corrupt-deflate members are named."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    config_path, database_path, data_dir = _target(tmp_path)

    encrypted_config = mark_members_encrypted(
        archive, tmp_path / "encrypted-config.zip", ("config.yaml",)
    )
    inspected = backup_module.inspect_archive(encrypted_config)
    assert not inspected.valid
    assert "unsafe_archive_path" in _codes(inspected)
    assert inspected.config_bytes == b""
    assert inspected.database_bytes == b""

    encrypted_report = restore_archive(
        encrypted_config,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "unsafe_archive_path" in _codes(encrypted_report)
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()

    encrypted_manifest = mark_members_encrypted(
        archive, tmp_path / "encrypted-manifest.zip", ("manifest.json",)
    )
    with pytest.raises(backup_module.BackupError) as raised:
        backup_module.inspect_archive(encrypted_manifest)
    assert raised.value.code == "archive_unreadable"
    with pytest.raises(backup_module.BackupError) as restore_raised:
        restore_archive(
            encrypted_manifest,
            config_path=config_path,
            database_path=database_path,
            data_dir=data_dir,
        )
    assert restore_raised.value.code == "archive_unreadable"
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()

    corrupt = corrupt_member_deflate(archive, tmp_path / "corrupt-deflate.zip", "config.yaml")
    with pytest.raises(backup_module.BackupError) as corrupt_raised:
        backup_module.inspect_archive(corrupt)
    assert corrupt_raised.value.code == "archive_unreadable"
    with pytest.raises(backup_module.BackupError) as corrupt_restore:
        restore_archive(
            corrupt,
            config_path=config_path,
            database_path=database_path,
            data_dir=data_dir,
        )
    assert corrupt_restore.value.code == "archive_unreadable"
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_requires_secret_confirmation_for_include_secrets_archive(
    tmp_path: Path,
) -> None:
    """TR-14 (AC3, SR2): include-secrets archives need the explicit token."""
    archive, _config, _config_path, _database = export_instance(
        tmp_path / "source", include_secrets=True
    )
    config_path, database_path, data_dir = _target(tmp_path)

    refused = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "secrets_not_confirmed" in _codes(refused)
    assert not config_path.exists()

    accepted = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
        confirm_secrets="INCLUDE-SECRETS",
    )
    assert accepted.valid, accepted.issues
    assert SECRET_API_KEY in config_path.read_text(encoding="utf-8")


def test_restore_creates_pre_restore_backup_with_config_and_database(
    tmp_path: Path,
) -> None:
    """TR-15 (AC4): the displaced instance is preserved in backups/pre-restore-*."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target_root = tmp_path / "target"
    write_instance(target_root, system_name="Before Restore")
    config_path = target_root / "config.yaml"
    database_path = target_root / "data" / "lookout.db"
    old_config_bytes = config_path.read_bytes()
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO camera_events (id, camera_id, timestamp, category, threat_level,"
            " summary, metrics_json, provenance_json, metadata_json, created_at)"
            " VALUES ('evt-old', 'cam-1', '2026-12-13T03:00:00+00:00', 'unknown_visitor',"
            " 0, 'old', '{}', '[]', '{}', '2026-12-13T03:00:00+00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=target_root / "data",
    )
    assert report.valid, report.issues
    assert report.pre_restore_backup_path is not None
    backup_dir = report.pre_restore_backup_path
    assert (backup_dir / "config.yaml").read_bytes() == old_config_bytes
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["archive"] == archive.name

    backup_database = sqlite3.connect(backup_dir / "lookout.db")
    try:
        assert (
            backup_database.execute(
                "SELECT count(*) FROM camera_events WHERE id='evt-old'"
            ).fetchone()[0]
            == 1
        )
    finally:
        backup_database.close()

    restored = sqlite3.connect(database_path)
    try:
        assert (
            restored.execute("SELECT count(*) FROM camera_events WHERE id='evt-old'").fetchone()[0]
            == 0
        )
        assert (
            restored.execute("SELECT count(*) FROM camera_events WHERE id='evt-1'").fetchone()[0]
            == 1
        )
    finally:
        restored.close()


def test_restore_rolls_back_both_files_and_leaves_instance_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-16 (AC4, AC5): an install failure restores both files byte-for-byte."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target_root = tmp_path / "target"
    write_instance(target_root, system_name="Live Instance")
    config_path = target_root / "config.yaml"
    database_path = target_root / "data" / "lookout.db"
    before_config = config_path.read_bytes()
    before_database = database_path.read_bytes()

    def _boom(_staged: Path, _target: Path) -> None:
        raise RuntimeError("injected database install failure")

    monkeypatch.setattr(backup_module, "_install_database", _boom)
    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=target_root / "data",
    )
    assert "restore_install_failed" in _codes(report)
    assert config_path.read_bytes() == before_config
    assert database_path.read_bytes() == before_database
    assert report.pre_restore_backup_path is not None
    assert report.pre_restore_backup_path.is_dir()

    restored_config = load_config(config_path)
    assert restored_config.system_name == "Live Instance"
    repository = SqliteEventRepository(db_path=database_path)
    events = asyncio.run(repository.find(limit=10))
    assert any(event.id == "evt-1" for event in events)


def test_restore_rejects_zero_byte_database_before_writing(tmp_path: Path) -> None:
    """A zero-byte database member is invalid and still gets DB diagnostics."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    empty = rewrite_archive(
        archive,
        tmp_path / "empty-database.zip",
        overrides={"database/lookout.db": b""},
    )
    inspected = backup_module.inspect_archive(empty)
    inspected_codes = _codes(inspected)
    assert not inspected.valid
    assert "database_invalid" in inspected_codes
    # The empty database is still opened and schema-checked.
    assert "db_schema_mismatch" in inspected_codes
    assert inspected.database_validated is False

    config_path, database_path, data_dir = _target(tmp_path)
    report = restore_archive(
        empty,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "database_invalid" in _codes(report)
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_rejects_zero_byte_config_before_writing(tmp_path: Path) -> None:
    """A zero-byte config member is rejected before any target write."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    empty = rewrite_archive(
        archive,
        tmp_path / "empty-config.zip",
        overrides={"config.yaml": b""},
    )
    inspected = backup_module.inspect_archive(empty)
    assert not inspected.valid
    assert "config_invalid" in _codes(inspected)

    config_path, database_path, data_dir = _target(tmp_path)
    report = restore_archive(
        empty,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "config_invalid" in _codes(report)
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_rejects_non_numeric_manifest_size(tmp_path: Path) -> None:
    """A malformed manifest size is a named rejection, not a traceback."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")

    def _bad_size(manifest: dict[str, object]) -> None:
        files = manifest["files"]
        assert isinstance(files, dict)
        files["database/lookout.db"]["size"] = "not-a-number"

    malformed = rewrite_archive(
        archive,
        tmp_path / "bad-size.zip",
        manifest_update=_bad_size,
    )
    inspected = backup_module.inspect_archive(malformed)
    assert not inspected.valid
    assert "manifest_invalid" in _codes(inspected)

    config_path, database_path, data_dir = _target(tmp_path)
    report = restore_archive(
        malformed,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "manifest_invalid" in _codes(report)
    assert not config_path.exists()
    assert not database_path.exists()
    assert not (data_dir / "backups").exists()


def test_restore_sidecar_displacement_failure_rolls_back_and_keeps_instance_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after the database was displaced must restore both files."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target_root = tmp_path / "target"
    write_instance(target_root, system_name="Live Instance")
    config_path = target_root / "config.yaml"
    database_path = target_root / "data" / "lookout.db"
    sidecar = database_path.with_name(database_path.name + "-wal")
    sidecar.write_bytes(b"")
    before_config = config_path.read_bytes()
    before_database = database_path.read_bytes()

    real_replace = backup_module.os.replace

    def _fail_on_wal_move(source: object, destination: object) -> None:
        if Path(destination).name.endswith("-wal"):
            raise OSError("injected sidecar displacement failure")
        real_replace(source, destination)

    monkeypatch.setattr(backup_module.os, "replace", _fail_on_wal_move)
    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=target_root / "data",
    )

    assert "restore_install_failed" in _codes(report)
    assert config_path.read_bytes() == before_config
    assert database_path.read_bytes() == before_database
    assert report.pre_restore_backup_path is not None
    assert report.pre_restore_backup_path.is_dir()
    assert not list(target_root.glob(".lookout-displaced-*"))
    assert not list((target_root / "data").glob(".lookout-displaced-*"))

    restored_config = load_config(config_path)
    assert restored_config.system_name == "Live Instance"
    repository = SqliteEventRepository(db_path=database_path)
    events = asyncio.run(repository.find(limit=10))
    assert any(event.id == "evt-1" for event in events)


def test_restore_surfaces_rollback_failure_and_keeps_displaced_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed rollback gets its own reason and leaves the displaced copies intact."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target_root = tmp_path / "target"
    write_instance(target_root, system_name="Live Instance")
    config_path = target_root / "config.yaml"
    database_path = target_root / "data" / "lookout.db"
    database_path.with_name(database_path.name + "-wal").write_bytes(b"")

    real_replace = backup_module.os.replace

    def _fail_everything(source: object, destination: object) -> None:
        if Path(destination).name.endswith("-wal"):
            raise OSError("injected sidecar displacement failure")
        if ".lookout-displaced-" in str(source):
            raise OSError("injected rollback failure")
        real_replace(source, destination)

    monkeypatch.setattr(backup_module.os, "replace", _fail_everything)
    report = restore_archive(
        archive,
        config_path=config_path,
        database_path=database_path,
        data_dir=target_root / "data",
    )

    assert "restore_rollback_failed" in _codes(report)
    assert report.pre_restore_backup_path is not None
    displaced = list(target_root.glob(".lookout-displaced-*"))
    displaced.extend((target_root / "data").glob(".lookout-displaced-*"))
    assert displaced
    assert any(path.is_dir() and any(path.iterdir()) for path in displaced)


def test_required_schema_matches_fresh_schema_ddl(tmp_path: Path) -> None:
    """TR-25 (AC2): the validator's schema cannot drift from SCHEMA_DDL."""
    connection = sqlite3.connect(tmp_path / "fresh.db")
    try:
        initialize_database(connection)
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
        assert "camera_events_fts" in tables
        for table, columns in REQUIRED_SCHEMA.items():
            assert table in tables, table
            present = {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')}
            for column in columns:
                assert column in present, f"{table}.{column}"
    finally:
        connection.close()


def test_restore_rejects_invalid_config_schema_before_writing(tmp_path: Path) -> None:
    """TR-26 (AC2): a bad config is named before any target or backup write."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    invalid_config = yaml.safe_dump({"system_name": "Valid", "mystery_field": True}).encode()
    invalid = rewrite_archive(
        archive,
        tmp_path / "invalid-config.zip",
        overrides={"config.yaml": invalid_config},
    )
    config_path, database_path, data_dir = _target(tmp_path)

    report = restore_archive(
        invalid,
        config_path=config_path,
        database_path=database_path,
        data_dir=data_dir,
    )
    assert "config_invalid" in _codes(report)
    issue = next(issue for issue in report.issues if issue.code == "config_invalid")
    assert "mystery_field" in issue.detail
    assert not config_path.exists()
    assert not (data_dir / "backups").exists()
