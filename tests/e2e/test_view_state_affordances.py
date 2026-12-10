"""E2E guards for the responsive view-state affordances (issue #206).

Rendered-state checks only: the pressed toggle paints and announces its state,
the Display popover projects the current view/media mode, the AI-details label
agrees with ``aria-pressed``, and Maximize uses a real glyph with a state-aware
accessible name. State is driven through ``window.lookoutApp`` so no control has
to be visible before it is asserted.
"""

from typing import Any

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

TOGGLE_PROBE = """() => {
    const g = document.querySelector('#view-grid-btn');
    const f = document.querySelector('#view-focus-btn');
    return {
        grid: g.getAttribute('aria-pressed'),
        focus: f.getAttribute('aria-pressed'),
        gridBg: getComputedStyle(g).backgroundColor,
        focusBg: getComputedStyle(f).backgroundColor,
    };
}"""

ROWS_PROBE = """() => {
    const rows = {};
    document.querySelectorAll('.display-menu-row').forEach((row) => {
        const label = row.querySelector('.display-menu-label');
        rows[(label ? label.textContent : '').trim()] = getComputedStyle(row).display;
    });
    const density = document.querySelector('#grid-density-controls');
    return {rows, densityHidden: density ? density.hidden : null};
}"""


def _open_viewer(page: Page, base_url: str) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    page.wait_for_timeout(300)


def test_view_toggle_reports_and_renders_pressed_state(
    page: Page, standalone_base_url: str
) -> None:
    _open_viewer(page, standalone_base_url)

    page.evaluate("() => window.lookoutApp.switchToGrid()")
    page.wait_for_timeout(100)
    grid: dict[str, Any] = page.evaluate(TOGGLE_PROBE)
    assert grid["grid"] == "true" and grid["focus"] == "false"
    assert grid["gridBg"] != grid["focusBg"], "the pressed toggle must be visually distinct"

    # Hovering the inactive toggle must never make it look selected.
    page.hover("#view-focus-btn")
    page.wait_for_timeout(250)
    hovered: dict[str, Any] = page.evaluate(TOGGLE_PROBE)
    assert hovered["focus"] == "false"
    assert hovered["focusBg"] != hovered["gridBg"], "hover must not mimic the pressed fill"

    page.evaluate(
        """() => window.lookoutApp.switchToFocus(
            window.lookoutApp.cameras[0], {autoStartLive: false, fetchTimeline: false})"""
    )
    page.wait_for_timeout(100)
    focus: dict[str, Any] = page.evaluate(TOGGLE_PROBE)
    assert focus["grid"] == "false" and focus["focus"] == "true"
    assert focus["focusBg"] != focus["gridBg"], "the pressed toggle must be visually distinct"


def test_display_rows_follow_view_and_media_mode(page: Page, standalone_base_url: str) -> None:
    _open_viewer(page, standalone_base_url)

    page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.closeDisplayMenu();
            app.switchToGrid();
            app.openDisplayMenu();
        }"""
    )
    grid: dict[str, Any] = page.evaluate(ROWS_PROBE)
    assert grid["rows"]["Events panel"] != "none"
    for hidden in ("Acoustic mode", "AI details", "Pin clock", "Clean view"):
        assert grid["rows"][hidden] == "none", hidden
    assert grid["densityHidden"] is False

    page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.closeDisplayMenu();
            app.switchToFocus(app.cameras[0], {autoStartLive: false, fetchTimeline: false});
            app.setPlayerMode('live');
            app.openDisplayMenu();
        }"""
    )
    live: dict[str, Any] = page.evaluate(ROWS_PROBE)
    for shown in ("Acoustic mode", "Events panel", "Pin clock", "Clean view"):
        assert live["rows"][shown] != "none", shown
    assert live["rows"]["AI details"] == "none"
    assert live["densityHidden"] is True

    page.evaluate("() => window.lookoutApp.setPlayerMode('event')")
    event: dict[str, Any] = page.evaluate(ROWS_PROBE)
    assert event["rows"]["AI details"] != "none"

    # Hiding the row that owns keyboard focus must not strand focus in it.
    safety: dict[str, Any] = page.evaluate(
        """() => {
            const app = window.lookoutApp;
            const ai = document.querySelector('#display-ai-details-toggle');
            ai.focus();
            const before = document.activeElement === ai;
            app.setPlayerMode('live');
            const active = document.activeElement;
            return {
                before,
                activeId: active ? active.id : null,
                stranded: Boolean(active && active.closest('.display-menu-row[hidden]')),
            };
        }"""
    )
    assert safety["before"] is True
    assert safety["stranded"] is False, "focus must never remain inside a hidden row"
    assert safety["activeId"] == "display-menu-btn"


def test_ai_details_label_title_and_pressed_state_agree(
    page: Page, standalone_base_url: str
) -> None:
    _open_viewer(page, standalone_base_url)
    page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.switchToFocus(app.cameras[0], {autoStartLive: false, fetchTimeline: false});
            app.setPlayerMode('event');
            app.openDisplayMenu();
        }"""
    )

    on: dict[str, Any] = page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.updateFocusPreferences({aiDetailsVisible: true});
            const b = document.querySelector('#display-ai-details-toggle');
            return {
                text: b.textContent.trim(),
                title: b.title,
                pressed: b.getAttribute('aria-pressed'),
                rowDisplay: getComputedStyle(b.closest('.display-menu-row')).display,
            };
        }"""
    )
    assert "Hide" in on["text"]
    assert on["title"] == "Hide AI details for events"
    assert on["pressed"] == "true"
    assert on["rowDisplay"] != "none"

    off: dict[str, Any] = page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.updateFocusPreferences({aiDetailsVisible: false});
            const b = document.querySelector('#display-ai-details-toggle');
            return {
                text: b.textContent.trim(),
                title: b.title,
                pressed: b.getAttribute('aria-pressed'),
            };
        }"""
    )
    assert "Show" in off["text"]
    assert off["title"] == "Show AI details for events"
    assert off["pressed"] == "false"


def test_maximize_uses_glyph_and_state_aware_label(page: Page, standalone_base_url: str) -> None:
    _open_viewer(page, standalone_base_url)
    page.evaluate(
        """() => window.lookoutApp.switchToFocus(
            window.lookoutApp.cameras[0], {autoStartLive: false, fetchTimeline: false})"""
    )
    page.wait_for_timeout(100)

    before: dict[str, Any] = page.evaluate(
        """() => {
            const b = document.querySelector('#maximize-btn');
            return {text: b.textContent.trim(), label: b.getAttribute('aria-label')};
        }"""
    )
    assert before["text"] == "⤢ Maximize"
    assert before["label"] == "Maximize in app"

    after: dict[str, Any] = page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.toggleMaximize();
            const b = document.querySelector('#maximize-btn');
            return {
                text: b.textContent.trim(),
                label: b.getAttribute('aria-label'),
                icon: b.dataset.icon,
            };
        }"""
    )
    assert "Restore" in after["text"] and "⤢" in after["text"]
    assert after["icon"] == "⤡"
    assert after["label"] == "Restore from maximize"

    back: dict[str, Any] = page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.toggleMaximize();
            const b = document.querySelector('#maximize-btn');
            return {
                text: b.textContent.trim(),
                label: b.getAttribute('aria-label'),
                icon: b.dataset.icon,
            };
        }"""
    )
    assert back["text"] == "⤢ Maximize"
    assert back["icon"] == "⤢"
    assert back["label"] == "Maximize in app"

    for state in (before, after, back):
        assert "( )" not in state["text"]
