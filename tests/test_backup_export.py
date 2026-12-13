"""TR-1…TR-6: archive export, redaction, WAL snapshot, and file safety."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import zipfile
from pathlib import Path

import pytest
from backup_helpers import (
    SECRET_API_KEY,
    SECRET_DESTINATION,
    SECRET_RING_TOKEN,
    SECRET_WYZE_PASSWORD,
    export_instance,
    read_members,
    write_instance,
)

import lookout
from lookout.backup import BackupError, export_archive, inspect_archive


def test_export_archive_contains_manifest_config_and_database(tmp_path: Path) -> None:
    """TR-1 (AC1): exact allowlist, archive version, and per-file hashes."""
    archive, _config, _config_path, _database = export_instance(tmp_path)
    members = read_members(archive)
    assert set(members) == {"manifest.json", "config.yaml", "database/lookout.db"}

    manifest = json.loads(members["manifest.json"])
    assert manifest["archive_version"] == 1
    for name in ("config.yaml", "database/lookout.db"):
        entry = manifest["files"][name]
        assert entry["size"] == len(members[name])
        assert entry["sha256"] == hashlib.sha256(members[name]).hexdigest()


def test_export_manifest_reports_contents_size_version_and_counts(tmp_path: Path) -> None:
    """TR-2 (AC1): manifest and inspect agree on version, files, and counts."""
    archive, _config, _config_path, _database = export_instance(tmp_path)
    members = read_members(archive)
    manifest = json.loads(members["manifest.json"])

    assert manifest["app_version"] == lookout.__version__
    assert manifest["created_at"]
    assert manifest["config"] == {
        "cameras": 1,
        "residents": 0,
        "pets": 0,
        "vehicles": 0,
        "zones": 0,
        "notification_targets": 1,
    }
    assert manifest["database"]["counts"]["camera_events"] == 1
    assert manifest["database"]["counts"]["household_members"] == 1
    assert manifest["media_references"]["event_media"]["present"] == 1
    assert manifest["media_references"]["event_media"]["missing"] == 0

    report = inspect_archive(archive)
    assert report.valid, report.issues
    assert report.archive_version == 1
    assert report.app_version == lookout.__version__
    assert report.files["database/lookout.db"]["size"] == len(members["database/lookout.db"])


def test_export_redacts_secrets_and_notification_destinations_by_default(
    tmp_path: Path,
) -> None:
    """TR-3 (AC3, SR1): raw credentials never appear in any archive member."""
    archive, _config, _config_path, _database = export_instance(tmp_path)
    members = read_members(archive)
    manifest = json.loads(members["manifest.json"])

    haystack = b"\n".join(members.values())
    for secret in (
        SECRET_API_KEY,
        SECRET_RING_TOKEN,
        SECRET_WYZE_PASSWORD,
        SECRET_DESTINATION,
    ):
        assert secret.encode("utf-8") not in haystack

    assert manifest["include_secrets"] is False
    assert "/api_key" in manifest["redacted_paths"]
    assert "/notification_targets/0/destination" in manifest["redacted_paths"]
    assert "/ring/refresh_token" in manifest["redacted_paths"]
    config = members["config.yaml"].decode("utf-8")
    assert "***REDACTED***" in config


def test_export_include_secrets_requires_opt_in_and_marks_manifest(tmp_path: Path) -> None:
    """TR-4 (AC3, SR2): include-secrets stores raw values and marks the manifest."""
    redacted, _config, _config_path, _database = export_instance(tmp_path)
    assert SECRET_API_KEY not in read_members(redacted)["config.yaml"].decode("utf-8")

    included = export_archive(
        config_path=tmp_path / "config.yaml",
        config=None,
        database_path=tmp_path / "data" / "lookout.db",
        data_dir=tmp_path / "data",
        output_path=tmp_path / "secrets.zip",
        include_secrets=True,
    )
    members = read_members(included)
    manifest = json.loads(members["manifest.json"])
    assert manifest["include_secrets"] is True
    assert manifest["redacted_paths"] == []
    assert SECRET_API_KEY in members["config.yaml"].decode("utf-8")


def test_export_snapshots_uncheckpointed_wal_events(tmp_path: Path) -> None:
    """TR-5 (AC1): committed WAL rows are captured without -wal/-shm members."""
    _config, _config_path, database = write_instance(tmp_path)
    connection = sqlite3.connect(database)
    captured = tmp_path / "captured.db"
    try:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute(
            "INSERT INTO camera_events (id, camera_id, timestamp, category, threat_level,"
            " summary, metrics_json, provenance_json, metadata_json, created_at)"
            " VALUES ('evt-wal', 'cam-1', '2026-12-13T02:00:00+00:00', 'unknown_visitor',"
            " 0, 'wal event', '{}', '[]', '{}', '2026-12-13T02:00:00+00:00')"
        )
        connection.commit()

        archive = export_archive(
            config_path=tmp_path / "config.yaml",
            config=None,
            database_path=database,
            data_dir=tmp_path / "data",
            output_path=tmp_path / "wal.zip",
        )
    finally:
        connection.close()

    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        assert not any(name.endswith(("-wal", "-shm")) for name in names)
        captured.write_bytes(bundle.read("database/lookout.db"))

    snapshot = sqlite3.connect(captured)
    try:
        count = snapshot.execute(
            "SELECT count(*) FROM camera_events WHERE id='evt-wal'"
        ).fetchone()[0]
    finally:
        snapshot.close()
    assert count == 1


def test_export_tolerates_malformed_url_shaped_free_text(tmp_path: Path) -> None:
    """Regression: an unparseable URL in free text cannot crash export.

    Redaction inspects every config string, so a malformed IPv6 URL used to raise
    ``ValueError`` out of ``export_archive`` (and surface as a CLI traceback).
    """
    archive, _config, _config_path, _database = export_instance(tmp_path, system_name="http://[bad")
    members = read_members(archive)
    manifest = json.loads(members["manifest.json"])
    config_text = members["config.yaml"].decode("utf-8")

    assert "http://[bad" in config_text
    assert "/system_name" not in manifest["redacted_paths"]
    assert SECRET_API_KEY not in config_text

    report = inspect_archive(archive)
    assert report.valid, report.issues


def test_export_archive_is_owner_only_and_written_under_backups(tmp_path: Path) -> None:
    """TR-6 (SR5): default output lives under backups/, is 0600, and never collides."""
    config, _config_path, database = write_instance(tmp_path)
    first = export_archive(
        config_path=tmp_path / "config.yaml",
        config=config,
        database_path=database,
        data_dir=tmp_path / "data",
    )
    second = export_archive(
        config_path=tmp_path / "config.yaml",
        config=config,
        database_path=database,
        data_dir=tmp_path / "data",
    )
    assert first.parent == tmp_path / "data" / "backups"
    assert first.name.startswith("lookout-backup-")
    assert stat.S_IMODE(first.stat().st_mode) == 0o600
    assert second != first


def test_export_forces_default_backups_directory_owner_only(tmp_path: Path) -> None:
    """SR5: a looser pre-existing backups/ directory is tightened to 0700."""
    config, _config_path, database = write_instance(tmp_path)
    backups = tmp_path / "data" / "backups"
    backups.mkdir(mode=0o755, parents=True, exist_ok=True)
    backups.chmod(0o750)

    export_archive(
        config_path=tmp_path / "config.yaml",
        config=config,
        database_path=database,
        data_dir=tmp_path / "data",
    )
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700


def test_export_rejects_output_paths_that_overwrite_live_state(tmp_path: Path) -> None:
    """path_conflict: config, database, and its sidecars are all off limits."""
    config, config_path, database = write_instance(tmp_path)
    conflicts = (
        config_path,
        database,
        database.with_name(database.name + "-wal"),
        database.with_name(database.name + "-shm"),
    )
    before_config = config_path.read_bytes()
    before_database = database.read_bytes()

    for output in conflicts:
        with pytest.raises(BackupError) as excinfo:
            export_archive(
                config_path=config_path,
                config=config,
                database_path=database,
                data_dir=tmp_path / "data",
                output_path=output,
            )
        assert excinfo.value.code == "path_conflict", output

    assert config_path.read_bytes() == before_config
    assert database.read_bytes() == before_database
