"""E2E: phone live view toolbar, chips, overlays, state, and lane (#271).

Every case routes a 5-camera catalog (2 Ring, 3 Wyze; all ``on_demand`` so no
WebRTC auto-start) and runs at 390x844 and 360x740.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

VIEWPORTS = ((390, 844), (360, 740))

CAMERAS: list[dict[str, Any]] = [
    {
        "id": "front-door",
        "name": "Front Door",
        "enabled": True,
        "icon": "🚪",
        "provider_badge": "ring",
        "camera_type": "ring",
        "stream_mode": "on_demand",
        "timestamp_overlay": True,
        "record_duration": 10,
        "continuous_recording_supported": False,
    },
    {
        "id": "backyard",
        "name": "Backyard",
        "enabled": True,
        "icon": "🌲",
        "provider_badge": "ring",
        "camera_type": "ring",
        "stream_mode": "on_demand",
        "timestamp_overlay": True,
        "record_duration": 10,
        "continuous_recording_supported": False,
        "ptz_enabled": True,
    },
    {
        "id": "office-cam",
        "name": "Office Cam",
        "enabled": True,
        "icon": "💼",
        "provider_badge": "wyze",
        "camera_type": "wyze",
        "stream_mode": "on_demand",
        "timestamp_overlay": True,
        "record_duration": 10,
        "continuous_recording_supported": True,
    },
    {
        "id": "mochi-crate-cam",
        "name": "Mochi Crate Cam",
        "enabled": True,
        "icon": "🐾",
        "provider_badge": "wyze",
        "camera_type": "wyze",
        "stream_mode": "on_demand",
        "timestamp_overlay": True,
        "record_duration": 10,
        "continuous_recording_supported": True,
    },
    {
        "id": "mochi-pan-cam",
        "name": "Mochi Pan Cam",
        "enabled": True,
        "icon": "🐶",
        "provider_badge": "wyze",
        "camera_type": "wyze",
        "stream_mode": "on_demand",
        "timestamp_overlay": True,
        "record_duration": 10,
        "continuous_recording_supported": True,
    },
]

TOOLBAR_PROBE = """() => {
  const seen = new Set();
  const items = [...document.querySelectorAll('.header-actions .btn, #grid-density-controls')]
    .filter((el) => !seen.has(el) && seen.add(el))
    .filter((el) => el.getBoundingClientRect().width > 0 && !el.closest('[hidden]'));
  const rows = {};
  items.forEach((el) => {
    const key = Math.round(el.getBoundingClientRect().y);
    (rows[key] = rows[key] || []).push(el);
  });
  const actions = document.querySelector('.header-actions');
  const buttons = items.filter((el) => el.classList.contains('btn'));
  const widths = buttons.map((el) => el.getBoundingClientRect().width);
  const heights = items.map((el) => el.getBoundingClientRect().height);
  return {
    overflow: actions.scrollWidth - actions.clientWidth,
    rows: Object.values(rows).map((row) => row.length),
    minHeight: Math.min(...heights),
    widthSpread: Math.max(...widths) - Math.min(...widths),
    gap: getComputedStyle(actions).gap,
    buttons: buttons.map((el) => {
      const rect = el.getBoundingClientRect();
      const pseudo = getComputedStyle(el, '::before');
      const hit = document.elementFromPoint(
        rect.x + rect.width / 2,
        rect.y + rect.height / 2
      );
      return {
        pseudoWidth: parseFloat(pseudo.width),
        pseudoHeight: parseFloat(pseudo.height),
        clientWidth: el.clientWidth,
        clientHeight: el.clientHeight,
        centred: hit === el || el.contains(hit),
      };
    }),
  };
}"""

CHIP_PROBE = """() => {
  const strip = document.querySelector('#switcher-container');
  const button = document.querySelector('#switcher-scroll-btn');
  return {
    scrollable: strip.dataset.scrollable,
    chevron: !button.hidden,
    scrollLeft: strip.scrollLeft,
    scrollWidth: strip.scrollWidth,
    clientWidth: strip.clientWidth,
  };
}"""

ACTIVE_CHIP_PROBE = """() => {
  const strip = document.querySelector('#switcher-container');
  const chip = strip.querySelector('.cam-tab.active');
  if (!chip) return { active: false, inside: false };
  const c = chip.getBoundingClientRect();
  const s = strip.getBoundingClientRect();
  return {
    active: true,
    inside: c.x >= s.x - 1 && c.right <= s.right + 1,
    chip: { x: c.x, right: c.right },
    strip: { x: s.x, right: s.right },
  };
}"""

FOCUS_CAMERA = """(id) => {
  const app = window.lookoutApp;
  const cam = app.cameras.find((c) => c.id === id);
  app.switchToFocus(cam, { autoStartLive: false, fetchTimeline: false });
}"""

OVERLAY_PROBE = """(id) => {
  const app = window.lookoutApp;
  const tile = document.querySelector('.camera-grid-tile[data-camera-id="' + id + '"]');
  tile.scrollIntoView({ block: 'center' });
  const record = app.liveGrid.streamPlayers.get(id);
  record.machine.transition('live');
  record.clockBadge.hidden = false;
  record.clockSpan.textContent = app.liveGrid._formatCurrentClock();
  record.tile.querySelector('.tile-menu-btn').click();
  app.liveGrid._revealTileControls(id, false);
  const box = (el) => {
    const b = el.getBoundingClientRect();
    return { x: b.x, y: b.y, right: b.right, bottom: b.bottom, w: b.width, h: b.height };
  };
  const clock = box(tile.querySelector('.tile-clock-badge'));
  const menu = box(tile.querySelector('.tile-menu'));
  const controls = box(tile.querySelector('.tile-stream-controls'));
  const stage = box(tile.querySelector('.tile-stage'));
  const badges = box(tile.querySelector('.tile-badges'));
  const overlap = (a, b) =>
    Math.max(0, Math.min(a.right, b.right) - Math.max(a.x, b.x)) *
    Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.y, b.y));
  const item = record.captureRecordItem;
  const itemRect = item.getBoundingClientRect();
  const hit = document.elementFromPoint(
    itemRect.x + itemRect.width / 2,
    itemRect.y + itemRect.height / 2
  );
  const inside = (r) =>
    r.x >= stage.x - 1 && r.right <= stage.right + 1 &&
    r.y >= stage.y - 1 && r.bottom <= stage.bottom + 1;
  return {
    clockText: tile.querySelector('.tile-clock-badge').textContent.trim(),
    streamState: tile.dataset.streamState,
    badge: tile.querySelector('.badge-status').textContent,
    overlaps: {
      clockMenu: overlap(clock, menu),
      menuControls: overlap(menu, controls),
      clockControls: overlap(clock, controls),
      headerClock: overlap(badges, clock),
      headerMenu: overlap(badges, menu),
    },
    insideStage: inside(clock) && inside(menu) && inside(controls),
    itemHeight: itemRect.height,
    itemHit: hit === item || item.contains(hit),
  };
}"""

STATE_PROBE = """() => {
  const cards = [...document.querySelectorAll('.camera-grid-tile')];
  const pill = document.querySelector('#connection-state-pill');
  return {
    cards: cards.map((tile) => ({
      badges: tile.querySelectorAll('.badge-status').length,
      streamState: tile.dataset.streamState,
      badge: tile.querySelector('.badge-status')?.textContent,
    })),
    pillScope: pill.dataset.scope,
    pillLabel: pill.getAttribute('aria-label'),
    bannerScope: document.querySelector('#ai-degraded-banner').dataset.scope,
    bannerInStage: Boolean(document.querySelector('.tile-stage #ai-degraded-banner')),
  };
}"""

DESKTOP_HEADER_PROBE = """() => {
  const visible = (el) => {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden' &&
      rect.width > 0 && rect.height > 0;
  };
  const brand = document.querySelector('.brand-section');
  const feed = document.querySelector('.connection-feed-label');
  const labels = [
    ...document.querySelectorAll('.app-header .btn, .app-header .connection-feed-label'),
  ]
    .filter(visible)
    .filter((el) => /(^|\\s)Events(\\s|$)/.test(el.textContent.trim()));
  return {
    brandText: brand.innerText.replace(/\\s+/g, ' ').trim(),
    feedVisible: visible(feed),
    eventsLabelCount: labels.length,
  };
}"""


def _serve(page: Page) -> None:
    body = json.dumps({"cameras": CAMERAS})

    def cameras(route: Any) -> None:
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/cameras", cameras)
    page.route("**/api/ws*", lambda route: route.abort())


def _open(page: Page, base_url: str, width: int, height: int) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function(
        "() => window.lookoutApp?.cameras.length === 5", timeout=15000
    )
    page.wait_for_timeout(400)


def test_toolbar_fits_without_overflow_or_lone_buttons(
    page: Page, standalone_base_url: str
) -> None:
    _serve(page)
    for width, height in VIEWPORTS:
        _open(page, standalone_base_url, width, height)
        probe: dict[str, Any] = page.evaluate(TOOLBAR_PROBE)

        assert probe["overflow"] <= 1, (width, probe)
        assert len(probe["rows"]) == 2, (width, probe)
        assert all(count >= 3 for count in probe["rows"]), (width, probe)
        assert probe["minHeight"] >= 44, (width, probe)
        assert probe["widthSpread"] <= 0.5, (width, probe)
        assert probe["gap"] == "4px", (width, probe)
        for button in probe["buttons"]:
            assert abs(button["pseudoWidth"] - button["clientWidth"]) <= 1, (
                width,
                button,
            )
            assert abs(button["pseudoHeight"] - button["clientHeight"]) <= 1, (
                width,
                button,
            )
            assert button["centred"] is True, (width, button)


def test_chip_strip_scroll_affordance_reveals_active_chip(
    page: Page, standalone_base_url: str
) -> None:
    _serve(page)
    for width, height in VIEWPORTS:
        _open(page, standalone_base_url, width, height)
        before: dict[str, Any] = page.evaluate(CHIP_PROBE)
        assert before["scrollable"] == "true", (width, before)
        assert before["chevron"] is True, (width, before)

        page.click("#switcher-scroll-btn")
        page.wait_for_timeout(300)
        after: dict[str, Any] = page.evaluate(CHIP_PROBE)
        assert after["scrollLeft"] > before["scrollLeft"], (width, before, after)

        page.evaluate(FOCUS_CAMERA, "mochi-pan-cam")
        page.wait_for_timeout(300)
        reveal: dict[str, Any] = page.evaluate(ACTIVE_CHIP_PROBE)
        assert reveal["active"] is True, (width, reveal)
        assert reveal["inside"] is True, (width, reveal)


def test_ring_live_overlays_do_not_collide(
    page: Page, standalone_base_url: str
) -> None:
    _serve(page)
    for width, height in VIEWPORTS:
        _open(page, standalone_base_url, width, height)
        probe: dict[str, Any] = page.evaluate(OVERLAY_PROBE, "backyard")

        assert probe["streamState"] == "live", (width, probe)
        assert probe["badge"] == "Live", (width, probe)
        assert all(value == 0 for value in probe["overlaps"].values()), (width, probe)
        assert probe["insideStage"] is True, (width, probe)
        assert probe["itemHeight"] >= 44, (width, probe)
        assert probe["itemHit"] is True, (width, probe)


def test_ring_card_exposes_one_stream_state(
    page: Page, standalone_base_url: str
) -> None:
    _serve(page)
    for width, height in VIEWPORTS:
        _open(page, standalone_base_url, width, height)
        state: dict[str, Any] = page.evaluate(STATE_PROBE)

        assert state["cards"], (width, state)
        for card in state["cards"]:
            assert card["badges"] == 1, (width, card)
            assert card["streamState"] in {"live", "reconnecting", "offline"}, (
                width,
                card,
            )
            if card["badge"] == "Live":
                assert card["streamState"] == "live", (width, card)

        assert state["pillScope"] == "events", (width, state)
        assert str(state["pillLabel"]).startswith("Event feed:"), (width, state)
        assert state["bannerScope"] == "ai", (width, state)
        assert state["bannerInStage"] is False, (width, state)

        overlay: dict[str, Any] = page.evaluate(OVERLAY_PROBE, "backyard")
        assert "LIVE" not in overlay["clockText"].upper(), (width, overlay)
        assert re.search(r"\d{2}:\d{2}:\d{2}", overlay["clockText"]), (
            width,
            overlay,
        )
        assert overlay["streamState"] == "live", (width, overlay)
        assert overlay["badge"] == "Live", (width, overlay)


def test_ring_scrubber_is_events_only_and_wyze_keeps_continuous(
    page: Page, standalone_base_url: str
) -> None:
    _serve(page)
    for width, height in VIEWPORTS:
        _open(page, standalone_base_url, width, height)

        page.evaluate(FOCUS_CAMERA, "front-door")
        page.wait_for_timeout(300)
        ring = page.evaluate(
            """() => ({
              text: document.querySelector('#scrubber-container').innerText,
              mode: document.querySelector('.timeline-scrubber')?.dataset.laneMode,
              lane: Boolean(document.querySelector('.sd-coverage-lane')),
            })"""
        )
        assert "Events Timeline" in ring["text"], (width, ring)
        assert "24-Hour Continuous Scrubber" not in ring["text"], (width, ring)
        assert ring["mode"] == "events", (width, ring)
        assert ring["lane"] is False, (width, ring)

        page.evaluate(FOCUS_CAMERA, "office-cam")
        page.wait_for_timeout(300)
        wyze = page.evaluate(
            """() => ({
              text: document.querySelector('#scrubber-container').innerText,
              mode: document.querySelector('.timeline-scrubber')?.dataset.laneMode,
            })"""
        )
        assert "24-Hour Continuous Scrubber" in wyze["text"], (width, wyze)
        assert wyze["mode"] == "continuous", (width, wyze)


def test_desktop_header_does_not_show_the_phone_feed_label(
    page: Page, standalone_base_url: str
) -> None:
    """Desktop preservation: the phone-only Events label never leaks upward."""
    _serve(page)
    _open(page, standalone_base_url, 1472, 900)
    probe: dict[str, Any] = page.evaluate(DESKTOP_HEADER_PROBE)

    assert "Events" not in probe["brandText"], probe
    assert probe["feedVisible"] is False, probe
    assert probe["eventsLabelCount"] <= 1, probe
