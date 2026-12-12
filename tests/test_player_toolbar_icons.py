"""TR-1…TR-9: shared player toolbar icon-button contracts (#285).

The event player, the focus/live player, and the recordings browser consume
one shared ``[data-icon]`` rule set. These source contracts pin that rule,
the compact/desktop target sizes, and the absence of per-surface drift.
"""

from __future__ import annotations

import re
from pathlib import Path

from test_phone_touch_targets import _media_blocks, _rule, _rules

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
CSS = STATIC / "css" / "viewer.css"
PRIMITIVES = STATIC / "css" / "primitives.css"
INDEX = STATIC / "index.html"
RECORDINGS = STATIC / "js" / "components" / "recordings-browser.js"

SHARED_SELECTORS = {
    ".focus-control-overlay .btn[data-icon]",
    ".focus-control-overlay .btn-pill[data-icon]",
    ".player-story-panel .btn[data-icon]",
    ".recordings-toolbar .btn[data-icon]",
    "#focus-reveal-controls-btn",
}

SURFACE_GROUP_SELECTORS = {
    ".focus-stage-actions",
    ".playback-essentials",
    ".playback-toggles",
    ".snapshot-action-controls",
}

SIZING_PROPERTIES = (
    "width",
    "height",
    "min-width",
    "min-height",
    "padding",
    "line-height",
)


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _all_rules(css: str) -> list[tuple[set[str], str]]:
    """Return ``(selector set, body)`` for every rule in a stylesheet."""
    return [
        ({part.strip() for part in match.group(1).split(",")}, match.group(2))
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", _strip_comments(css))
    ]


def _shared_rule(css: str) -> str:
    rules = _all_rules(css)
    bodies = [
        body
        for selectors, body in rules
        if selectors >= SHARED_SELECTORS and "display: inline-flex" in body
    ]
    assert len(bodies) == 1, f"expected one shared icon rule, found {len(bodies)}"
    return bodies[0]


def _overlay_slice(html: str) -> str:
    start = html.index('id="focus-control-overlay"')
    end = html.index("<!-- Interactive Acoustic Visualizer", start)
    return html[start:end]


def _button_openings(markup: str) -> list[str]:
    return [chunk.split(">")[0] for chunk in markup.split("<button")[1:]]


def _declares(body: str, prop: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(prop)}:", body) is not None


def test_one_shared_rule_group_owns_every_player_icon_button() -> None:
    """TR-1 (AC2): one rule body owns every player toolbar action."""
    css = CSS.read_text(encoding="utf-8")

    body = _shared_rule(css)
    assert "align-items: center" in body
    assert "justify-content: center" in body
    assert "line-height: normal" in body

    # No per-surface group re-introduces padding or a line-height that would
    # shift the glyph away from the shared flex centring.
    for selectors, group_body in _all_rules(css):
        if selectors & SURFACE_GROUP_SELECTORS:
            assert not _declares(group_body, "padding"), selectors
            assert not _declares(group_body, "line-height"), selectors


def _button_opening(markup: str, needle: str) -> str:
    index = markup.index(needle)
    start = markup.rindex("<button", 0, index)
    return markup[start : markup.index(">", index)]


