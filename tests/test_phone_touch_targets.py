"""TR-1…TR-4: phone touch targets, event action column, and overflow guards (#237)."""

import re
from pathlib import Path

CSS = Path("src/lookout/adapters/web/static/css/viewer.css")
TIMELINE = Path("src/lookout/adapters/web/static/js/components/timeline.js")


def _media_blocks(css: str, condition: str) -> list[str]:
    """Return the body of every ``@media (<condition>)`` block."""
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


def _rules(block: str) -> list[tuple[set[str], str]]:
    """Return ``(selector set, body)`` for every rule inside a block."""
    return [
        ({part.strip() for part in match.group(1).split(",")}, match.group(2))
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", block)
    ]


def _find_rule(blocks: list[str], selector: str) -> str:
    """Return the last matching rule body (the one the cascade applies)."""
    found = None
    for block in blocks:
        for match in re.finditer(rf"(?m)^\s*{re.escape(selector)}\s*\{{([^{{}}]*)\}}", block):
            found = match.group(1)
    assert found is not None, f"missing rule for {selector} in the phone blocks"
    return found


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


def test_phone_block_gives_key_actions_44px() -> None:
    """TR-1 (AC1): the five key actions get a real 44x44 phone box."""
    css = CSS.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 640px")
    narrow = _media_blocks(css, "max-width: 480px")

    key_selectors = {".tile-menu-btn", ".btn-icon-bookmark", ".btn-icon-delete"}
    group_body = None
    for block in phone:
        for selectors, body in _rules(block):
            if key_selectors <= selectors:
                group_body = body
                break
        if group_body is not None:
            break
    assert group_body is not None, "missing the tile/bookmark/delete phone rule"
    assert "min-width: 44px" in group_body
    assert "min-height: 44px" in group_body

    reveal = _find_rule(phone, ".focus-reveal-controls")
    assert "width: 44px" in reveal
    assert "height: 44px" in reveal

    assert any(
        ".header-actions .btn" in selectors and "width: 44px" in body and "height: 44px" in body
        for block in narrow
        for selectors, body in _rules(block)
    ), "the supplementary 480 block must grow header actions to 44x44"


def test_secondary_phone_controls_meet_24px() -> None:
    """TR-2 (AC1): secondary controls stay at or above the 24x24 minimum."""
    css = CSS.read_text(encoding="utf-8")
    phone = _media_blocks(css, "max-width: 640px")

    assert "min-height: 32px" in _find_rule(phone, ".filter-chip")
    assert "min-height: 32px" in _find_rule(phone, ".event-date-btn")
    assert "min-height: 44px" in _find_rule(phone, ".event-search-input")
    assert "min-height: 44px" in _find_rule(phone, "#grid-density-select")


def test_event_card_actions_use_class_and_clear_gap() -> None:
    """TR-3 (AC1): the card action column is class-styled with an 8px gap."""
    timeline = TIMELINE.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")

    assert 'class="event-card-actions"' in timeline
    assert 'style="display:flex;flex-direction:column;gap:4px;align-self:center;"' not in timeline

    body = _rule(css, ".event-card-actions")
    assert "display: flex" in body
    assert "flex-direction: column" in body
    assert "gap: var(--space-2)" in body


def test_phone_layout_preserves_header_wrap_and_no_overflow_mask() -> None:
    """TR-4 (AC4): header wrapping survives and no overflow-x mask is added."""
    css = CSS.read_text(encoding="utf-8")

    assert "flex-wrap: wrap" in _rule(css, ".app-header")
    header_actions = _rule(css, ".header-actions")
    assert "flex-wrap: wrap" in header_actions
    assert "min-width: 0" in header_actions

    for selector in ("html", "body"):
        for match in re.finditer(rf"(?m)^{selector}\s*\{{([^{{}}]*)\}}", css):
            assert "overflow-x: hidden" not in match.group(1), selector
