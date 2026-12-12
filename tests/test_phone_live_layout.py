"""TR-14…TR-21: phone live-view toolbar, chips, overlays, state, and lane (#271).

The phone rules live in appended ``@media`` blocks so the base and earlier
phone blocks keep their pinned literals. These source contracts assert the new
blocks, the scoped stream vocabulary, and the capability-driven scrubber lane.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from test_phone_touch_targets import _find_rule, _media_blocks, _rule, _rules

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
CSS = STATIC / "css" / "viewer.css"
INDEX = STATIC / "index.html"
GRID = JS_DIR / "components" / "live-grid.js"
SWITCHER = JS_DIR / "components" / "switcher.js"
SCRUBBER = JS_DIR / "components" / "scrubber.js"
CONNECTION = JS_DIR / "utils" / "connection-state.js"
TILE_STATE = JS_DIR / "utils" / "live-tile-state.js"
APP = JS_DIR / "app.js"

HARNESSES = REPO_ROOT / "tests" / "js"


def _rule_for(blocks: list[str], selector: str) -> str:
    """Return the last body whose selector set contains ``selector``."""
    found = None
    for block in blocks:
        for selectors, body in _rules(block):
            if selector in selectors:
                found = body
    assert found is not None, f"missing rule for {selector} in the phone blocks"
    return found


def test_phone_header_is_a_five_column_two_row_grid() -> None:
    """TR-14 (AC1): a 5 x 2 action grid with a span-2 density control."""
    css = CSS.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 480px")
    selector_sets = {frozenset(selectors) for block in phone for selectors, _ in _rules(block)}
    assert frozenset({".header-actions"}) in selector_sets, "missing phone header grid block"
    block = "\n".join(phone)

    actions = _find_rule(phone, ".header-actions")
    assert "display: grid" in actions
    assert "grid-template-columns: repeat(5, minmax(0, 1fr))" in actions
    assert "gap: 4px" in actions
    assert "width: 100%" in actions

    assert "display: contents" in block
    assert ".header-actions .view-mode-toggles" in block
    assert ".header-actions .add-camera-menu-wrapper" in block

    density = _rule_for(phone, "#grid-density-controls")
    assert "grid-column: span 2" in density

    orders = {
        "#jump-to-events-btn": "1",
        "#view-grid-btn": "2",
        "#view-focus-btn": "3",
        "#global-pause-btn": "4",
        "#cameras-menu-btn": "5",
        "#display-menu-btn": "6",
        "#grid-density-controls": "7",
        "#open-settings-btn": "9",
        "#add-camera-dropdown-btn": "10",
    }
    for selector, order in orders.items():
        body = _rule_for(phone, selector)
        assert f"order: {order}" in body, (selector, body)


def test_phone_glyphs_are_centred_with_zero_gap_pseudo() -> None:
    """TR-15 (AC1): the glyph pseudo owns the 44px target's full box."""
    css = CSS.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 480px")

    buttons = _rule_for(phone, ".header-actions .btn")
    assert "gap: 0" in buttons
    assert "height: 44px" in buttons
    assert "width: 100%" in buttons

    glyph = _find_rule(phone, ".header-actions .btn::before")
    assert "display: flex" in glyph
    assert "align-items: center" in glyph
    assert "justify-content: center" in glyph
    assert "width: 100%" in glyph
    assert "height: 100%" in glyph
    assert "line-height: 1" in glyph

    assert "Pause Live</button>" in html


def test_chip_strip_preserves_scroll_and_reveals_active_chip() -> None:
    """TR-16 (AC2): scroll survives re-renders and the chevron reveals chips."""
    js = SWITCHER.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")

    assert "_revealActiveChip" in js
    assert "previousScroll" in js
    # The chevron's markup id is owned by index.html and wired through app.js;
    # the switcher documents the contract it is given here.
    assert "switcher-scroll-btn" in js

    assert html.count('id="switcher-scroll-btn"') == 1
    assert ".switcher-scroll-btn" in css
    assert 'id="switcher-shell"' in html


def test_live_tile_chrome_avoids_phone_safe_areas() -> None:
    """TR-17 (AC3): spaced overlays with phone-safe anchors."""
    css = CSS.read_text(encoding="utf-8")
    grid = GRID.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 480px")

    menu = _rule_for(phone, ".tile-menu")
    assert "left: 8px" in menu
    assert "right: auto" in menu
    assert "max-width: 44%" in menu

    controls = _rule_for(phone, ".tile-stream-controls")
    assert "left: 50%" in controls
    assert "env(safe-area-inset-bottom" in controls

    clock = _rule_for(phone, ".tile-clock-badge")
    assert "max-width: 44%" in clock

    assert "stageRect.bottom" in grid


def test_event_feed_pill_is_scoped_and_single_state_contract() -> None:
    """TR-18 (AC4): one stream vocabulary, an explicitly scoped feed pill."""
    connection = CONNECTION.read_text(encoding="utf-8")
    tile_state = TILE_STATE.read_text(encoding="utf-8")
    grid = GRID.read_text(encoding="utf-8")

    assert 'dataset.scope = "events"' in connection
    assert "Event feed:" in connection
    assert "export function streamStateForTileState" in tile_state
    assert "dataset.streamState" in grid


def test_scrubber_lane_mode_is_capability_driven() -> None:
    """TR-19 (AC5): the lane flips to events-only for non-continuous cameras."""
    scrubber = SCRUBBER.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")

    assert "setLaneMode" in scrubber
    assert "Events Timeline" in scrubber
    assert "_syncScrubberLaneMode" in app
    assert "continuous_recording_supported === false" in app


def test_connection_feed_label_is_phone_only() -> None:
    """Desktop preservation: the Events scope label must not leak off phones."""
    css = CSS.read_text(encoding="utf-8")

    base = _rule(css, ".connection-feed-label")
    assert "display: none" in base

    phone = _media_blocks(css, "max-width: 480px")
    phone_rule = _find_rule(phone, ".connection-feed-label")
    assert "display: inline" in phone_rule
    assert "font-size: 0.6875rem" in phone_rule
    assert "text-transform: uppercase" in phone_rule


def _run_harness(name: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the phone live-view harnesses")
    return subprocess.run(
        [node, str(HARNESSES / name), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )


def test_node_state_contract_harness_passes(tmp_path: Path) -> None:
    """TR-20 (AC4): the stream-state/clock vocabulary harness passes."""
    proc = _run_harness("phone_state_contract_check.mjs", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout


def test_node_scrubber_lane_harness_passes(tmp_path: Path) -> None:
    """TR-21 (AC5): the events-only lane harness passes."""
    proc = _run_harness("phone_scrubber_lane_check.mjs", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
