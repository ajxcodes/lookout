"""Playwright E2E coverage for ingress-safe settings and focus requests (#204).

Both surfaces historically built a root-relative request path and handed it to
``fetch()`` directly, escaping the injected ingress prefix. These tests pin the
request URLs, not just the rendered result.
"""

from __future__ import annotations

from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

INGRESS_PREFIX = "/api/hassio_ingress/test-token/"


def _collect_requests(page: Page) -> list[str]:
    urls: list[str] = []
    page.on(
        "request",
        lambda request: (
            urls.append(request.url) if request.resource_type in ("fetch", "xhr") else None
        ),
    )
    return urls


def _escaped(urls: list[str]) -> list[str]:
    """API requests that left the simulated ingress prefix."""
    return [url for url in urls if "/api/" in url and INGRESS_PREFIX not in url]


def test_settings_modal_camera_alerts_stay_within_ingress_prefix(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-7 (AC1): the camera-alert settings list stays inside the ingress prefix."""
    urls = _collect_requests(page)

    page.goto(str(configured_server["ingress_base_url"]))
    expect(page.locator(".brand-logo")).to_be_visible()

    urls.clear()
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="camera-management"]').click()
    expect(page.locator(".camera-notification-card").first).to_be_visible(timeout=15000)

    assert any("/api/cameras" in url for url in urls), "settings never fetched the camera list"
    assert _escaped(urls) == [], f"settings escaped the ingress prefix: {_escaped(urls)}"


def test_focus_view_sd_coverage_stays_within_ingress_prefix(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-8 (AC1): the focus-view SD-coverage lane stays inside the ingress prefix."""
    urls = _collect_requests(page)

    page.goto(str(configured_server["ingress_base_url"]))
    expect(page.locator(".brand-logo")).to_be_visible()

    urls.clear()
    page.evaluate(
        """() => {
          const app = window.lookoutApp;
          app.cameras[0].sd_coverage_enabled = true;
          app.switchToFocus(app.cameras[0], {autoStartLive: false, fetchTimeline: false});
        }"""
    )
    page.wait_for_timeout(1500)

    assert any("/sd_coverage" in url for url in urls), "focus view never requested sd_coverage"
    assert _escaped(urls) == [], f"focus view escaped the ingress prefix: {_escaped(urls)}"
