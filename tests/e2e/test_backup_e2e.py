"""E2E: Settings → Storage validates a real backup archive (#293)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from playwright.sync_api import Page, expect

from lookout.adapters.sqlite.schema import initialize_database
from lookout.backup import export_archive
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig

pytestmark = pytest.mark.e2e


def _build_archive(root: Path) -> Path:
    data = root / "data"
    (data / "events").mkdir(parents=True, exist_ok=True)
    config = LookoutConfig(
        system_name="E2E Backup",
        storage=StorageConfig(
            base_path=str(data),
            database_path=str(data / "lookout.db"),
        ),
        cameras=[CameraConfig(id="cam-e2e", name="E2E Cam", stream_url="rtsp://example.test/e2e")],
    )
    config_path = root / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=True), encoding="utf-8"
    )
    database = data / "lookout.db"
    connection = sqlite3.connect(database)
    try:
        initialize_database(connection)
        connection.execute(
            "INSERT INTO camera_events (id, camera_id, timestamp, category, threat_level,"
            " summary, metrics_json, provenance_json, metadata_json, created_at)"
            " VALUES ('evt-e2e', 'cam-e2e', '2026-12-13T04:00:00+00:00', 'unknown_visitor',"
            " 0, 'e2e event', '{}', '[]', '{}', '2026-12-13T04:00:00+00:00')"
        )
        connection.commit()
    finally:
        connection.close()
    return export_archive(
        config_path=config_path,
        config=config,
        database_path=database,
        data_dir=data,
        output_path=root / "backup.zip",
    )


def test_backup_validation_upload_reports_version_and_contents(
    page: Page, configured_server: dict[str, Any], tmp_path: Path
) -> None:
    """TR-24 (AC1): upload + Validate renders format, files, and database counts."""
    archive = _build_archive(tmp_path / "archive-source")
    base_url = configured_server["standalone_base_url"]

    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    expect(page.locator(".brand-logo")).to_be_visible(timeout=45000)
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="storage"]').click()

    expect(page.locator("#backup-download-btn")).to_be_visible()
    expect(page.locator("#backup-download-secrets-btn")).to_be_visible()
    expect(page.locator("#backup-inspect-btn")).to_be_visible()
    expect(page.locator("#backup-restore-hint")).to_contain_text("pre-restore backup")

    page.locator("#backup-file-input").set_input_files(str(archive))
    page.locator("#backup-inspect-btn").click()

    result = page.locator("#backup-inspect-result")
    expect(result).to_contain_text("Archive format: 1", timeout=20000)
    expect(result).to_contain_text("database/lookout.db")
    expect(result).to_contain_text("camera_events: 1")
    expect(result).to_contain_text("Issues: none")
