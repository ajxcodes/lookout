"""TR-17/TR-18: backup CLI export, inspect, dry-run, and named rejections."""

from __future__ import annotations

from pathlib import Path

from backup_helpers import (
    corrupt_member_deflate,
    export_instance,
    mark_members_encrypted,
    rewrite_archive,
)

from lookout.backup import main


def test_cli_reports_unreadable_members_without_traceback(tmp_path: Path, capsys: object) -> None:
    """Regression: encrypted/corrupt members are named, never an uncaught traceback."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    target = tmp_path / "clean"
    target_args = [
        "--config",
        str(target / "config.yaml"),
        "--data-dir",
        str(target / "data"),
        "--database",
        str(target / "data" / "lookout.db"),
    ]
    encrypted_config = mark_members_encrypted(
        archive, tmp_path / "encrypted-config.zip", ("config.yaml",)
    )
    encrypted_manifest = mark_members_encrypted(
        archive, tmp_path / "encrypted-manifest.zip", ("manifest.json",)
    )
    corrupt = corrupt_member_deflate(archive, tmp_path / "corrupt-deflate.zip", "config.yaml")

    assert main(["inspect", str(encrypted_config)]) != 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "unsafe_archive_path" in printed.err
    assert "Traceback" not in printed.err

    for candidate in (encrypted_manifest, corrupt):
        assert main(["inspect", str(candidate)]) != 0
        printed = capsys.readouterr()  # type: ignore[attr-defined]
        assert "archive_unreadable" in printed.err
        assert "Traceback" not in printed.err

        assert main(["restore", str(candidate), *target_args]) != 0
        printed = capsys.readouterr()  # type: ignore[attr-defined]
        assert "archive_unreadable" in printed.err
        assert "Traceback" not in printed.err
        assert not (target / "config.yaml").exists()
        assert not (target / "data" / "lookout.db").exists()


def test_cli_export_inspect_and_dry_run_restore_are_runnable(
    tmp_path: Path, capsys: object
) -> None:
    """TR-17 (AC1): all three CLI actions print their contract and write safely."""
    source = tmp_path / "source"
    archive, _config, config_path, _database = export_instance(source)
    export_output = archive.parent / "cli-export.zip"

    assert (
        main(
            [
                "export",
                "--config",
                str(config_path),
                "--out",
                str(export_output),
            ]
        )
        == 0
    )
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Backup written:" in printed.out
    assert "Archive format: 1" in printed.out
    assert "Secrets: redacted" in printed.out

    assert main(["inspect", str(export_output)]) == 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Archive format: 1" in printed.out
    assert "Contents:" in printed.out
    assert "database/lookout.db" in printed.out
    assert "camera_events: 1" in printed.out

    target = tmp_path / "clean"
    assert (
        main(
            [
                "restore",
                str(export_output),
                "--config",
                str(target / "config.yaml"),
                "--data-dir",
                str(target / "data"),
                "--database",
                str(target / "data" / "lookout.db"),
                "--dry-run",
            ]
        )
        == 0
    )
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Dry run" in printed.out
    assert "database/lookout.db" in printed.out
    assert not (target / "config.yaml").exists()
    assert not (target / "data" / "lookout.db").exists()


def test_cli_reports_named_rejection_and_nonzero_exit(tmp_path: Path, capsys: object) -> None:
    """TR-18 (AC2, AC3): future versions and unconfirmed secrets are named."""
    source = tmp_path / "source"
    archive, _config, _config_path, _database = export_instance(source)
    future = rewrite_archive(
        archive,
        tmp_path / "future.zip",
        manifest_update=lambda manifest: manifest.update({"app_version": "9.9.9"}),
    )
    target = tmp_path / "clean"
    target_args = [
        "--config",
        str(target / "config.yaml"),
        "--data-dir",
        str(target / "data"),
        "--database",
        str(target / "data" / "lookout.db"),
    ]
    assert main(["restore", str(future), *target_args]) != 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "version_unsupported" in printed.err

    secrets_archive, _config, _config_path, _database = export_instance(
        tmp_path / "secrets-source", include_secrets=True
    )
    assert main(["restore", str(secrets_archive), *target_args]) != 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "secrets_not_confirmed" in printed.err
    assert not (target / "config.yaml").exists()


def test_cli_inspect_exits_nonzero_when_validation_reports_issues(
    tmp_path: Path, capsys: object
) -> None:
    """A readable but invalid archive still lists contents and fails the command."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    future = rewrite_archive(
        archive,
        tmp_path / "future.zip",
        manifest_update=lambda manifest: manifest.update({"app_version": "9.9.9"}),
    )

    assert main(["inspect", str(future)]) != 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Archive format: 1" in printed.out
    assert "Contents:" in printed.out
    assert "version_unsupported" in printed.err
    assert "version_unsupported" not in printed.out


def test_cli_dry_run_reports_each_issue_once(tmp_path: Path, capsys: object) -> None:
    """Dry-run prints the issue summary once rather than twice."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    future = rewrite_archive(
        archive,
        tmp_path / "future.zip",
        manifest_update=lambda manifest: manifest.update({"app_version": "9.9.9"}),
    )
    target = tmp_path / "clean"
    target_args = [
        "--config",
        str(target / "config.yaml"),
        "--data-dir",
        str(target / "data"),
        "--database",
        str(target / "data" / "lookout.db"),
    ]

    assert main(["restore", str(future), *target_args, "--dry-run"]) != 0
    printed = capsys.readouterr()  # type: ignore[attr-defined]
    assert "Dry run" in printed.out
    assert "Issues:" in printed.out
    assert printed.out.count("version_unsupported") == 0
    assert printed.err.count("version_unsupported") == 1
