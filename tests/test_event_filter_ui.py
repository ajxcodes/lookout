"""Viewer filter UI contract: real-module DOM harness plus transport assertions."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"


def _app_js() -> str:
    return (JS_DIR / "app.js").read_text(encoding="utf-8")


def test_chip_dom_harness_matches_taxonomy_counts_and_empty_state() -> None:
    """TR-13: the real filters/timeline modules render taxonomy, counts, and empty copy."""
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/event_filter_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


def test_viewer_transport_uses_filter_and_counts() -> None:
    """TR-14: the viewer sends filter/limit, fetches counts, and reopens the stream."""
    app_js = _app_js()

    fetch_body = app_js[app_js.index("async fetchEvents() {") : app_js.index("connectSse() {")]
    assert 'params.append("filter"' in fetch_body
    assert 'params.append("category"' not in fetch_body
    assert 'params.append("limit"' in fetch_body
    assert "this.fetchFilterCounts()" in fetch_body

    counts_body = app_js[
        app_js.index("async fetchFilterCounts() {") : app_js.index("connectSse() {")
    ]
    assert "resolveUrl(`/api/events/counts?${params.toString()}`)" in counts_body
    assert "this.categoryFilter.setCounts(" in counts_body

    stream_literal = '`${resolveUrl("/api/events/stream")}?${params.toString()}`'
    assert stream_literal in app_js
    assert 'params.append("filter", this.activeCategory || "all")' in app_js

    handler_start = app_js.index("onFilterChange: (catId) => {")
    handler = app_js[handler_start : app_js.index("},", handler_start)]
    assert "this.activeCategory = catId;" in handler
    assert "this.connectSse();" in handler
    assert handler.index("this.connectSse();") < handler.index("this.fetchEvents();")

    assert "this.timeline.setFilterContext(" in app_js
    assert "this.categoryFilter.getActiveLabel()" in app_js
