"""TR-1…TR-7: compact camera chips plus the searchable Cameras menu.

Source-level guards keep the switcher contract explicit and deterministic:
chips carry icon/name/count/health only, provider and stream details move into
the header-anchored Cameras menu, Grid and Focus expose different ARIA states,
camera counts stay server aggregates, and the DOM harness exercises the whole
surface headlessly.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
CSS_DIR = STATIC / "css"
JS_DIR = STATIC / "js"

INDEX = STATIC / "index.html"
SWITCHER = JS_DIR / "components/switcher.js"
MENU = JS_DIR / "components/cameras-menu.js"
APP = JS_DIR / "app.js"
VIEWER_CSS = CSS_DIR / "viewer.css"


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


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


def test_compact_chips_render_icon_name_count_without_provider_or_stream_badges() -> None:
    switcher_js = SWITCHER.read_text(encoding="utf-8")
    menu_js = MENU.read_text(encoding="utf-8")

    assert "badge-provider" not in switcher_js
    assert "badge-stream" not in switcher_js
    assert "badge-provider" in menu_js
    assert "badge-stream" in menu_js


def test_chip_title_and_aria_label_keep_provider_stream_and_count_details() -> None:
    switcher_js = SWITCHER.read_text(encoding="utf-8")
    menu_js = MENU.read_text(encoding="utf-8")

    assert "cameraDetailTitle(cam, count)" in switcher_js
    assert "tab.title = detail" in switcher_js
    assert 'tab.setAttribute("aria-label"' in switcher_js

    match = re.search(
        r"export function cameraDetailTitle\(cam, count\)\s*\{(.*?)\n\}", menu_js, re.S
    )
    assert match, "missing cameraDetailTitle(cam, count)"
    body = match.group(1)
    assert "providerLabel(cam)" in body
    assert "streamLabel(cam)" in body
    assert "events" in body


def test_cameras_menu_markup_exposes_search_bulk_actions_and_status() -> None:
    html = INDEX.read_text(encoding="utf-8")

    for needle in (
        'id="cameras-menu-btn"',
        'id="cameras-menu"',
        'id="cameras-menu-search"',
        'id="cameras-menu-select-all"',
        'id="cameras-menu-select-none"',
        'id="cameras-menu-list"',
        'id="cameras-menu-empty"',
    ):
        assert html.count(needle) == 1, needle

    trigger_start = html.index('id="cameras-menu-btn"')
    panel_start = html.index('id="cameras-menu"')
    trigger = html[trigger_start - 220 : panel_start]
    assert 'aria-controls="cameras-menu"' in trigger
    assert 'aria-expanded="false"' in trigger

    panel = html[panel_start : html.index('id="open-settings-btn"')]
    assert "hidden" in panel.split(">")[0]
    assert 'role="dialog"' in panel


def test_grid_and_focus_chip_states_are_distinct_and_accessible() -> None:
    switcher_js = SWITCHER.read_text(encoding="utf-8")
    menu_js = MENU.read_text(encoding="utf-8")

    assert '"aria-pressed"' in switcher_js
    assert '"aria-current"' in switcher_js
    assert '"is-selected"' in switcher_js
    assert '"active"' in switcher_js

    for needle in ('role="checkbox"', 'role="radio"', '"group"', '"radiogroup"'):
        assert needle in menu_js, needle
    # The literals above document a real assignment, not just a comment.
    assert 'row.setAttribute("role", isFocus ? "radio" : "checkbox")' in menu_js


def test_cameras_menu_css_keeps_chips_compact_and_list_scrollable() -> None:
    css = VIEWER_CSS.read_text(encoding="utf-8")

    tab = _rule(css, ".cam-tab")
    assert "max-width" in tab
    assert "overflow: hidden" in tab
    assert "flex-shrink: 0" in tab

    name = _rule(css, ".cam-tab .cam-name")
    assert "min-width: 0" in name

    assert "overflow-y: auto" in _rule(css, ".cameras-menu-list")
    phone = "\n".join(_media_blocks(css, "max-width: 480px"))
    assert ".cameras-menu" in phone


def test_camera_counts_are_server_aggregates_for_chips_and_menu() -> None:
    switcher_js = SWITCHER.read_text(encoding="utf-8")
    menu_js = MENU.read_text(encoding="utf-8")

    assert "this.eventCounts[cam.id]" in switcher_js
    assert "this.eventCounts[cam.id]" in menu_js
    assert "event_count" not in switcher_js
    assert "event_count" not in menu_js
    assert "api/events/camera-counts" in APP.read_text(encoding="utf-8")


def test_cameras_menu_dom_harness_passes(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the Cameras menu DOM harness")
    harness = Path(__file__).parent / "js" / "cameras_menu_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "OK compact chips" in proc.stdout
