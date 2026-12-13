"""TR-23: Storage panel backup controls and settings-modal wiring."""

from __future__ import annotations

from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
INDEX = STATIC / "index.html"
SETTINGS_JS = STATIC / "js" / "components" / "settings-modal.js"

BACKUP_IDS = (
    "backup-download-btn",
    "backup-download-secrets-btn",
    "backup-file-input",
    "backup-inspect-btn",
    "backup-inspect-result",
    "backup-restore-hint",
)


def _storage_panel(html: str) -> str:
    start = html.index('data-settings-panel="storage"')
    end = html.index("</section>", start)
    return html[start:end]


def test_storage_panel_exposes_backup_download_and_validation_controls() -> None:
    """TR-23 (AC1, AC3): all six controls live inside the existing Storage panel."""
    html = INDEX.read_text(encoding="utf-8")
    panel = _storage_panel(html)
    for element_id in BACKUP_IDS:
        assert f'id="{element_id}"' in panel, element_id
    assert "Backup &amp; restore" in panel
    assert "Download with secrets" in panel

    source = SETTINGS_JS.read_text(encoding="utf-8")
    for literal in (
        "api/system/backup/export",
        "api/system/backup/inspect",
        "downloadBackup",
        "inspectBackup",
        "INCLUDE-SECRETS",
        "archive_version",
        "app_version",
        "files",
        "backup-inspect-result",
    ):
        assert literal in source, literal
