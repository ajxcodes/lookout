"""TR-10…TR-12: dialog and viewer keyboard accessibility regression suite."""

from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _open_grid(page: Page, base_url: str) -> None:
    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()
    expect(page.locator(".camera-grid-tile").first).to_be_visible(timeout=30000)
    page.wait_for_timeout(300)


def test_closed_settings_is_absent_from_tab_order_and_accessibility_tree(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-10: a closed dialog is inert, unnamed in the tree, and out of tab order."""
    base_url = configured_server["standalone_base_url"]
    _open_grid(page, base_url)

    assert page.evaluate(
        "() => { const d = document.getElementById('settings-modal');"
        " return Boolean(d.hidden && d.inert); }"
    )
    assert "System Administration" not in page.locator("body").aria_snapshot()

    page.focus("body")
    for _ in range(120):
        page.keyboard.press("Tab")
        assert not page.evaluate("() => Boolean(document.activeElement.closest('#settings-modal'))")

    page.locator("#open-settings-btn").click()
    modal = page.locator("#settings-modal")
    expect(modal).to_be_visible()
    assert page.evaluate(
        "() => document.getElementById('settings-modal').contains(document.activeElement)"
    )

    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()
    assert page.evaluate(
        "() => { const d = document.getElementById('settings-modal');"
        " return Boolean(d.hidden && d.inert); }"
    )
    assert page.evaluate("() => document.activeElement.id === 'open-settings-btn'")


def test_camera_and_add_dialogs_focus_trap_escape_and_restore(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-11: Camera Settings and Add Camera share the dialog lifecycle."""
    base_url = configured_server["standalone_base_url"]
    _open_grid(page, base_url)

    page.locator("#view-focus-btn").click()
    expect(page.locator("#focus-stage")).to_be_visible()
    page.evaluate("() => window.lookoutApp.revealControls()")
    page.locator("#focus-settings-btn").focus()
    page.keyboard.press("Enter")

    camera_modal = page.locator("#camera-settings-modal")
    expect(camera_modal).to_be_visible()
    assert page.evaluate("() => document.activeElement.id === 'cs-cam-name'")
    assert page.evaluate(
        "() => document.getElementById('camera-settings-modal')"
        ".getAttribute('aria-labelledby') === 'camera-settings-modal-title'"
    )
    page.keyboard.press("Tab")
    assert page.evaluate(
        "() => document.getElementById('camera-settings-modal').contains(document.activeElement)"
    )
    page.keyboard.press("Escape")
    expect(camera_modal).to_be_hidden()
    assert page.evaluate("() => document.activeElement.id === 'focus-settings-btn'")

    page.locator("#view-grid-btn").click()
    page.locator("#add-camera-dropdown-btn").click()
    page.locator(".add-camera-dropdown .dropdown-item[data-action='camera']").click()

    add_modal = page.locator("#add-camera-modal")
    expect(add_modal).to_be_visible()
    assert page.evaluate("() => document.activeElement.id === 'add-cam-name'")
    assert page.evaluate(
        "() => document.getElementById('add-camera-modal')"
        ".getAttribute('aria-labelledby') === 'add-camera-modal-title'"
    )
    page.keyboard.press("Tab")
    assert page.evaluate(
        "() => document.getElementById('add-camera-modal').contains(document.activeElement)"
    )
    page.keyboard.press("Escape")
    expect(add_modal).to_be_hidden()
    assert page.evaluate(
        "() => Boolean(document.activeElement.closest('.add-camera-menu-wrapper'))"
    )


def test_grid_scrubber_and_filter_keyboard_semantics(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-12: tile Enter/Space, slider keys, filter state and separator value."""
    base_url = configured_server["standalone_base_url"]
    _open_grid(page, base_url)

    tile = page.locator(".camera-grid-tile").first
    camera_id = tile.get_attribute("data-camera-id")
    assert camera_id

    tile.focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert page.evaluate("() => window.lookoutApp.viewMode === 'focus'")

    page.locator("#view-grid-btn").click()
    page.wait_for_timeout(200)
    tile = page.locator(".camera-grid-tile").first
    # The fixture cameras have no playable live media, and the pinned pause
    # contract makes isPaused() false without it. Spy on the tile pause path so
    # Space proves it reaches exactly that camera while Enter never pauses.
    page.evaluate(
        """() => {
          const app = window.lookoutApp;
          app.__pausedCalls = [];
          const original = app.toggleCameraPaused.bind(app);
          app.toggleCameraPaused = (id) => {
            app.__pausedCalls.push(id);
            original(id);
          };
        }"""
    )
    tile.focus()
    page.keyboard.press("Space")
    page.wait_for_timeout(100)
    assert page.evaluate("() => window.lookoutApp.__pausedCalls.slice()") == [camera_id]
    assert page.evaluate("() => window.lookoutApp.viewMode === 'grid'")

    page.evaluate("() => { window.lookoutApp.__pausedCalls = []; }")
    tile.focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    assert page.evaluate("() => window.lookoutApp.viewMode === 'focus'")
    assert page.evaluate("() => window.lookoutApp.__pausedCalls.slice()") == []

    page.locator("#view-grid-btn").click()
    page.wait_for_timeout(200)
    track = page.locator(".scrubber-track-container")
    track.focus()
    before = int(track.get_attribute("aria-valuenow"))
    page.keyboard.press("ArrowRight")
    after = int(track.get_attribute("aria-valuenow"))
    assert after > before

    separator = page.locator("#events-resize-handle")
    assert 280 <= int(separator.get_attribute("aria-valuenow")) <= 900

    person = page.locator('.filter-chip[data-cat="person"]')
    person.click()
    assert person.get_attribute("aria-pressed") == "true"
    assert page.locator('.filter-chip[data-cat="all"]').get_attribute("aria-pressed") == "false"
