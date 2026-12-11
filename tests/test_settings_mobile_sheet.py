"""TR-10/TR-11: phone settings sheet and tab scroll affordance (#237)."""

import re
from pathlib import Path

CSS = Path("src/lookout/adapters/web/static/css/viewer.css")
MODAL = Path("src/lookout/adapters/web/static/js/components/settings-modal.js")


def _media_blocks(css: str, condition: str) -> list[str]:
    blocks: list[str] = []
    marker = f"@media ({condition})"
    pos = 0
    while True:
        idx = css.find(marker, pos)
        if idx == -1:
            break
        brace = css.find("{", idx)
        depth = 0
        end = brace
        for i in range(brace, len(css)):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        blocks.append(css[brace + 1 : end])
        pos = end + 1
    return blocks


def _find_rule(blocks: list[str], selector: str) -> str:
    """Return the last matching rule body (the one the cascade applies)."""
    found = None
    for block in blocks:
        for match in re.finditer(rf"(?m)^\s*{re.escape(selector)}\s*\{{([^{{}}]*)\}}", block):
            found = match.group(1)
    assert found is not None, f"missing rule for {selector} in the phone blocks"
    return found


def test_settings_sheet_fills_phone_viewport() -> None:
    """TR-10 (AC3): a full-height, internally scrolling settings sheet."""
    css = CSS.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 640px")

    box = _find_rule(phone, "#settings-modal .modal-box")
    assert "height: 100vh" in box
    assert "height: 100dvh" in box
    assert "max-height: none" in box
    assert "width: 100%" in box
    assert "border-radius: 0" in box

    body = _find_rule(phone, "#settings-modal .modal-body")
    assert "flex: 1 1 auto" in body
    assert "min-height: 0" in body
    assert "overflow-y: auto" in body
    assert "overscroll-behavior: contain" in body

    tab = _find_rule(phone, "#settings-modal .settings-tab")
    assert "min-height: 44px" in tab

    scrollbar = _find_rule(phone, "#settings-modal .settings-nav::-webkit-scrollbar")
    assert "height: 6px" in scrollbar


def test_settings_nav_scroll_affordance_and_active_tab_visibility() -> None:
    """TR-11 (AC3): data-scrollable fade plus active-tab scroll-into-view."""
    modal = MODAL.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")

    assert "_syncNavAffordance()" in modal
    assert "Number.isFinite(Number(nav.scrollWidth))" in modal
    assert "Number.isFinite(Number(nav.clientWidth))" in modal
    assert (
        'nav.dataset.scrollable = nav.scrollWidth > nav.clientWidth + 2 ? "true" : "false";'
        in modal
    )

    assert 'typeof active.scrollIntoView === "function"' in modal
    assert 'active.scrollIntoView({ block: "nearest", inline: "center" })' in modal

    # The resize re-measure is coalesced so a drag cannot thrash the DOM.
    assert "clearTimeout(navResizeTimer)" in modal
    assert "setTimeout(" in modal

    match = re.search(
        r'(?m)^\s*#settings-modal \.settings-nav\[data-scrollable="true"\]\s*\{([^{}]*)\}',
        css,
    )
    assert match, "missing the scrollable settings-nav fade rule"
    assert "mask-image" in match.group(1)
    assert "linear-gradient" in match.group(1)
