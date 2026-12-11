"""Playwright E2E coverage for the compact switcher chips and Cameras menu.

Every case routes ``api/cameras`` to a generated catalog so the same page
serves 5, 12, and 20 cameras at 375/768/1472 pixel widths. Grid multi-select
and Focus single-select must stay visually and semantically distinct.
"""

import json
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _camera_payload(count: int) -> dict[str, Any]:
    return {
        "cameras": [
            {
                "id": f"cam-{i:02d}",
                "name": f"Camera {i:02d}",
                "enabled": True,
                "icon": "📹",
                "provider_badge": ["ring", "wyze", "generic"][i % 3],
                "stream_mode": ["on_demand", "live_rtc"][i % 2],
                "camera_type": "generic",
            }
            for i in range(1, count + 1)
        ]
    }


def _serve_cameras(page: Page, count: int) -> None:
    body = json.dumps(_camera_payload(count))

    def fulfill(route: Any) -> None:
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/cameras", fulfill)


def _open_dashboard(page: Page, base_url: str, count: int) -> None:
    _serve_cameras(page, count)
    page.goto(base_url, wait_until="domcontentloaded")
    page.wait_for_function(
        "(n) => document.querySelectorAll('.camera-chip').length === n", arg=count
    )


def test_five_compact_chips_fit_without_overflow_on_desktop(
    page: Page, standalone_base_url: str
) -> None:
    page.set_viewport_size({"width": 1472, "height": 900})
    _open_dashboard(page, standalone_base_url, 5)

    assert page.locator(".camera-chip").count() == 5
    assert (
        page.evaluate(
            "() => { const s = document.querySelector('#switcher-container');"
            " return s.scrollWidth <= s.clientWidth + 1; }"
        )
        is True
    )
    assert page.locator(".camera-chip .badge-provider").count() == 0
    assert page.locator(".camera-chip .badge-stream").count() == 0


@pytest.mark.parametrize("count", [5, 12, 20])
def test_cameras_menu_searches_and_selects_all_or_none(
    page: Page, standalone_base_url: str, count: int
) -> None:
    page.set_viewport_size({"width": 1472, "height": 900})
    _open_dashboard(page, standalone_base_url, count)

    page.click("#cameras-menu-btn")
    expect(page.locator("#cameras-menu")).to_be_visible()
    assert page.locator(".cameras-menu-item").count() == count

    page.fill("#cameras-menu-search", f"Camera {count:02d}")
    assert page.locator(".cameras-menu-item").count() == 1

    page.fill("#cameras-menu-search", "")
    assert page.locator(".cameras-menu-item").count() == count

    page.click("#cameras-menu-select-none")
    assert (
        page.evaluate("() => window.lookoutApp.cameraSwitcher.getSelectedCameraIds().length") == 0
    )

    page.click("#cameras-menu-select-all")
    assert (
        page.evaluate("() => window.lookoutApp.cameraSwitcher.getSelectedCameraIds().length")
        == count
    )


@pytest.mark.parametrize("count", [5, 12, 20])
@pytest.mark.parametrize("width", [375, 768, 1472])
def test_cameras_menu_stays_in_viewport_across_counts_and_widths(
    page: Page, standalone_base_url: str, count: int, width: int
) -> None:
    height = 667 if width == 375 else 900
    page.set_viewport_size({"width": width, "height": height})
    _open_dashboard(page, standalone_base_url, count)

    expect(page.locator("#cameras-menu-btn")).to_be_visible()
    assert page.locator(".camera-chip").count() == count

    page.click("#cameras-menu-btn")
    box = page.locator("#cameras-menu").bounding_box()
    assert box is not None
    assert box["x"] >= 0
    assert box["y"] >= 0
    assert box["x"] + box["width"] <= width + 1
    assert box["y"] + box["height"] <= height + 1


def test_grid_and_focus_states_are_distinct(page: Page, standalone_base_url: str) -> None:
    page.set_viewport_size({"width": 1472, "height": 900})
    _open_dashboard(page, standalone_base_url, 5)

    def chip() -> Any:
        return page.locator('.camera-chip[data-camera-id="cam-01"]')

    expect(chip()).to_have_attribute("aria-pressed", "true")
    assert chip().get_attribute("aria-current") is None
    expect(page.locator("#cameras-menu-list")).to_have_attribute("role", "group")
    expect(page.locator(".cameras-menu-item").first).to_have_attribute("role", "checkbox")

    page.click("#view-focus-btn")
    expect(chip()).to_have_attribute("aria-current", "true")
    assert chip().get_attribute("aria-pressed") is None
    expect(page.locator("#cameras-menu-list")).to_have_attribute("role", "radiogroup")
    expect(page.locator(".cameras-menu-item").first).to_have_attribute("role", "radio")


def test_escape_closes_menu_and_returns_focus(page: Page, standalone_base_url: str) -> None:
    page.set_viewport_size({"width": 1472, "height": 900})
    _open_dashboard(page, standalone_base_url, 5)

    page.click("#cameras-menu-btn")
    expect(page.locator("#cameras-menu")).to_be_visible()
    expect(page.locator("#cameras-menu-search")).to_be_focused()

    page.keyboard.press("Escape")
    expect(page.locator("#cameras-menu")).to_be_hidden()
    assert page.evaluate("() => document.activeElement.id") == "cameras-menu-btn"
