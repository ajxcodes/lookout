"""Source-level guards for the responsive view-state affordances.

Five reinforcing viewer defects are pinned here as explicit contracts: the
Grid/Focus toggle announces (and paints) exactly one pressed state, the control
bar scrolls at every width instead of clipping, the Display popover is a
projection of the current view/media mode, the AI-details label describes the
same state as its ``aria-pressed`` value, and Maximize renders a real glyph with
a state-aware accessible name.
"""

import re
from pathlib import Path

INDEX = Path("src/lookout/adapters/web/static/index.html")
CSS_DIR = Path("src/lookout/adapters/web/static/css")
CSS = CSS_DIR / "viewer.css"
COMPONENTS = CSS_DIR / "components.css"
APP = Path("src/lookout/adapters/web/static/js/app.js")
UX_SUITE = Path("scripts/lookout_ux_suite.py")


def _rule_body(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match is not None, f"missing CSS rule: {selector}"
    return match.group(1)


def _base_rule_body(css: str, selector: str) -> str:
    """Return a rule body with every ``@media`` override stripped out.

    The base cascade is what applies at the 961-1200 px band (above the compact
    breakpoint), so only the non-media rule may carry the overflow contract.
    """
    base: list[str] = []
    index = 0
    while True:
        media = css.find("@media", index)
        if media == -1:
            base.append(css[index:])
            break
        base.append(css[index:media])
        brace = css.index("{", media)
        depth = 0
        end = brace
        for position in range(brace, len(css)):
            if css[position] == "{":
                depth += 1
            elif css[position] == "}":
                depth -= 1
                if depth == 0:
                    end = position
                    break
        index = end + 1
    return _rule_body("".join(base), selector)


def _rule_block(css: str, selector: str) -> str:
    """Return a selector's rule text through its closing brace.

    Unlike ``_rule_body`` this tolerates a shared selector list
    (``a,\nb { ... }``), which the accent rule uses.
    """
    start = css.index(selector)
    return css[start : css.index("}", start)]


def test_view_toggle_exposes_pressed_state_and_accent_style() -> None:
    html = INDEX.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")

    grid_start = html.index('id="view-grid-btn"')
    grid = html[grid_start : html.index(">", grid_start)]
    focus_start = html.index('id="view-focus-btn"')
    focus = html[focus_start : html.index(">", focus_start)]
    assert 'aria-pressed="true"' in grid, "Grid must start pressed (default view)"
    assert 'aria-pressed="false"' in focus, "Focus must start unpressed"

    assert "_syncViewModeAffordances()" in app
    assert 'setAttribute("aria-pressed", String(isGrid))' in app
    assert "this.gridDensityControls.hidden = !isGrid;" in app

    accent = _rule_block(css, '.view-mode-toggles .btn[aria-pressed="true"]')
    assert "background-color: var(--accent-primary);" in accent
    assert "color: var(--text-inverse);" in accent
    assert ".view-mode-toggles .btn.active {" in css

    hover = _rule_block(css, '.view-mode-toggles .btn[aria-pressed="true"]:hover')
    assert "background-color: var(--accent-primary-hover);" in hover


def test_base_control_bar_scrolls_at_every_width() -> None:
    css = CSS.read_text(encoding="utf-8")

    base = _base_rule_body(css, ".control-bar-scroll")
    assert "overflow-x: auto;" in base
    assert "overflow-y: hidden;" in base
    assert "min-width: 0;" in base
    assert "scrollbar-width: none;" in base
    assert "flex-wrap: nowrap;" in base
    assert "overflow-x: visible" not in base

    scrollbar = _rule_body(css, ".control-bar-scroll::-webkit-scrollbar")
    assert "display: none;" in scrollbar

    mask = _rule_body(css, '.control-bar-scroll[data-scrollable="true"]')
    assert "mask-image: linear-gradient" in mask

    # The compact phone block keeps its own pinned scroll contract.
    assert "@media (max-width: 960px)" in css


def test_display_rows_are_scoped_to_view_and_media_mode() -> None:
    html = INDEX.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    components = COMPONENTS.read_text(encoding="utf-8")

    menu_start = html.index('id="display-menu"')
    menu_end = html.index('id="live-duration-badge"')
    panel = html[menu_start:menu_end]
    assert panel.count('class="display-menu-row"') == 5
    assert panel.count('data-context="focus"') == 3
    assert panel.count('data-context="any"') == 1
    assert panel.count('data-context="event"') == 1

    assert "_syncDisplayContext()" in app
    assert "row.hidden = !applies;" in app
    assert '".display-menu-row:not([hidden]) button:not(:disabled)"' in app

    assert "display: none;" in _rule_body(css, ".display-menu-row[hidden]")
    assert "display: none;" in _rule_body(components, ".grid-density-controls[hidden]")


def test_ai_details_label_matches_visibility() -> None:
    app = APP.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")

    match = re.search(r"(?ms)^  _syncAiDetailsToggle\(\) \{.*?^  \}", app)
    assert match, "missing _syncAiDetailsToggle() implementation"
    body = match.group(0)
    assert "const visible = Boolean(this.focusPrefs && this.focusPrefs.aiDetailsVisible);" in body
    assert 'this.displayAiDetailsToggle.setAttribute("aria-pressed", String(visible));' in body
    assert 'visible ? "✨ Hide" : "✨ Show"' in body
    assert '"Hide AI details for events"' in body
    assert '"Show AI details for events"' in body
    assert '"Available for events only"' in body
    assert "this.displayAiDetailsToggle.disabled = !available;" in body

    start = html.index('id="display-ai-details-toggle"')
    button = html[start - 40 : html.index("</button>", start)]
    assert 'aria-label="AI details"' in button
    assert 'aria-pressed="true"' in button
    assert 'title="Hide AI details for events"' in button
    assert "✨ Hide" in button


def test_maximize_label_uses_a_real_glyph() -> None:
    html = INDEX.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")

    assert "( )" not in html
    assert "( )" not in app
    assert "⤢ Maximize" in html

    match = re.search(r"(?ms)^  toggleMaximize\(\) \{.*?^  \}", app)
    assert match, "missing toggleMaximize() implementation"
    body = match.group(0)
    assert '"⤢ Restore" : "⤢ Maximize"' in body
    assert '"Restore from maximize" : "Maximize in app"' in body
    assert 'maximized ? "⤡" : "⤢"' in body


def test_ux_suite_covers_the_961_to_1200_band() -> None:
    src = UX_SUITE.read_text(encoding="utf-8")

    for width in (961, 1000, 1024, 1100, 1200):
        assert str(width) in src, width
    assert '"display_context_in_grid"' in src
    assert '"view_toggle_pressed_state"' in src
