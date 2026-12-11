"""TR-8/TR-9: event-search DOM harness and viewer transport contract."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"


def _app_js() -> str:
    return (JS_DIR / "app.js").read_text(encoding="utf-8")


def _slice(source: str, start: str, end: str) -> str:
    return source[source.index(start) : source.index(end)]


# TR-8
def test_event_search_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/event_search_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-9
def test_viewer_transport_sends_advanced_filters_to_every_surface() -> None:
    app_js = _app_js()

    filter_builder = _slice(
        app_js, "_eventFilterParams(params, { includeDates", "async fetchEvents() {"
    )
    for parameter in ("query", "start_time", "end_time", "min_threat", "zone_id", "entity"):
        assert f'params.append("{parameter}"' in filter_builder, parameter

    page_body = _slice(
        app_js, "async _loadEventsPage({ append = false } = {}) {", "async loadNextEventsPage() {"
    )
    assert 'params.append("filter", this.activeCategory || "all")' in page_body

    counts_body = _slice(app_js, "async fetchFilterCounts() {", "async fetchCameraCounts() {")
    assert "_eventScopeParams()" in counts_body
    assert 'params.append("filter"' not in counts_body

    stream_body = _slice(app_js, "connectSse() {", "this.sseEventSource.onopen = () => {")
    assert "this._eventFilterParams(params, {" in stream_body
    assert "this.sseScopeKey = scopeKey;" in stream_body
    assert stream_body.index("this._eventFilterParams(params, {") < stream_body.index(
        "this.sseScopeKey = scopeKey;"
    )
