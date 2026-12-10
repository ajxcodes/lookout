"""TR-10/TR-12: persisted System/Light/Dark theme preference."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
APP = JS_DIR / "app.js"
MODAL = JS_DIR / "components/settings-modal.js"
TOKENS = STATIC / "css" / "tokens.css"
HARNESS = REPO_ROOT / "tests" / "js" / "theme_preference_dom_check.mjs"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the theme preference DOM test")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            return json.loads(line[len("DOM_RESULT=") :])
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


def test_theme_preference_persists_and_system_clears_attribute(tmp_path: Path) -> None:
    """TR-10 (AC7): dark persists and sets data-theme; system removes it."""
    rendered = _run_harness(tmp_path)

    assert rendered["storageKey"] == "lookout_theme"
    assert rendered["afterDark"] == {"stored": "dark", "attr": "dark"}
    assert rendered["afterSystem"] == {"stored": "system", "attr": None}
    assert rendered["invalid"] == "system"
    assert rendered["throwingRead"] == "system"
    assert rendered["throwingApplied"] == "light"
    assert rendered["throwingAttr"] == "light"
    assert rendered["initialized"] == "light"
    assert rendered["initAttr"] == "light"
    assert rendered["missingRoot"] == "dark"


def test_viewer_wires_theme_before_render_and_keeps_system_media_query() -> None:
    """TR-12 (AC7): app initializes the theme, settings exposes the control."""
    app = APP.read_text(encoding="utf-8")
    modal = MODAL.read_text(encoding="utf-8")
    tokens = TOKENS.read_text(encoding="utf-8")

    assert 'import { initTheme } from "./utils/theme.js";' in app
    init_app = app[app.index("function initApp() {") :]
    assert init_app.index("initTheme()") < init_app.index("new LookoutApp()")

    assert 'this.modal.querySelector("#setting-theme-mode")' in modal
    assert "setThemePreference(" in modal

    assert "@media (prefers-color-scheme: dark)" in tokens
    assert ':root[data-theme="light"]' in tokens
    assert ':root[data-theme="dark"]' in tokens
