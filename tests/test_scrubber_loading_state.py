"""TR-5…TR-9: scrubber loading state, error handling, and skeleton styles (#237)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
CSS = STATIC / "css" / "viewer.css"
SCRUBBER = JS_DIR / "components" / "scrubber.js"
APP = JS_DIR / "app.js"
HARNESS = REPO_ROOT / "tests" / "js" / "scrubber_loading_dom_check.mjs"


def _run_harness(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the scrubber loading DOM test")
    return subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )


def _harness_result(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return json.loads(line[len("RESULT=") :])
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


def _method(source: str, signature: str) -> str:
    match = re.search(
        rf"(?ms)^  (?:async )?{re.escape(signature)}.*?(?=^  \}})",
        source,
    )
    assert match, f"missing method: {signature}"
    return match.group(0)


def test_scrubber_loading_dom_harness_passes(tmp_path: Path) -> None:
    """TR-5 (AC2): the real scrubber passes the loading-state harness."""
    proc = _run_harness(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout


def test_loading_dom_never_renders_zero_and_recovers(tmp_path: Path) -> None:
    """TR-6 (AC2): no false zero, error/empty labels, honest empty response."""
    rendered = _harness_result(_run_harness(tmp_path))

    assert rendered["fresh"]["empty"] is True
    assert rendered["fresh"]["hasZero"] is False

    loading = rendered["loading"]
    assert "Loading events…" in loading["label"]
    assert loading["hasZero"] is False
    assert loading["role"] == "progressbar"
    assert loading["disabled"] == "true"
    assert loading["busy"] == "true"
    assert loading["hasSliderNow"] is None
    assert loading["hasSliderMax"] is None
    assert loading["segments"] == 48

    count = rendered["count"]
    assert "10 of 620 events" in count["label"]
    assert count["busy"] is None

    error = rendered["error"]
    assert "Events unavailable" in error["label"]
    assert error["hasZero"] is False
    assert error["role"] == "progressbar"
    assert error["disabled"] == "true"

    assert "No cameras selected" in rendered["empty"]["label"]
    assert rendered["empty"]["hasZero"] is False

    assert "0 events" in rendered["honestZero"]["label"]
    assert rendered["honestZero"]["busy"] is None


def test_app_scrubber_loading_lifecycle() -> None:
    """TR-7 (AC2): app starts, settles, errors, and clears the loading flag."""
    app = APP.read_text(encoding="utf-8")

    fetch_body = _method(app, "fetchEvents()")
    assert "this.scrubber?.setLoading(true)" in fetch_body
    assert "this._eventsLoadSettled = false;" in fetch_body
    assert "this._eventsLoadFailed = false;" in fetch_body
    assert "this._eventsInFlight = { key: scopeKey, promise };" in fetch_body
    assert "return this._eventsInFlight.promise;" in fetch_body

    load_body = _method(app, "_loadEventsPage({ append = false } = {})")
    assert "this._eventsLoadSettled = true;" in load_body
    assert 'this.scrubber?.setError("Events unavailable")' in load_body
    assert load_body.count("this._eventsLoadFailed = true;") == 2

    sync_body = _method(app, "_syncScrubber()")
    assert 'this.scrubber.setEmpty("No cameras selected")' in sync_body
    assert "if (this._eventsInFlight && !this._eventsLoadSettled) return;" in sync_body
    assert "if (this._eventsLoadFailed) return;" in sync_body
    assert "this.scrubber.clearLoading();" in sync_body
    assert sync_body.index("if (this._eventsLoadFailed) return;") < sync_body.index(
        "this.scrubber.clearLoading();"
    )
    assert sync_body.index("this.scrubber.clearLoading();") < sync_body.index(
        "this.scrubber.setEvents("
    )


def test_scrubber_source_keeps_loading_label_and_guard() -> None:
    """TR-8 (AC2): the state machine derives loading from both flags."""
    source = SCRUBBER.read_text(encoding="utf-8")

    assert "Loading events…" in source

    coverage_body = _method(source, "setCoverage(coverage)")
    assert "if (next === this.coverage) return;" in coverage_body

    render_body = _method(source, "render()")
    assert "const isLoading = this.loading || !this.hasLoaded;" in render_body
    assert render_body.index("if (isLoading)") < render_body.index(
        "`${loaded} of ${total.toLocaleString()} events`"
    )

    events_body = _method(source, "setEvents(events, opts = {})")
    assert "this.hasLoaded = true;" in events_body


def test_scrubber_skeleton_css() -> None:
    """TR-9 (AC2): the pending track is a shimmering skeleton."""
    css = CSS.read_text(encoding="utf-8")

    assert '.scrubber-track-container[aria-busy="true"]' in css
    assert "scrubber-shimmer" in css
    assert "background-size: 200% 100%" in css
