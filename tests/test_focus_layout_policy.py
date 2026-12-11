"""Deterministic guards for the #199 focus-view layout policy.

Two halves:

* the node harness drives the pure ``utils/focus-layout.js`` module with an
  injected clock and reports one ``RESULT=`` JSON line (latch + matrix);
* source-level assertions pin the containment, out-of-flow drawer, clean-view
  and re-fit contracts in the real viewer assets.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import test_presentation_boundary as presentation_boundary

ROOT = Path(__file__).parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
STATIC = ROOT / "src/lookout/adapters/web/static"
HARNESS = ROOT / "tests/js/focus_layout_check.mjs"

APP_JS = JS_DIR / "app.js"
EVENT_PLAYER_JS = JS_DIR / "components/event-player.js"
INDEX_HTML = STATIC / "index.html"
VIEWER_CSS = STATIC / "css/viewer.css"

ACOUSTIC_PRESENTATION_MATRIX = [
    {
        "input": {"mode": "below", "userOverridden": False, "audible": False},
        "output": {"mode": "below", "collapsed": True, "reason": "silence"},
    },
    {
        "input": {"mode": "below", "userOverridden": False, "audible": True},
        "output": {"mode": "below", "collapsed": False, "reason": "signal"},
    },
    {
        "input": {"mode": "overlay", "userOverridden": True, "audible": False},
        "output": {"mode": "overlay", "collapsed": False, "reason": "user"},
    },
    {
        "input": {"mode": "below", "userOverridden": True, "audible": False},
        "output": {"mode": "below", "collapsed": False, "reason": "user"},
    },
    {
        "input": {"mode": "hidden", "userOverridden": False, "audible": True},
        "output": {"mode": "hidden", "collapsed": True, "reason": "mode"},
    },
    {
        "input": {"mode": "hidden", "userOverridden": True, "audible": True},
        "output": {"mode": "hidden", "collapsed": True, "reason": "mode"},
    },
    {
        "input": {"mode": "bogus", "userOverridden": False, "audible": True},
        "output": {"mode": "below", "collapsed": False, "reason": "signal"},
    },
]


@pytest.fixture(scope="module")
def harness_result() -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the focus layout policy harness")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return json.loads(line[len("RESULT=") :])
    raise AssertionError(f"harness produced no RESULT line: {proc.stdout} {proc.stderr}")


def _css() -> str:
    return VIEWER_CSS.read_text(encoding="utf-8")


def _rule_body(css: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert match is not None, f"missing CSS rule: {selector}"
    return match.group(1)


def _media_block(css: str, max_width: int) -> str:
    blocks = re.findall(rf"(?ms)@media \(max-width: {max_width}px\) \{{(.*?)(?=\n\}})", css)
    assert blocks, f"missing @media (max-width: {max_width}px) block"
    return "\n".join(blocks)


def _fn_body(source: str, name: str) -> str:
    match = re.search(rf"(?m)^  {re.escape(name)}\([^)]*\)\s*\{{", source)
    assert match is not None, f"missing method {name}"
    brace = match.end() - 1
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace : index + 1]
    raise AssertionError(f"unterminated function {name}")


# --- Pure policy (node harness) ---------------------------------------------


def test_silence_latch_hysteresis_is_immediate_attack_and_delayed_release(
    harness_result: dict[str, Any],
) -> None:
    assert harness_result["floorDb"] == -55
    assert harness_result["silenceMs"] == 1200

    latch = harness_result["latch"]
    assert latch["attack"] == "audible"
    assert latch["quietAt10"] == "audible"
    assert latch["heldAt1209"] == "audible"
    assert latch["releasedAt1210"] == "silent"
    assert latch["resumedAt1300"] == "audible"
    assert harness_result["afterReset"] == "silent"

    # Repeated identical observations are idempotent and never restart the
    # release window.
    assert harness_result["idempotent"] == {
        "firstQuiet": "audible",
        "repeatQuiet": "audible",
        "stillHeld": "audible",
        "released": "silent",
    }


def test_acoustic_presentation_prefers_user_override_then_mode_then_signal(
    harness_result: dict[str, Any],
) -> None:
    rows = harness_result["matrix"]
    assert len(rows) == len(ACOUSTIC_PRESENTATION_MATRIX)

    for row, expected in zip(rows, ACOUSTIC_PRESENTATION_MATRIX, strict=True):
        assert row["input"] == expected["input"]
        assert row["output"] == expected["output"]

    # Base case: silent, non-overridden "below" collapses for silence.
    assert rows[0]["output"] == {"mode": "below", "collapsed": True, "reason": "silence"}
    # A user override beats silence ...
    assert rows[2]["output"] == {"mode": "overlay", "collapsed": False, "reason": "user"}
    # ... but an explicit hidden mode always wins.
    assert rows[5]["output"] == {"mode": "hidden", "collapsed": True, "reason": "mode"}
    # Unknown modes normalise to "below" and follow the signal.
    assert rows[6]["output"] == {"mode": "below", "collapsed": False, "reason": "signal"}


# --- Snapshot containment ----------------------------------------------------


def test_snapshot_overlay_contains_and_never_crops() -> None:
    css = _css()
    overlay = _rule_body(css, ".snapshot-overlay")

    assert "background-size: contain" in overlay
    assert "background-position: center" in overlay
    assert "background-repeat: no-repeat" in overlay
    assert "background-color" in overlay
    assert "cover" not in overlay

    assert "object-fit: contain" in _rule_body(css, ".video-player")
    # #200 reverses the old grid-thumbnail crop: a 3:2 Ring frame is letterboxed
    # inside its uniform tile, never cropped to fill a 16:9 stage.
    assert "background-size: contain" in _rule_body(css, ".tile-overlay")


# --- AI details drawer -------------------------------------------------------


def test_ai_details_is_an_out_of_flow_drawer_that_wraps_on_phones() -> None:
    css = _css()
    html = INDEX_HTML.read_text(encoding="utf-8")
    app = APP_JS.read_text(encoding="utf-8")

    drawer = _rule_body(css, ".focus-stage > .focus-ai-details-card")
    assert "position: absolute" in drawer
    assert "flex:" not in drawer

    phone = _media_block(css, 640)
    phone_drawer = _rule_body(phone, ".focus-stage > .focus-ai-details-card")
    assert "position: fixed" in phone_drawer
    assert "max-height: 45dvh" in phone_drawer

    metrics = _rule_body(css, ".ai-metrics-row")
    assert "flex-wrap: wrap" in metrics
    assert "min-width: 0" in metrics

    assert 'id="ai-details-close-btn"' in html
    assert 'id="ai-drawer-scrim"' in html
    assert "_syncAiDrawer" in app
    assert "aiDrawerScrim.hidden =" in app


# --- Clean view --------------------------------------------------------------


def test_clean_view_control_keyboard_and_no_layout_jump() -> None:
    css = _css()
    html = INDEX_HTML.read_text(encoding="utf-8")
    app = APP_JS.read_text(encoding="utf-8")

    menu_start = html.index('id="display-menu"')
    menu_end = html.index('id="live-duration-badge"')
    menu = html[menu_start:menu_end]
    assert menu.count('id="display-clean-view-toggle"') == 1
    assert html.count('id="display-clean-view-toggle"') == 1
    toggle = menu[menu.index('id="display-clean-view-toggle"') :]
    assert 'aria-pressed="false"' in toggle[:260]
    assert 'aria-keyshortcuts="c"' in toggle[:260]
    assert html.count('id="clean-view-exit-btn"') == 1

    assert "lookout_clean_view" in app
    assert 'classList.toggle("clean-view"' in app
    clean_view_body = _fn_body(app, "_applyCleanView")
    assert "setControlsVisible(false)" in clean_view_body
    assert "if (this._cleanViewActive()) return;" in _fn_body(app, "revealControls")
    key_body = _fn_body(app, "_handleCleanViewKey")
    assert 'event.key === "Escape"' in key_body
    assert "updateFocusPreferences({ cleanView: false })" in key_body

    clean_rule = re.search(r"\.focus-stage\.clean-view[^{]*\{([^}]*)\}", css)
    assert clean_rule is not None
    body = clean_rule.group(1)
    assert "display: none !important" in body
    assert ".focus-stage.clean-view .focus-control-overlay" in css
    assert ".focus-stage.clean-view .acoustic-panel" in css
    assert ".focus-stage.clean-view > .focus-ai-details-card" in css
    assert "scrubber" not in body


def test_clean_view_shortcut_yields_to_modals_and_editable_targets() -> None:
    app = APP_JS.read_text(encoding="utf-8")

    key_body = _fn_body(app, "_handleCleanViewKey")
    # The global `c` shortcut must not fire underneath a modal/dialog ...
    assert "if (this._modalOpen()) return;" in key_body
    # ... nor while a contenteditable element (not only a form control) owns focus.
    assert "active.isContentEditable" in key_body

    modal_body = _fn_body(app, "_modalOpen")
    assert "aria-modal='true'" in modal_body
    assert 'classList.contains("open")' in modal_body
    assert 'dialog.style.display === "flex"' in modal_body


def test_snapshot_layer_never_intercepts_the_focus_controls() -> None:
    css = _css()
    overlay = _rule_body(css, ".snapshot-overlay")
    assert "pointer-events: none" in overlay

    for selector in (
        ".snapshot-overlay .start-live-btn",
        ".snapshot-overlay .live-unavailable-status",
    ):
        assert "pointer-events: auto" in _rule_body(css, selector)


# --- Stage re-fit ------------------------------------------------------------


def test_stage_claims_available_height_and_refits_on_every_input() -> None:
    css = _css()
    app = APP_JS.read_text(encoding="utf-8")

    fit = _fn_body(app, "fitFocusStage")
    assert "visualViewport.height" in fit
    assert 'matchMedia("(max-width: 960px)")' in fit
    assert "this.scrubberEl" in fit
    assert "reserved" in fit
    assert "_syncAiDrawer()" in fit

    assert "_applyAcousticPresentation({ refit: false })" in _fn_body(app, "applyFocusPreferences")
    assert "fitFocusStage()" in _fn_body(app, "_applyAiDetailsVisibility")
    assert "fitFocusStage()" in _fn_body(app, "_applyCleanView")

    narrow = _media_block(css, 960)
    assert re.search(
        r"\.focus-stage\.is-fitted\s*\{[^}]*height:\s*var\(--focus-available-height",
        narrow,
    )
    assert re.search(r"\.focus-stage\s*\{[^}]*min-height:\s*200px", narrow)


# --- Frozen presentation boundary / pinned acoustic literals -----------------


def test_no_new_inline_layout_and_pinned_acoustic_literals_survive() -> None:
    app = APP_JS.read_text(encoding="utf-8")
    event_player = EVENT_PLAYER_JS.read_text(encoding="utf-8")

    assert presentation_boundary.scan_inline_layout(app).get("display", 0) == 46
    assert presentation_boundary.scan_inline_layout(event_player).get("display", 0) == 17

    assert "classList.add(`acoustic-${prefs.acousticMode}`)" in app
    assert "if (!this._acousticUserOverridden && this._isNarrowLayout())" in app
    assert 'prefs.acousticMode = "overlay"' in app
    assert "if (this._acousticUserOverridden) return;" in app
    assert 'localStorage.setItem("lookout_acoustic_mode"' in app
