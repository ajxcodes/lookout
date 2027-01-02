"""TR-18 through TR-20: settings UI contracts and the Node DOM harness."""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src" / "lookout" / "adapters" / "web" / "static"
INDEX = STATIC / "index.html"
SETTINGS_JS = STATIC / "js" / "components" / "settings-modal.js"
APP_JS = STATIC / "js" / "app.js"
CAMERA_SETTINGS_JS = STATIC / "js" / "utils" / "camera-settings.js"
HARNESS = REPO_ROOT / "tests" / "js" / "zone_editor_dom_check.mjs"


def test_settings_ui_exposes_quiet_hours_categories_and_zone_editor_contracts() -> None:
    """TR-18: Settings HTML/JS exposes new controls and imports."""
    html = INDEX.read_text(encoding="utf-8")
    settings_js = SETTINGS_JS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    camera_settings = CAMERA_SETTINGS_JS.read_text(encoding="utf-8")

    for element_id in (
        "notification-quiet-windows",
        "notification-timezone-status",
        "notification-quiet-add-window",
        "cs-cam-notification-categories",
        "cs-cam-ignored-categories",
        "cs-cam-ignore-stationary-vehicles",
        "cs-cam-quiet-windows",
        "cs-cam-quiet-timezone",
        "cs-zone-editor",
    ):
        assert f'id="{element_id}"' in html

    assert "quiet-hours.js" in settings_js
    assert "api/settings/notification-controls" in settings_js
    assert "ZoneEditor" in app_js
    assert "quiet-hours.js" in app_js
    for key in (
        "notification_categories",
        "ignored_categories",
        "ignore_stationary_vehicles",
        "quiet_hours",
        "quiet_hours_timezone",
    ):
        assert key in camera_settings
    assert html.count("?v=") == 3


def test_zone_editor_dom_harness_executes() -> None:
    """TR-19: the headless Node harness proves zone editor CRUD and helpers."""
    result = subprocess.run(
        ["node", str(HARNESS), str(STATIC / "js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "PASS:" in result.stdout


def test_quiet_hours_ui_round_trips_multiple_windows_and_days() -> None:
    """TR-20: the Node harness exercises quiet-hours render/collect round trips."""
    result = subprocess.run(
        ["node", str(HARNESS), str(STATIC / "js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "PASS: quiet-hours round trip" in result.stdout
