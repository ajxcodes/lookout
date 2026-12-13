"""Storage/recordings UI contracts and headless harnesses (#291)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
SETTINGS_JS = JS_DIR / "components" / "settings-modal.js"
RECORDINGS_JS = JS_DIR / "components" / "recordings-browser.js"
VIEWER_CSS = STATIC / "css" / "viewer.css"
HARNESSES = {
    "recordings": Path(__file__).parents[0] / "js" / "recordings_delete_dom_check.mjs",
    "storage": Path(__file__).parents[0] / "js" / "storage_usage_dom_check.mjs",
}


def test_storage_panel_exposes_usage_forecast_and_override_controls() -> None:
    """SS-20: the Storage panel contains the usage table, forecast, and editor."""
    html = INDEX.read_text(encoding="utf-8")
    for element_id in (
        "storage-camera-usage",
        "storage-forecast",
        "storage-override-camera",
        "storage-override-continuous-days",
        "storage-override-export-hours",
        "storage-override-max-gb",
        "storage-override-max-segments",
        "storage-override-max-exports",
        "storage-override-max-event-clips",
        "save-camera-retention-btn",
        "camera-retention-feedback",
    ):
        assert f'id="{element_id}"' in html
    for label in (
        "Per-Camera Usage",
        "Continuous",
        "Exports",
        "Event clips",
        "Max segments",
        "Max event clips",
    ):
        assert label in html
    source = SETTINGS_JS.read_text(encoding="utf-8")
    assert "renderCameraUsage" in source
    assert "saveCameraRetention" in source
    assert "formatRetentionForecast" in source


def test_recordings_delete_controls_are_labelled_and_announce_progress() -> None:
    """SS-21: the browser has preview/confirm/mode controls and announced progress."""
    source = RECORDINGS_JS.read_text(encoding="utf-8")
    for control_id in (
        "recordings-delete-start",
        "recordings-delete-end",
        "recordings-delete-include-exports",
        "recordings-delete-mode",
        "recordings-delete-preview-btn",
        "recordings-delete-confirm-btn",
        "recordings-delete-status",
    ):
        assert control_id in source
    for copy in (
        "aria-live",
        "Deleting",
        "Event clips",
        "Move to trash",
        "recordings-delete-summary",
        "Couldn't preview delete",
    ):
        assert copy in source


def test_new_storage_and_delete_classes_have_reachable_css_rules() -> None:
    """SS-22: every new class has a rule and phone controls get 44px targets."""
    css = VIEWER_CSS.read_text(encoding="utf-8")
    for class_name in (
        "storage-camera-table",
        "storage-camera-row",
        "storage-usage-badge",
        "storage-forecast",
        "recordings-delete",
        "recordings-delete-fields",
        "recordings-delete-status",
        "recordings-delete-summary",
    ):
        assert f".{class_name}" in css
    phone_block = css[css.rfind("@media (max-width: 640px)") :]
    assert "min-width: 44px" in phone_block
    assert "min-height: 44px" in phone_block


def _run(harness: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the storage/delete DOM harnesses")
    return subprocess.run(
        [node, str(harness), str(JS_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_recordings_delete_dom_harness_executes() -> None:
    """SS-23: the delete harness proves preview, digest POST, progress, and result."""
    proc = _run(HARNESSES["recordings"])
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    assert "event-clip protection" in proc.stdout


def test_storage_usage_dom_harness_executes() -> None:
    """SS-24: the storage harness proves rows, forecast, badges, and null overrides."""
    proc = _run(HARNESSES["storage"])
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    assert "explicit null overrides" in proc.stdout
