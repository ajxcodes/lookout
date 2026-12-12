"""TR-14: the Settings UI exposes notification target and control surfaces."""

from __future__ import annotations

from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
INDEX = STATIC / "index.html"
SETTINGS_JS = STATIC / "js/components/settings-modal.js"


def test_settings_ui_exposes_target_editor_controls_and_test_button() -> None:
    """TR-14 (AC1–AC4): the Notifications tab renders targets, controls, and a test button."""
    html = INDEX.read_text(encoding="utf-8")
    settings_js = SETTINGS_JS.read_text(encoding="utf-8")

    assert 'id="section-notifications"' in html
    assert 'id="notification-targets-list"' in html
    assert 'id="notification-controls-form"' in html
    assert "data-notification-event-type" in html
    assert "Last delivery" in html

    assert "api/settings/notification-targets" in settings_js
    assert "api/settings/notification-controls" in settings_js
    assert "/test" in settings_js
    assert "loadNotificationTargets" in settings_js
    assert "testNotificationTarget" in settings_js