def test_compact_touch_targets_are_44px_squares_with_full_box_glyphs() -> None:
    """TR-2 (AC1): compact targets are 44px squares with full-box glyphs."""
    css = CSS.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")
    compact = _media_blocks(css, "max-width: 960px")

    button = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn" in selectors and "width: 44px" in body
    )
    assert "height: 44px" in button
    assert "padding: 0" in button
    assert "font-size: 0" in button
    assert not _declares(button, "line-height")

    gap_rule = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn[data-icon]" in selectors and "gap: 0" in body
    )
    assert "gap: 0" in gap_rule

    glyph = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn::before" in selectors and "content: attr(data-icon)" in body
    )
    for literal in (
        "display: inline-flex",
        "align-items: center",
        "justify-content: center",
        "width: 100%",
        "height: 100%",
        "line-height: 1",
    ):
        assert literal in glyph, literal

    bar = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if selectors == {".focus-control-overlay"} and "height: 44px" in body
    )
    assert "padding: 0 6px" in bar
    assert "border-bottom-width: 0" in bar

    recordings = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".recordings-toolbar .btn[data-icon]" in selectors and "width: 44px" in body
    )
    assert "height: 44px" in recordings
    assert "padding: 0" in recordings

    assert 'data-icon="☰"' in _button_opening(html, 'id="focus-reveal-controls-btn"')
    assert 'data-icon="✕"' in _button_opening(html, 'id="player-story-close"')

    # The always-icon-only reveal affordance sits outside the compact media
    # block, so it owns its own full-box glyph at every width. `gap: 0` must
    # override the shared `gap: var(--space-2xs)` group; otherwise the
    # `width: 100%` pseudo shares the line with a zero-width text item, flex
    # shrinks it below the content box, and the ink drifts off centre.
    reveal = next(
        body
        for selectors, body in _all_rules(css)
        if selectors == {"#focus-reveal-controls-btn"} and "font-size: 0" in body
    )
    assert "gap: 0" in reveal

    reveal_glyph = next(
        body
        for selectors, body in _all_rules(css)
        if selectors == {"#focus-reveal-controls-btn::before"}
    )
    for literal in (
        "content: attr(data-icon)",
        "display: inline-flex",
        "align-items: center",
        "justify-content: center",
        "width: 100%",
        "height: 100%",
        "line-height: 1",
    ):
        assert literal in reveal_glyph, literal


def test_desktop_targets_are_32_to_36px_and_state_labels_do_not_reflow() -> None:
    """TR-3 (AC1/AC3): desktop targets are 32px and labels cannot reflow."""
    css = CSS.read_text(encoding="utf-8")
    desktop = _media_blocks(css, "min-width: 961px")

    body = next(
        body
        for block in desktop
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn[data-icon]" in selectors and _declares(body, "height")
    )
    height = int(re.search(r"(?<![\w-])height:\s*(\d+)px", body).group(1))
    assert 32 <= height <= 36
    assert int(re.search(r"min-width:\s*(\d+)px", body).group(1)) == height
    assert int(re.search(r"min-height:\s*(\d+)px", body).group(1)) == height

    for selector in ("#player-pause-btn", "#player-mute-btn"):
        rule = next(
            body for block in desktop for selectors, body in _rules(block) if selector in selectors
        )
        assert "min-width: 4.75rem" in rule


def test_event_player_actions_share_the_icon_rule() -> None:
    """TR-4 (AC2): every event-player action carries the shared attributes."""
    html = INDEX.read_text(encoding="utf-8")
    overlay = _overlay_slice(html)
    openings = _button_openings(overlay)

    assert len(openings) == 17
    for opening in openings:
        assert "data-icon=" in opening
        assert "aria-label=" in opening
        assert "title=" in opening

    for element_id in (
        "player-pause-btn",
        "player-mute-btn",
        "player-story-btn",
        "download-btn",
        "download-snapshot-btn",
        "inspect-frame-btn",
        "fullscreen-btn",
        "loop-toggle",
        "speed-1x",
        "speed-15x",
        "speed-2x",
    ):
        assert f'id="{element_id}"' in overlay

    assert 'class="btn btn-sm player-story-toggle"' in overlay


def test_live_player_actions_share_the_icon_rule_without_surface_sizing() -> None:
    """TR-5 (AC2): live actions share the rule and scope never sizes them."""
    html = INDEX.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    overlay = _overlay_slice(html)

    for element_id in ("capture-snapshot-btn", "capture-record-btn", "return-to-live-btn"):
        start = overlay.index(f'id="{element_id}"')
        opening = overlay[start : overlay.index(">", start)]
        assert "data-icon=" in opening, element_id

    for selectors, body in _all_rules(css):
        if not any("data-player-scope" in selector for selector in selectors):
            continue
        assert "display: none !important" in body, selectors
        for prop in SIZING_PROPERTIES:
            assert not _declares(body, prop), (selectors, prop)


