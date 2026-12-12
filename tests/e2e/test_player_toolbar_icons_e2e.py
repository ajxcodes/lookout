"""TR-10…TR-13: real geometry for the shared player toolbar icons (#285).

The event player, the focus/live player, and the recordings browser are
measured at 390x844, 360x740, and 1280x900: 44 px squares with a full-box
glyph on touch widths, 32 px targets on desktop, and no state reflow.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

CAMERA = "front-porch"

GEOMETRY_PROBE = """() => {
  const bar = document.querySelector('#focus-control-overlay');
  const scroller = document.querySelector('#control-bar-scroll');
  const visible = [...scroller.querySelectorAll('button')].filter((el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.display !== 'none'
      && s.visibility !== 'hidden' && !el.closest('[hidden]');
  });
  const rows = visible.map((el) => {
    el.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const r = el.getBoundingClientRect();
    const pseudo = getComputedStyle(el, '::before');
    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    const style = getComputedStyle(el);
    return {
      id: el.id,
      x: r.x,
      width: r.width,
      height: r.height,
      clientWidth: el.clientWidth,
      clientHeight: el.clientHeight,
      glyphWidth: parseFloat(pseudo.width) || 0,
      glyphHeight: parseFloat(pseudo.height) || 0,
      centred: hit === el || el.contains(hit),
      alignItems: style.alignItems,
      justifyContent: style.justifyContent,
    };
  });
  return {
    barHeight: bar.getBoundingClientRect().height,
    overflow: document.documentElement.scrollWidth - window.innerWidth,
    rows,
  };
}"""


def _single_camera(configured_server: dict[str, Any]) -> None:
    cfg = configured_server["app"].state.config
    cfg.cameras = [cam for cam in cfg.cameras if cam.id == CAMERA]


def _seed_segments(configured_server: dict[str, Any]) -> str:
    day = (datetime.now().astimezone() - timedelta(days=1)).date().isoformat()
    env = configured_server["env"]
    media = Path(env["media_dir"]) / CAMERA / "evt-001.mp4"
    payload = media.read_bytes()
    camera_dir = Path(env["storage_dir"]) / "continuous" / CAMERA
    camera_dir.mkdir(parents=True, exist_ok=True)
    for hour in (0, 6, 12):
        (camera_dir / f"{day}_{hour:02d}-00-00.mp4").write_bytes(payload)
    cfg = configured_server["app"].state.config
    cfg.continuous_recording.enabled = True
    cfg.continuous_recording.segment_seconds = 3600
    return day


def _open_viewer(page: Page, base_url: str, width: int, height: int) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    page.wait_for_timeout(200)


def _focus_live(page: Page) -> None:
    page.evaluate(
        "() => { const app = window.lookoutApp;"
        " app.switchToFocus(app.cameras[0], {autoStartLive: false, fetchTimeline: false});"
        " app.revealControls(); app.disarmControlsIdleTimer(); }"
    )
    page.wait_for_function(
        "() => { const el = document.querySelector('#focus-control-overlay');"
        " return el && !el.classList.contains('controls-hidden')"
        " && getComputedStyle(el).visibility !== 'hidden'; }",
        timeout=5000,
    )
    page.wait_for_timeout(200)


def _show_controls(page: Page) -> None:
    page.evaluate(
        "() => { window.lookoutApp.revealControls(); window.lookoutApp.disarmControlsIdleTimer(); }"
    )
    page.wait_for_function(
        "() => { const el = document.querySelector('#focus-control-overlay');"
        " return el && !el.classList.contains('controls-hidden')"
        " && getComputedStyle(el).visibility !== 'hidden'; }",
        timeout=5000,
    )
    page.wait_for_timeout(100)


def _play_event(page: Page) -> None:
    page.locator('.event-card[data-event-id="evt-001"]').click()
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id === 'evt-001'",
        timeout=15000,
    )
    _show_controls(page)


def _geometry(page: Page) -> dict[str, Any]:
    return page.evaluate(GEOMETRY_PROBE)


def _boxes(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
          const bar = document.querySelector('#focus-control-overlay');
          const scroller = document.querySelector('#control-bar-scroll');
          const visible = [...scroller.querySelectorAll('button')].filter((el) => {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.display !== 'none'
              && s.visibility !== 'hidden' && !el.closest('[hidden]');
          });
          return {
            barHeight: bar.getBoundingClientRect().height,
            rows: visible.map((el) => {
              const r = el.getBoundingClientRect();
              return {id: el.id, x: r.x, width: r.width, height: r.height};
            }),
          };
        }"""
    )


