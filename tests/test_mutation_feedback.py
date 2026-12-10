"""Contract tests for the shared mutation feedback surfaces (issue #203)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
STATIC = ROOT / "src/lookout/adapters/web/static"

APP = JS_DIR / "app.js"
TIMELINE = JS_DIR / "components" / "timeline.js"
LIVE_GRID = JS_DIR / "components" / "live-grid.js"
SETTINGS_MODAL = JS_DIR / "components" / "settings-modal.js"
TOAST = JS_DIR / "components" / "toast.js"
MUTATION = JS_DIR / "utils" / "mutation.js"
INDEX = STATIC / "index.html"


def _method(src: str, name: str) -> str:
    match = re.search(
        rf"(?ms)^  (?:async )?{re.escape(name)}\([^)]*\)\s*\{{.*?(?=^  \}})",
        src,
    )
    assert match, f"missing method: {name}"
    return match.group(0)


def test_mutation_feedback_dom_harness_executes() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/mutation_feedback_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS: mutation feedback DOM harness" in result.stdout


def test_timeline_performs_no_requests_and_forwards_events() -> None:
    timeline = TIMELINE.read_text(encoding="utf-8")
    live_grid = LIVE_GRID.read_text(encoding="utf-8")

    assert "fetch(" not in timeline
    assert "apiFetch(" not in timeline
    assert "this.onToggleBookmark(" in timeline
    assert "this.onDeleteEvent(" in timeline

    assert "setLoadError(" in live_grid
    assert "list-error-retry" in live_grid


def test_settings_modal_uses_runner_confirmation_and_per_card_status() -> None:
    settings = SETTINGS_MODAL.read_text(encoding="utf-8")
    app_js = APP.read_text(encoding="utf-8")
    index = INDEX.read_text(encoding="utf-8")

    entities = _method(settings, "loadEntities")
    assert "confirmDestructive(" in entities
    assert "runMutation(" in entities

    notifications = _method(settings, "loadCameraNotifications")
    assert ".cam-notif-status" in notifications
    assert "runMutation(" in notifications
    assert "this.feedbackEl" not in notifications
    assert 'class="cam-notif-status"' in index

    save = _method(app_js, "saveCameraSettings")
    close_index = save.index("closeCameraSettings()")
    assert save.index("cs-save-error") < close_index
    assert "if (!result.ok)" in save
    assert save.index("if (!result.ok)") < close_index


def test_status_surfaces_are_mounted_and_announced() -> None:
    index = INDEX.read_text(encoding="utf-8")
    toast = TOAST.read_text(encoding="utf-8")
    mutation = MUTATION.read_text(encoding="utf-8")

    assert 'id="connection-state-pill"' in index
    assert 'id="cs-save-error"' in index
    assert 'id="confirm-layer"' in index

    save_error_tag = index[index.index('id="cs-save-error"') :][:120]
    assert 'role="alert"' in save_error_tag

    pill_tag = index[index.index('id="connection-state-pill"') :][:160]
    assert 'aria-live="polite"' in pill_tag

    assert "capture-toast-error" in toast
    assert "capture-toast-action" in toast
    assert "readErrorDetail" in mutation
    assert 'from "./api.js"' in mutation


def test_reset_keeps_typed_and_native_confirmation() -> None:
    settings = SETTINGS_MODAL.read_text(encoding="utf-8")
    assert 'input.value !== "RESET"' in settings
    assert 'window.confirm("This action cannot be undone. Proceed?")' in settings


def test_mutation_handlers_do_not_use_raw_mutating_fetch() -> None:
    app_js = APP.read_text(encoding="utf-8")
    settings = SETTINGS_MODAL.read_text(encoding="utf-8")
    timeline = TIMELINE.read_text(encoding="utf-8")
    raw_write = re.compile(r'fetch\([^;]*?method: "(POST|PUT|PATCH|DELETE)"', re.S)

    assert "fetch(" not in timeline
    assert "apiFetch(" not in timeline
    assert raw_write.findall(app_js) == []
    assert raw_write.findall(settings) == []
    assert 'console.error("Failed to delete event:"' not in app_js
    assert 'console.warn("Camera settings save failed:"' not in app_js
    assert "runMutation(" in app_js
    assert "apiFetch(" in app_js
    assert "eventActions.requestDelete" in app_js
