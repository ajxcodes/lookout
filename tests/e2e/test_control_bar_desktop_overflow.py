"""E2E guard: the focus control bar is reachable at every desktop width.

Issue #206 measured a 198 px clip at 1000 px because ``overflow-x: auto`` only
applied at <=960 px. This matrix pins the 961-1200 px band: every visible
control can be scrolled fully into the bar, the bar advertises its scrollability,
the wheel affordance moves it, and keyboard focus never scrolls the video frame.
"""

from typing import Any

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

DESKTOP_WIDTHS = (961, 1000, 1024, 1100, 1200)

REACHABILITY_PROBE = """() => {
    const scroller = document.querySelector('#control-bar-scroll');
    const container = document.querySelector('.video-container');
    const visible = [...scroller.querySelectorAll('button')].filter((el) => {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
    });
    const unreachable = [];
    for (const el of visible) {
        el.scrollIntoView({block: 'nearest', inline: 'nearest'});
        const r = el.getBoundingClientRect();
        const s = scroller.getBoundingClientRect();
        const inside = r.left >= s.left - 1.5 && r.right <= s.right + 1.5;
        const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
        const hitSelf = hit === el || el.contains(hit);
        if (!inside || !hitSelf) unreachable.push({id: el.id, inside, hitSelf});
    }
    const rightMax = Math.max(...visible.map((el) => el.getBoundingClientRect().right));
    scroller.scrollLeft = 0;
    scroller.scrollLeft = scroller.scrollWidth;
    const moved = scroller.scrollLeft > 1;
    const last = visible[visible.length - 1];
    if (last) last.focus();
    const containerAfterFocus = container.scrollLeft;
    scroller.scrollLeft = 0;
    scroller.dispatchEvent(new WheelEvent('wheel', {deltaY: 120, bubbles: true, cancelable: true}));
    const wheelMoved = scroller.scrollLeft > 0;
    scroller.scrollLeft = 0;
    return {
        overflowX: getComputedStyle(scroller).overflowX,
        scrollable: scroller.scrollWidth > scroller.clientWidth + 2,
        dataScrollable: scroller.dataset.scrollable,
        rightMax: +rightMax.toFixed(1),
        unreachable,
        moved,
        containerAfterFocus,
        wheelMoved,
    };
}"""


@pytest.mark.parametrize(("width", "height"), [(width, 800) for width in DESKTOP_WIDTHS])
def test_control_bar_controls_are_reachable_at_961_1000_1024_1100_1200(
    page: Page, standalone_base_url: str, width: int, height: int
) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(standalone_base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)

    page.evaluate(
        """() => {
            const app = window.lookoutApp;
            app.closeDisplayMenu();
            app.switchToFocus(app.cameras[0], {autoStartLive: false, fetchTimeline: false});
            app.setPlayerMode('event');
            app.setControlsVisible(true);
        }"""
    )
    page.wait_for_timeout(200)

    result: dict[str, Any] = page.evaluate(REACHABILITY_PROBE)

    assert result["overflowX"] == "auto", result
    assert result["unreachable"] == [], result["unreachable"]
    assert result["rightMax"] <= width + 1, result
    assert result["dataScrollable"] == ("true" if result["scrollable"] else "false"), result
    if result["scrollable"]:
        assert result["moved"] is True, result
        assert result["wheelMoved"] is True, result
    assert result["containerAfterFocus"] == 0, result
