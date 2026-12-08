"""Playwright E2E tests for provider auth and setup negative flows."""

import json
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_ring_login_error_surfaces_without_real_network(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-13: Ring login error is surfaced and no 2FA modal is shown."""
    base_url = unconfigured_server["standalone_base_url"]

    def fulfill_ring_login(route: Any) -> None:
        route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps(
                {
                    "status": "error",
                    "provider": "ring",
                    "message": "Ring login failed: invalid credentials",
                }
            ),
        )

    page.route("**/api/auth/ring/login", fulfill_ring_login)

    page.goto(f"{base_url}/setup")
    expect(page.locator("#step-1")).to_be_visible()
    page.locator("#btn-next").click()

    expect(page.locator("#step-2")).to_be_visible()
    page.locator("#btn-auth-ring").click()

    expect(page.locator("#modal-credentials")).to_be_visible(timeout=5000)
    page.locator("#cred-email").fill("ring-e2e@example.com")
    page.locator("#cred-password").fill("fake-password")
    page.locator("#btn-cred-submit").click()

    expect(page.locator("#cred-status")).to_contain_text("invalid credentials", timeout=5000)
    expect(page.locator("#modal-2fa")).to_be_hidden()


def test_setup_camera_test_failure_shows_error_status(
    page: Page, unconfigured_server: dict[str, Any]
) -> None:
    """TR-14: camera test failure shows error status and does not advance wizard."""
    base_url = unconfigured_server["standalone_base_url"]

    def fulfill_test_camera(route: Any) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"reachable": False, "message": "Unreachable"}),
        )

    page.route("**/api/setup/test-camera", fulfill_test_camera)

    page.goto(f"{base_url}/setup")
    expect(page.locator("#step-1")).to_be_visible()
    page.locator("#btn-next").click()

    expect(page.locator("#step-2")).to_be_visible()
    page.locator("#cam-url").fill("rtsp://127.0.0.1:65535/nope")
    page.locator("#btn-test-cam").click()

    cam_status = page.locator("#cam-status-pill")
    expect(cam_status).to_contain_text("Unreachable", timeout=5000)
    expect(page.locator("#step-2")).to_be_visible()
    expect(page.locator("#step-3")).not_to_be_visible()
