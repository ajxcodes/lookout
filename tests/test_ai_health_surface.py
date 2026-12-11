"""Viewer AI health surface: assets declare the banner and the DOM harness passes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"


def test_viewer_assets_declare_degraded_banner() -> None:
    """TR-16: the banner, its AI settings deep link, and the poll exist."""
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")
    app_js = (_JS_DIR / "app.js").read_text(encoding="utf-8")
    viewer_css = (_STATIC / "css/viewer.css").read_text(encoding="utf-8")

    assert 'id="ai-degraded-banner"' in index_html
    assert "AI degraded" in index_html
    assert "section=ai" in index_html
    assert "api/health" in app_js
    assert ".ai-degraded-banner" in viewer_css
    assert ".cam-health" in viewer_css


def test_ai_health_dom_harness_covers_banner_switcher_and_chip(tmp_path: Path) -> None:
    """TR-17: the DOM harness drives the banner, switcher dots, and chip."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the AI health DOM surface test")
    harness = Path(__file__).parent / "js" / "ai_health_surface_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "OK banner recovery hidden" in proc.stdout
