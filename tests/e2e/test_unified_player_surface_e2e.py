"""E2E: event, segment, story, and live share one player surface (#284).

TR-7 to TR-11 cover the shared media element and control contract, the
declarative mode boundary, the keyboard/focus map, deep links, and the phone
layout regression guard.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

CAMERA = "front-porch"


def _single_camera(configured_server: dict[str, Any]) -> None:
    """The shared-surface count is only meaningful with one camera catalog.

    A one-camera install lands directly on the focus stage, so the hidden grid
    never builds a second set of media elements beside the shared player.
    """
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


def _seed_story(configured_server: dict[str, Any]) -> dict[str, Any]:
    event = configured_server["repository"]._events["evt-001"]
    start = event.timestamp
    story = {
        "version": 1,
        "summary": "A courier entered, paused, and left.",
        "timeline": [
            {
                "at": (start + timedelta(seconds=2)).isoformat(),
                "action": "enters",
                "entity": "courier",
                "zone_id": "porch",
            },
            {
                "at": (start + timedelta(seconds=6)).isoformat(),
                "action": "pauses",
                "entity": "courier",
            },
            {
                "at": (start + timedelta(seconds=9)).isoformat(),
                "action": "leaves",
                "entity": "courier",
            },
        ],
        "window": {
            "start": start.isoformat(),
            "end": (start + timedelta(seconds=10)).isoformat(),
            "duration_seconds": 10.0,
        },
    }
    event.metadata["story"] = story
    return story


SURFACE_PROBE = """() => {
  const container = document.querySelector('#video-container');
  const shown = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden'
      && el.getBoundingClientRect().width > 0;
  };
  return {
    videos: document.querySelectorAll('video').length,
    mode: container.dataset.mode,
    kind: container.dataset.sourceKind,
    seek: shown('#player-seek'),
    speed: shown('#speed-1x'),
    download: shown('#download-btn'),
    story: shown('#player-story-btn'),
    liveBadge: shown('#live-status-badge'),
    capture: shown('#capture-snapshot-btn'),
    startLive: shown('#start-live-btn'),
  };
}"""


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


def _surface(page: Page) -> dict[str, Any]:
    return page.evaluate(SURFACE_PROBE)


def _open_viewer(page: Page, base_url: str) -> None:
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    page.wait_for_selector('.event-card[data-event-id="evt-001"]', timeout=45000)
    page.wait_for_timeout(200)


def _play_event(page: Page) -> None:
    page.locator('.event-card[data-event-id="evt-001"]').click()
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id === 'evt-001'",
        timeout=15000,
    )


def _open_recordings(page: Page, day: str) -> None:
    page.locator("#recordings-tab").click()
    page.locator("#recordings-day").fill(day)
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_selector(".recording-segment", timeout=15000)


def test_same_surface_for_event_segment_and_story(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _single_camera(configured_server)
    day = _seed_segments(configured_server)
    _seed_story(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))

    _play_event(page)
    _show_controls(page)
    event = _surface(page)
    assert event["videos"] == 1, event
    assert event["mode"] == "event" and event["kind"] == "event", event
    assert event["seek"] and event["speed"] and event["download"], event

    page.locator('.event-card[data-event-id="evt-001"] .event-story-play').click()
    page.wait_for_function(
        "() => !document.querySelector('#player-story-panel').hidden",
        timeout=15000,
    )
    _show_controls(page)
    story = _surface(page)
    assert story["videos"] == 1, story
    assert story["kind"] == "story", story
    assert story["seek"] and story["speed"] and story["download"], story

    _open_recordings(page, day)
    page.locator(".recording-segment").first.click()
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id.startsWith('continuous-')",
        timeout=15000,
    )
    _show_controls(page)
    segment = _surface(page)
    assert segment["videos"] == 1, segment
    assert segment["kind"] == "segment", segment
    assert segment["seek"] and segment["speed"] and segment["download"], segment
    assert not segment["story"], segment


def test_live_mode_hides_recorded_controls_and_shows_live_only_actions(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _single_camera(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))
    page.evaluate(
        "() => window.lookoutApp.switchToFocus(window.lookoutApp.cameras[0],"
        " { autoStartLive: false, fetchTimeline: false })"
    )
    page.wait_for_function(
        "() => document.querySelector('#video-container').dataset.mode === 'live'",
        timeout=15000,
    )
    _show_controls(page)
    live = _surface(page)
    assert live["videos"] == 1, live
    assert not live["speed"] and not live["download"] and not live["seek"], live
    assert not live["story"], live
    assert live["capture"] and live["liveBadge"], live

    _open_viewer(page, str(configured_server["standalone_base_url"]))
    _play_event(page)
    _show_controls(page)
    event = _surface(page)
    assert not event["liveBadge"] and not event["capture"], event
    expect(page.locator("#start-live-btn")).to_be_hidden()


def test_keyboard_and_focus_contract_on_the_shared_surface(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _single_camera(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))
    _play_event(page)

    assert page.evaluate("() => document.activeElement && document.activeElement.id") == (
        "video-surface"
    )
    page.locator("#video-surface").focus()
    page.evaluate(
        """() => {
          const video = window.lookoutApp.playerVideo;
          video.pause();
          video.currentTime = 0;
          video.volume = 0.5;
        }"""
    )
    start_scroll = page.evaluate("() => window.scrollY")

    for key in ("ArrowRight", "Home", "End", "ArrowUp", "ArrowDown"):
        page.keyboard.press(key)
        assert page.evaluate("() => document.activeElement && document.activeElement.id") == (
            "video-surface"
        )
        assert page.evaluate("() => window.scrollY") == start_scroll

    assert abs(page.evaluate("() => window.lookoutApp.playerVideo.volume") - 0.5) < 1e-6

    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement && document.activeElement.id") != (
        "video-surface"
    )

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.evaluate(
        """() => {
          const video = window.lookoutApp.playerVideo;
          video.pause();
          video.currentTime = 0;
        }"""
    )
    page.keyboard.press("ArrowRight")
    assert page.evaluate("() => window.lookoutApp.playerVideo.currentTime") == 0


def test_deep_links_open_the_right_media(page: Page, configured_server: dict[str, Any]) -> None:
    _single_camera(configured_server)
    day = _seed_segments(configured_server)
    base = str(configured_server["standalone_base_url"])
    page.set_viewport_size({"width": 1280, "height": 900})

    page.goto(f"{base}/?event=evt-001", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id === 'evt-001'",
        timeout=30000,
    )
    assert _surface(page)["kind"] == "event"

    segment_path = f"continuous/{CAMERA}/{day}_12-00-00.mp4"
    page.goto(
        f"{base}/?camera={CAMERA}&day={day}&segment={segment_path}",
        wait_until="domcontentloaded",
        timeout=60000,
    )
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id.startsWith('continuous-')",
        timeout=30000,
    )
    linked = _surface(page)
    assert linked["kind"] == "segment", linked
    media_uri = page.evaluate("() => window.lookoutApp.currentEventItem.media_uri")
    assert "12-00-00" in media_uri
    assert "segment=" in page.evaluate("() => window.location.search")

    _open_viewer(page, base)
    _open_recordings(page, day)
    page.locator(".recording-segment").first.click()
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.id.startsWith('continuous-')",
        timeout=15000,
    )
    assert "segment=" in page.evaluate("() => window.location.search")


def test_phone_layout_and_control_bar_do_not_regress(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _single_camera(configured_server)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(
        str(configured_server["standalone_base_url"]),
        wait_until="domcontentloaded",
        timeout=60000,
    )
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

    page.evaluate(
        "() => window.lookoutApp.switchToFocus(window.lookoutApp.cameras[0],"
        " { autoStartLive: false, fetchTimeline: false })"
    )
    page.wait_for_function(
        "() => document.querySelector('#video-container').dataset.mode === 'live'",
        timeout=15000,
    )
    page.wait_for_timeout(200)

    probe = page.evaluate(
        """() => {
          const bar = document.querySelector('#focus-control-overlay');
          const scroller = document.querySelector('#control-bar-scroll');
          const visible = [...scroller.querySelectorAll('button')].filter((el) => {
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0
              && style.display !== 'none' && style.visibility !== 'hidden';
          });
          const unreachable = [];
          for (const el of visible) {
            el.scrollIntoView({block: 'nearest', inline: 'nearest'});
            const rect = el.getBoundingClientRect();
            const strip = scroller.getBoundingClientRect();
            if (rect.left < strip.left - 1.5 || rect.right > strip.right + 1.5) {
              unreachable.push(el.id);
            }
          }
          return {
            barHeight: Math.round(bar.getBoundingClientRect().height),
            overflow: document.documentElement.scrollWidth - window.innerWidth,
            scrollable: scroller.scrollWidth > scroller.clientWidth + 2,
            dataScrollable: scroller.dataset.scrollable,
            unreachable,
          };
        }"""
    )
    assert probe["overflow"] <= 1, probe
    assert abs(probe["barHeight"] - 44) <= 1, probe
    assert probe["dataScrollable"] == ("true" if probe["scrollable"] else "false"), probe
    assert probe["unreachable"] == [], probe
