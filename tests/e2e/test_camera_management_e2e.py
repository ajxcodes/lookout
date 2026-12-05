"""Playwright E2E tests for camera management flows."""

from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_add_camera_modal_creates_camera(page: Page, configured_server: dict[str, Any]) -> None:
    """TR-11: add-camera modal creates a camera visible via API and UI."""
    base_url = configured_server["standalone_base_url"]
    new_camera_id = "e2e-added-cam"

    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#add-camera-dropdown-btn").click()
    dropdown = page.locator("#add-camera-dropdown")
    expect(dropdown).to_be_visible()
    dropdown.locator('.dropdown-item[data-action="camera"]').click()

    modal = page.locator("#add-camera-modal")
    expect(modal).to_be_visible()
    page.locator("#add-cam-name").fill("E2E Added Camera")
    page.locator("#add-cam-id").fill(new_camera_id)
    page.locator("#add-cam-url").fill("rtsp://localhost:8554/e2e_added")
    page.locator("#add-cam-submit").click()

    expect(page.locator("#add-cam-status")).to_contain_text("successfully", ignore_case=True)

    cameras_res = page.request.get(f"{base_url}/api/cameras")
    assert cameras_res.status == 200
    payload = cameras_res.json()
    cameras = payload["cameras"] if isinstance(payload, dict) and "cameras" in payload else payload
    camera_ids = {c.get("id") for c in cameras}
    assert new_camera_id in camera_ids

    page.reload()
    expect(page.locator(".brand-logo")).to_be_visible()
    expect(page.locator(f'.camera-grid-tile[data-camera-id="{new_camera_id}"]')).to_be_visible()


def test_camera_settings_modal_opens_for_camera(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-12: camera settings modal opens for an existing camera."""
    base_url = configured_server["standalone_base_url"]
    page.goto(base_url)
    expect(page.locator(".camera-chip").first).to_be_visible()

    # Enter focus view so the camera settings control is available for the active camera.
    page.locator("#view-focus-btn").click()
    settings_btn = page.locator("#focus-settings-btn")
    expect(settings_btn).to_be_visible()
    settings_btn.click()

    modal = page.locator("#camera-settings-modal")
    expect(modal).to_be_visible()
    expect(page.locator("#cs-cam-name")).to_be_visible()

    page.locator("#camera-settings-modal-close").click()
    expect(modal).to_be_hidden()
