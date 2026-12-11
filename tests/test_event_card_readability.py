"""TR-8: event cards fit the 320 px drawer and keep their camera tag readable."""

import re
from pathlib import Path

CSS = Path("src/lookout/adapters/web/static/css/viewer.css")
TIMELINE = Path("src/lookout/adapters/web/static/js/components/timeline.js")


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


def test_event_summary_wraps_instead_of_ellipsis() -> None:
    css = CSS.read_text(encoding="utf-8")
    summary = _rule(css, ".event-summary")
    assert "white-space: normal" in summary
    assert "overflow-wrap: anywhere" in summary
    assert "text-overflow: ellipsis" not in summary
    assert "white-space: nowrap" not in summary
    # Reading the summary must not depend on a hover-only tooltip.
    assert 'title="${evt.summary || ""}"' not in TIMELINE.read_text(encoding="utf-8")


def test_event_camera_tag_stays_on_one_line() -> None:
    css = CSS.read_text(encoding="utf-8")
    assert "white-space: nowrap" in _rule(css, ".event-camera-tag")
    assert "flex-wrap: wrap" in _rule(css, ".event-header-row")
    assert "text-overflow: ellipsis" in _rule(css, ".event-camera-name")


def test_event_card_geometry_rules_fit_narrow_drawer() -> None:
    """TR-8: every card child can shrink at the 320 px events-panel width."""
    css = CSS.read_text(encoding="utf-8")
    assert "minmax(0, 1fr)" in _rule(css, ".event-card")
    assert "min-width: 0" in _rule(css, ".event-info")
    assert "min-width: 0" in _rule(css, ".event-header-row")
    camera_tag = _rule(css, ".event-camera-tag")
    assert "max-width: 100%" in camera_tag
    assert "overflow: hidden" in camera_tag
    assert "text-overflow: ellipsis" in _rule(css, ".event-camera-name")