def test_recordings_browser_actions_share_the_icon_rule() -> None:
    """TR-6 (AC2): the recordings day stepper joins the shared icon rule."""
    css = CSS.read_text(encoding="utf-8")
    source = RECORDINGS.read_text(encoding="utf-8")

    assert 'previous.dataset.icon = "‹";' in source
    assert 'next.dataset.icon = "›";' in source

    rules = _all_rules(css)
    assert any(
        ".recordings-toolbar .btn[data-icon]" in selectors and "display: inline-flex" in body
        for selectors, body in rules
    )

    compact = _media_blocks(css, "max-width: 960px")
    assert any(
        ".recordings-toolbar .btn[data-icon]" in selectors
        and "width: 44px" in body
        and "height: 44px" in body
        for block in compact
        for selectors, body in _rules(block)
    )

    labelled = [
        body
        for selectors, body in rules
        if ".recordings-toolbar .btn:not([data-icon])" in selectors
    ]
    assert labelled
    assert any(_declares(body, "min-height") for body in labelled)


def test_controls_stay_keyboard_focusable_and_never_overflow_the_document() -> None:
    """TR-7 (AC3): native buttons stay focusable with no overflow hiding."""
    html = INDEX.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    overlay = _overlay_slice(html)

    assert "tabindex" not in overlay
    for opening in _button_openings(overlay):
        assert 'type="button"' in opening

    scroll = _rule(css, ".control-bar-scroll")
    assert "min-width: 0" in scroll
    assert "overflow-x: auto" in scroll

    for sheet in (css, PRIMITIVES.read_text(encoding="utf-8")):
        for selectors, body in _all_rules(sheet):
            if selectors & {"html", "body"}:
                assert "overflow-x: hidden" not in body, selectors

    shared = _shared_rule(css)
    assert "outline:" not in shared
    assert "pointer-events:" not in shared

    assert "Pause Live</button>" in html


def test_fullscreen_and_maximize_never_resize_the_icon_target() -> None:
    """TR-8 (AC1): fullscreen/maximize never rewrites a toolbar target."""
    css = CSS.read_text(encoding="utf-8")
    targets = (
        "[data-icon]",
        ".focus-control-overlay",
        ".recordings-toolbar",
        "#focus-reveal-controls-btn",
    )

    for selectors, body in _all_rules(css):
        stage_state = any(
            ":fullscreen" in selector or ".maximized" in selector for selector in selectors
        )
        if not stage_state:
            continue
        if not any(target in selector for selector in selectors for target in targets):
            continue
        for prop in SIZING_PROPERTIES:
            assert not _declares(body, prop), (selectors, prop)


def test_glyph_box_matches_the_target_box_arithmetic() -> None:
    """TR-9 (AC1): the pseudo box equals the button content box."""
    css = CSS.read_text(encoding="utf-8")
    primitives = PRIMITIVES.read_text(encoding="utf-8")
    compact = _media_blocks(css, "max-width: 960px")

    glyph = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn::before" in selectors
    )
    assert "width: 100%" in glyph
    assert "height: 100%" in glyph

    gap_rule = next(
        body
        for block in compact
        for selectors, body in _rules(block)
        if ".focus-control-overlay .btn[data-icon]" in selectors and "gap: 0" in body
    )
    assert "gap: 0" in gap_rule

    # Same arithmetic for the always-icon-only reveal button: with `gap: 0`
    # and a 100%/100% pseudo, the glyph box equals the button's content box
    # (`clientWidth`/`clientHeight`) at every width, not just the compact bar.
    reveal = next(
        body
        for selectors, body in _all_rules(css)
        if selectors == {"#focus-reveal-controls-btn"} and "font-size: 0" in body
    )
    assert "gap: 0" in reveal

    reveal_glyph = next(
        body
        for selectors, body in _all_rules(css)
        if selectors == {"#focus-reveal-controls-btn::before"}
    )
    assert "width: 100%" in reveal_glyph
    assert "height: 100%" in reveal_glyph

    star = [
        body
        for selectors, body in _all_rules(primitives)
        if "*" in selectors and "box-sizing: border-box" in body
    ]
    assert star, "primitives must keep the global border-box rule"
