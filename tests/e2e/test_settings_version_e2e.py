"""E2E: Settings shows the running Lookout version (issue #267)."""

from __future__ import annotations

from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

VIEWPORTS = ((390, 844), (360, 740))

FIT_PROBE = """() => {
  const el = document.querySelector('#settings-version');
  return {
    scrollWidth: el ? el.scrollWidth : null,
    clientWidth: el ? el.clientWidth : null,
    docScrollWidth: document.documentElement.scrollWidth,
    windowWidth: window.innerWidth,
  };
}"""


def _open_settings(page: Page, base_url: str) -> None:
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    expect(page.locator(".brand-logo")).to_be_visible(timeout=45000)
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()


def test_settings_version_matches_health_and_fits_phone(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-6 (AC1/AC2): header/Hardware version equals /api/health at phone widths."""
    base_url = configured_server["standalone_base_url"]
    health = page.request.get(f"{base_url}/api/health")
    assert health.status in (200, 503)
    version = health.json()["version"]
    assert isinstance(version, str) and version

    for width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        _open_settings(page, base_url)

        header = page.locator("#settings-version")
        expect(header).to_have_text(f"Version {version}", timeout=15000)
        expect(header).to_have_attribute("data-version-state", "known")

        page.locator('[data-settings-tab="hardware"]').click()
        value = page.locator("#settings-version-value")
        expect(value).to_have_text(version)
        expect(value).to_have_attribute("data-version-state", "known")

        fit = page.evaluate(FIT_PROBE)
        assert fit["scrollWidth"] <= fit["clientWidth"] + 1, (width, fit)
        assert fit["docScrollWidth"] <= fit["windowWidth"], (width, fit)


def test_settings_version_degrades_when_health_unavailable(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-7 (AC3): an HTTP 500 health payload falls back to unknown with no errors."""
    base_url = configured_server["standalone_base_url"]
    errors: list[str] = []

    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    expect(page.locator(".brand-logo")).to_be_visible(timeout=45000)

    page.route(
        "**/api/health",
        lambda route: route.fulfill(status=500, content_type="application/json", body="{}"),
    )
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    with page.expect_response(
        lambda response: "/api/health" in response.url, timeout=20000
    ) as response_info:
        page.locator("#open-settings-btn").click()
    assert response_info.value.status == 500

    expect(page.locator("#settings-modal")).to_be_visible()
    header = page.locator("#settings-version")
    expect(header).to_have_text("Version unknown", timeout=15000)
    expect(header).to_have_attribute("data-version-state", "unknown")
    expect(page.locator("#settings-version-value")).to_have_text("unknown")
    expect(page.locator("#settings-version-value")).to_have_attribute(
        "data-version-state", "unknown"
    )
    assert errors == []
