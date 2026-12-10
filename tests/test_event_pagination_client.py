"""Viewer pagination transport contract plus the DOM harness wrapper (issue #197)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"


def _app_js() -> str:
    return (JS_DIR / "app.js").read_text(encoding="utf-8")


# TR-13
def test_viewer_appends_with_cursor_and_refreshes_aggregates() -> None:
    app_js = _app_js()

    fetch_body = app_js[app_js.index("async fetchEvents() {") : app_js.index("connectSse() {")]
    assert "EVENTS_PAGE_LIMIT" in app_js
    assert 'params.append("limit"' in fetch_body
    assert 'params.append("cursor"' in fetch_body
    assert "this.timeline.appendEvents(" in fetch_body
    assert "this.timeline.setHasMore(" in fetch_body
    assert "resolveUrl(`/api/events/camera-counts?${params.toString()}`)" in app_js
    assert "resolveUrl(`/api/events/histogram?${params.toString()}`)" in app_js

    # Badges must come from the server, not from the loaded rows.
    assert "this.events.forEach((e) => {" not in app_js


# TR-14
def test_pagination_dom_harness_passes() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/event_pagination_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout
