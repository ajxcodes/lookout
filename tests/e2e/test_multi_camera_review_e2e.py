"""TR-15…TR-19: synchronized multi-camera review in a real browser."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

FRONT = "front-porch"
BACK = "backyard"
RING = "laneway"


def _day() -> str:
    return (datetime.now().astimezone() - timedelta(days=1)).date().isoformat()


def _seed(server: dict[str, Any], camera: str, clocks: tuple[str, ...]) -> str:
    day = _day()
    base = Path(server["env"]["storage_dir"])
    camera_dir = base / "continuous" / camera
    camera_dir.mkdir(parents=True, exist_ok=True)
    for clock in clocks:
        (camera_dir / f"{day}_{clock.replace(':', '-')}.mp4").write_bytes(
            b"\x00\x00\x00\x18ftypmp42fake-segment"
        )
    config = server["app"].state.config
    config.continuous_recording.enabled = True
    config.continuous_recording.segment_seconds = 60
    return day


def _add_ring(server: dict[str, Any]) -> None:
    from lookout.config.schema import CameraConfig

    server["app"].state.config.cameras.append(
        CameraConfig(id=RING, name="Laneway", stream_url="ring://1", provider="ring")
    )


def _select_cameras(page: Page, camera_ids: tuple[str, ...]) -> None:
    for camera_id in (FRONT, BACK, RING):
        locator = page.locator(f'#multi-camera-picker input[value="{camera_id}"]')
        if locator.count() == 0:
            continue
        wanted = camera_id in camera_ids
        if locator.is_checked() != wanted:
            locator.set_checked(wanted)


def _open_review(
    page: Page,
    server: dict[str, Any],
    day: str,
    at_clock: str,
    camera_ids: tuple[str, ...],
) -> None:
    page.goto(server["standalone_base_url"])
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)
    page.locator("#recordings-tab").click()
    page.wait_for_selector("#recordings-multicam-btn", timeout=15000)
    page.locator("#recordings-multicam-btn").click()
    page.wait_for_selector("#multi-camera-modal.open:not([hidden])", timeout=15000)
    _select_cameras(page, camera_ids)
    page.locator("#multi-camera-at").fill(f"{day}T{at_clock}")
    page.locator("#multi-camera-start").click()
    page.wait_for_selector("#multi-camera-review:not([hidden])", timeout=15000)
    page.wait_for_selector(".multi-camera-pane", timeout=15000)


def _pause(page: Page) -> None:
    page.locator("#multi-camera-play").click()
    page.wait_for_function(
        "() => window.lookoutApp.multiCameraReview.playing === false",
        timeout=15000,
    )


def _pane_state(page: Page, camera_id: str) -> str | None:
    return page.evaluate(
        "(id) => { const el = document.getElementById('multi-camera-pane-' + id);"
        " return el ? el.dataset.state : null; }",
        camera_id,
    )


def _wait_pane_state(page: Page, camera_id: str, state: str) -> None:
    page.wait_for_function(
        "([id, wanted]) => { const el = document.getElementById('multi-camera-pane-' + id);"
        " return Boolean(el) && el.dataset.state === wanted; }",
        arg=[camera_id, state],
        timeout=15000,
    )


def _media_seconds(page: Page, camera_id: str) -> float:
    value = page.evaluate(
        "(id) => { const el = document.getElementById('multi-camera-pane-' + id);"
        " return el ? el.dataset.mediaSeconds : null; }",
        camera_id,
    )
    assert value is not None
    return float(value)


def _position(page: Page) -> float:
    return float(page.evaluate("() => window.lookoutApp.multiCameraReview.positionMs"))


def test_two_cameras_play_from_one_wall_clock_and_seek_together(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server, FRONT, ("10:00:00", "10:01:00", "10:02:00", "10:03:00"))
    _seed(configured_server, BACK, ("10:00:30", "10:01:30", "10:02:30", "10:03:30"))

    _open_review(page, configured_server, day, "10:02", (FRONT, BACK))
    _wait_pane_state(page, FRONT, "playing")
    _wait_pane_state(page, BACK, "playing")
    _pause(page)

    position = _position(page)
    front_start = page.evaluate("(value) => new Date(value).getTime()", f"{day}T10:02:00")
    back_start = page.evaluate("(value) => new Date(value).getTime()", f"{day}T10:01:30")
    assert abs(_media_seconds(page, FRONT) - (position - front_start) / 1000) < 1.0
    assert abs(_media_seconds(page, BACK) - (position - back_start) / 1000) < 1.0

    front_before = _media_seconds(page, FRONT)
    back_before = _media_seconds(page, BACK)
    page.locator("#multi-camera-scrub").focus()
    page.keyboard.press("ArrowRight")
    assert abs(_media_seconds(page, FRONT) - (front_before + 5)) < 1.0
    assert abs(_media_seconds(page, BACK) - (back_before + 5)) < 1.0


def test_gap_and_unsupported_panes_do_not_block_the_others(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server, FRONT, ("10:00:00", "10:02:00", "10:03:00"))
    _seed(configured_server, BACK, ("10:00:00", "10:01:00", "10:02:00", "10:03:00"))
    _add_ring(configured_server)

    _open_review(page, configured_server, day, "10:00", (FRONT, BACK, RING))
    _wait_pane_state(page, FRONT, "playing")
    _wait_pane_state(page, BACK, "playing")
    _wait_pane_state(page, RING, "unsupported")
    _pause(page)

    target = page.evaluate("(value) => new Date(value).getTime()", f"{day}T10:01:30")
    page.evaluate(
        "(ms) => window.lookoutApp.multiCameraReview.setPosition(ms, { seek: true })", target
    )
    _wait_pane_state(page, FRONT, "gap")
    expect(page.locator(f"#multi-camera-pane-{FRONT} .multi-camera-status")).to_contain_text(
        "No recording at"
    )
    assert _pane_state(page, BACK) == "playing"
    assert abs(_media_seconds(page, BACK) - 30.0) < 1.0
    expect(page.locator(f"#multi-camera-pane-{RING} .multi-camera-status")).to_contain_text(
        "Continuous recording isn't supported"
    )
    assert page.locator("#multi-camera-play").is_enabled()


def test_audio_is_muted_by_default_and_one_source_is_selectable(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server, FRONT, ("10:00:00", "10:01:00", "10:02:00"))
    _seed(configured_server, BACK, ("10:00:00", "10:01:00", "10:02:00"))

    _open_review(page, configured_server, day, "10:00", (FRONT, BACK))
    _wait_pane_state(page, FRONT, "playing")
    _wait_pane_state(page, BACK, "playing")

    muted = page.evaluate(
        "() => Array.from(document.querySelectorAll('.multi-camera-pane video'))"
        ".map((video) => video.muted)"
    )
    assert muted and all(muted)
    assert page.locator("#multi-camera-audio").input_value() == ""
    expect(page.locator("#multi-camera-audio option:checked")).to_have_text("Muted")

    page.select_option("#multi-camera-audio", FRONT)
    muted = page.evaluate(
        "() => Array.from(document.querySelectorAll('.multi-camera-pane video'))"
        ".map((video) => video.muted)"
    )
    assert muted.count(False) == 1
    assert (
        page.evaluate(
            "() => document.querySelector('#multi-camera-pane-" + FRONT + " video').muted"
        )
        is False
    )

    page.select_option("#multi-camera-audio", "")
    muted = page.evaluate(
        "() => Array.from(document.querySelectorAll('.multi-camera-pane video'))"
        ".map((video) => video.muted)"
    )
    assert all(muted)


def test_phone_single_pane_and_desktop_grid_have_no_overflow(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server, FRONT, ("10:00:00", "10:01:00", "10:02:00"))
    _seed(configured_server, BACK, ("10:00:00", "10:01:00", "10:02:00"))

    page.set_viewport_size({"width": 390, "height": 844})
    _open_review(page, configured_server, day, "10:00", (FRONT, BACK))
    _wait_pane_state(page, FRONT, "playing")

    expect(page.locator("#multi-camera-panes")).to_have_attribute("data-layout", "single")
    assert page.locator(".multi-camera-pane:visible").count() == 1
    expect(page.locator(".multi-camera-tab")).to_have_count(2)
    page.locator(f"#multi-camera-tab-{BACK}").click()
    page.wait_for_function(
        "() => { const el = document.getElementById('multi-camera-pane-backyard');"
        " return Boolean(el) && el.classList.contains('is-active'); }",
        timeout=15000,
    )
    assert page.locator(".multi-camera-pane:visible").count() == 1
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

    page.set_viewport_size({"width": 1280, "height": 900})
    page.wait_for_function(
        "() => document.getElementById('multi-camera-panes').dataset.layout === 'grid'",
        timeout=15000,
    )
    assert page.locator(".multi-camera-pane:visible").count() == 2
    boxes = [
        page.locator(f"#multi-camera-pane-{camera}").bounding_box() for camera in (FRONT, BACK)
    ]
    assert boxes[0] is not None and boxes[1] is not None
    assert abs(boxes[0]["y"] - boxes[1]["y"]) < 2
    assert boxes[0]["x"] != boxes[1]["x"]


def test_scrubber_is_keyboard_and_screen_reader_usable(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server, FRONT, ("10:00:00", "10:01:00", "10:02:00", "10:03:00"))
    _seed(configured_server, BACK, ("10:00:00", "10:01:00", "10:02:00", "10:03:00"))

    _open_review(page, configured_server, day, "10:00", (FRONT, BACK))
    _wait_pane_state(page, FRONT, "playing")
    _wait_pane_state(page, BACK, "playing")

    for camera in (FRONT, BACK):
        label = page.locator(f"#multi-camera-pane-{camera}").get_attribute("aria-label") or ""
        assert camera.replace("-", " ").split()[0].lower() in label.lower()
        assert "Recording" in label

    scrub = page.locator("#multi-camera-scrub")
    scrub.focus()
    start_value = int(scrub.get_attribute("aria-valuenow") or "0")
    start_text = scrub.get_attribute("aria-valuetext")
    page.keyboard.press("ArrowRight")
    assert int(scrub.get_attribute("aria-valuenow") or "0") > start_value
    assert scrub.get_attribute("aria-valuetext") != start_text

    page.keyboard.press("Home")
    assert scrub.get_attribute("aria-valuenow") == "0"
    page.keyboard.press("End")
    assert scrub.get_attribute("aria-valuenow") == "1000"

    page.keyboard.press("Escape")
    page.wait_for_function(
        "() => document.getElementById('multi-camera-modal').hidden === true",
        timeout=15000,
    )
    assert (
        page.evaluate("() => document.activeElement && document.activeElement.id")
        == "recordings-multicam-btn"
    )