@pytest.mark.parametrize(("width", "height"), [(390, 844), (360, 740)])
def test_phone_toolbar_targets_are_44px_squares_and_centred(
    page: Page, configured_server: dict[str, Any], width: int, height: int
) -> None:
    _open_viewer(page, str(configured_server["standalone_base_url"]), width, height)
    _focus_live(page)

    geometry = _geometry(page)
    rows = geometry["rows"]
    assert rows, geometry
    assert geometry["overflow"] <= 1, geometry
    assert abs(geometry["barHeight"] - 44) <= 1, geometry

    for row in rows:
        assert abs(row["width"] - 44) <= 0.5, row
        assert abs(row["height"] - 44) <= 0.5, row
        assert abs(row["glyphWidth"] - row["clientWidth"]) <= 1, row
        assert abs(row["glyphHeight"] - row["clientHeight"]) <= 1, row
        assert row["centred"], row

    assert len({round(row["width"], 1) for row in rows}) == 1, rows


def test_pause_state_and_maximize_do_not_shift_the_bar(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _single_camera(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]), 1280, 900)
    _play_event(page)

    before = _boxes(page)
    page.evaluate(
        "() => { const app = window.lookoutApp;"
        " app.eventPaused = !app.eventPaused; app.updatePlayerButtons(); }"
    )
    page.wait_for_timeout(100)
    after = _boxes(page)
    assert abs(after["barHeight"] - before["barHeight"]) <= 0.5, (before, after)
    for old, new in zip(before["rows"], after["rows"], strict=True):
        assert old["id"] == new["id"], (old, new)
        assert abs(old["x"] - new["x"]) <= 0.5, (old, new)
        assert abs(old["width"] - new["width"]) <= 0.5, (old, new)

    page.set_viewport_size({"width": 390, "height": 844})
    _show_controls(page)
    page.wait_for_timeout(350)
    before = _boxes(page)
    page.evaluate(
        "() => { const app = window.lookoutApp;"
        " app.eventPaused = !app.eventPaused; app.updatePlayerButtons(); }"
    )
    page.wait_for_timeout(100)
    after = _boxes(page)
    assert abs(after["barHeight"] - before["barHeight"]) <= 0.5, (before, after)
    for old, new in zip(before["rows"], after["rows"], strict=True):
        assert old["id"] == new["id"], (old, new)
        assert abs(old["x"] - new["x"]) <= 0.5, (old, new)
        assert abs(old["width"] - new["width"]) <= 0.5, (old, new)

    page.evaluate("() => { window.lookoutApp.toggleMaximize(); }")
    page.wait_for_timeout(150)
    page.evaluate("() => { window.lookoutApp.toggleMaximize(); }")
    page.wait_for_timeout(150)
    _show_controls(page)
    restored = _boxes(page)
    assert abs(restored["barHeight"] - before["barHeight"]) <= 0.5, (before, restored)
    for old, new in zip(before["rows"], restored["rows"], strict=True):
        assert old["id"] == new["id"], (old, new)
        assert abs(old["x"] - new["x"]) <= 0.5, (old, new)
        assert abs(old["width"] - new["width"]) <= 0.5, (old, new)


def test_desktop_toolbar_targets_are_32px_and_centred(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _open_viewer(page, str(configured_server["standalone_base_url"]), 1280, 900)
    _focus_live(page)

    geometry = _geometry(page)
    rows = geometry["rows"]
    assert rows, geometry
    assert geometry["overflow"] <= 1, geometry
    assert 32 <= geometry["barHeight"] <= 48, geometry
    assert len({round(row["height"], 1) for row in rows}) == 1, rows

    for row in rows:
        assert abs(row["height"] - 32) <= 0.5, row
        assert row["alignItems"] == "center", row
        assert row["justifyContent"] == "center", row

    assert page.locator("#maximize-btn").text_content().strip() == "⤢ Maximize"


@pytest.mark.parametrize(
    ("width", "height", "target", "min_export"),
    [(390, 844, 44, 44), (360, 740, 44, 44), (1280, 900, 32, 32)],
)
def test_recordings_toolbar_uses_the_shared_target_size(
    page: Page,
    configured_server: dict[str, Any],
    width: int,
    height: int,
    target: int,
    min_export: int,
) -> None:
    _single_camera(configured_server)
    day = _seed_segments(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]), width, height)

    page.locator("#recordings-tab").click()
    page.wait_for_selector("#recordings-camera", timeout=15000)
    page.locator("#recordings-day").fill(day)
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_selector(".recording-segment", timeout=15000)
    page.wait_for_timeout(200)

    for label in ("Previous day", "Next day"):
        button = page.locator(f'.recordings-toolbar button[aria-label="{label}"]')
        box = button.bounding_box()
        assert box is not None, label
        assert abs(box["width"] - target) <= 0.5, (label, box)
        assert abs(box["height"] - target) <= 0.5, (label, box)
        style = button.evaluate(
            "(el) => ({alignItems: getComputedStyle(el).alignItems,"
            " justifyContent: getComputedStyle(el).justifyContent})"
        )
        assert style == {"alignItems": "center", "justifyContent": "center"}, style

    export = page.locator("#recordings-export-btn")
    export_box = export.bounding_box()
    assert export_box is not None
    assert export_box["height"] >= min_export - 0.5, export_box
    assert page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1
