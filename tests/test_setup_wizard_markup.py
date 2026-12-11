"""Markup and HTTP-serving contracts for the setup wizard shell (#207)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
SETUP_HTML = STATIC / "setup.html"
SETUP_JS = STATIC / "js/setup-wizard.js"
PACKAGE_VERSION = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))["version"]


def _setup_html() -> str:
    return SETUP_HTML.read_text(encoding="utf-8")


def test_setup_page_exposes_main_landmark_and_versioned_assets() -> None:
    """TR-9: one main landmark, two versioned assets, no inline grid columns."""
    html = _setup_html()

    assert html.count("<main") == 1
    assert 'id="setup-main"' in html

    assert f'static/css/setup.css?v={PACKAGE_VERSION}"' in html
    assert f'static/js/setup-wizard.js?v={PACKAGE_VERSION}"' in html
    assert html.count("?v=") == 2
    assert "grid-template-columns" not in html


def test_stepper_markup_is_operable_and_announces_the_current_step() -> None:
    """TR-10: five step buttons, one aria-current, and a polite live region."""
    html = _setup_html()
    script = SETUP_JS.read_text(encoding="utf-8")

    buttons = re.findall(r"<button\b[^>]*class=\"step-indicator[^\"]*\"[^>]*>", html)
    assert len(buttons) == 5
    steps = [re.search(r'data-step="(\d+)"', button) for button in buttons]
    assert [int(match.group(1)) for match in steps if match] == [1, 2, 3, 4, 5]

    current = [button for button in buttons if 'aria-current="step"' in button]
    assert len(current) == 1
    assert 'data-step="1"' in current[0]

    announcement = re.search(r'<p[^>]*id="step-announcement"[^>]*>', html)
    assert announcement is not None
    assert 'role="status"' in announcement.group(0)
    assert 'aria-live="polite"' in announcement.group(0)

    assert "goToStep" in script
    assert 'setAttribute("aria-current", "step")' in script
    assert 'removeAttribute("aria-current")' in script


def test_setup_form_controls_have_associated_inline_error_regions() -> None:
    """TR-11: each validated control references a live alert region."""
    html = _setup_html()

    for control_id in ("cam-id", "cam-url", "resident-name", "notif-dest"):
        control = re.search(rf'<input\b[^>]*id="{control_id}"[^>]*aria-describedby="([^"]+)"', html)
        assert control is not None, control_id
        region_id = control.group(1)
        region = re.search(rf'<p\b[^>]*id="{region_id}"[^>]*>', html)
        assert region is not None, region_id
        assert 'role="alert"' in region.group(0)
        assert "field-error" in region.group(0)

    dropzone = re.search(r'<div\b[^>]*id="setup-face-dropzone"[^>]*>', html)
    assert dropzone is not None
    assert 'role="button"' in dropzone.group(0)
    assert 'tabindex="0"' in dropzone.group(0)

    status = re.search(r'<p\b[^>]*id="face-upload-status"[^>]*>', html)
    assert status is not None
    assert 'role="status"' in status.group(0)
    assert 'aria-live="polite"' in status.group(0)


def test_setup_page_is_served_with_no_cache_revalidation(tmp_path: Path) -> None:
    """TR-12: the served document revalidates and links versioned assets."""
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "missing-config.yaml",
    )
    response = TestClient(app).get("/setup")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, must-revalidate"
    body = response.text
    assert f"static/css/setup.css?v={PACKAGE_VERSION}" in body
    assert f"static/js/setup-wizard.js?v={PACKAGE_VERSION}" in body


def test_notification_step_defaults_to_supported_ntfy_target() -> None:
    """TR-22: the wizard seeds no hardcoded webhook and defaults to ntfy."""
    html = _setup_html()
    script = SETUP_JS.read_text(encoding="utf-8")

    assert "http://localhost:8080/webhook" not in html
    assert 'value="ntfy"' in html
    assert 'target_type: "webhook"' not in script
