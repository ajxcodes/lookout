"""Playwright E2E smoke tests for health/status and recordings/storage surfaces."""

import json
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_health_endpoint_returns_ok(page: Page, standalone_base_url: str) -> None:
    """TR-4: /health returns HTTP 200 with status ok."""
    response = page.request.get(f"{standalone_base_url}/health")
    assert response.status == 200
    body = response.json()
    assert body["status"] == "ok"


def test_recordings_status_endpoint_smoke(page: Page, standalone_base_url: str) -> None:
    """TR-5: /api/recordings/status returns HTTP 200 JSON object."""
    response = page.request.get(f"{standalone_base_url}/api/recordings/status")
    assert response.status == 200
    body = response.json()
    assert isinstance(body, dict)


def test_storage_status_endpoint_and_settings_surface(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-6: storage status API is healthy and settings exposes storage controls."""
    base_url = configured_server["standalone_base_url"]

    status_res = page.request.get(f"{base_url}/api/storage/status")
    assert status_res.status == 200
    status_body = status_res.json()
    assert isinstance(status_body, dict)

    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="storage"]').click()
    expect(page.locator("#setting-max-storage-gb")).to_be_visible()
    expect(page.locator("#save-storage-config-btn")).to_be_visible()


def test_storage_warning_banner_renders_when_status_warns(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-7: warning storage status renders the global warning banner."""
    base_url = configured_server["standalone_base_url"]

    # Grounded in StorageStatus fields (src/lookout/domain/models.py) and
    # settings-modal.js loadStorage(): banner shows when is_warning or archive_is_warning.
    warning_payload = {
        "volume_total_bytes": 100000000000,
        "volume_used_bytes": 95000000000,
        "volume_available_bytes": 5000000000,
        "volume_used_percent": 95.0,
        "media_total_bytes": 9500000000,
        "media_breakdown": {
            "recordings": 9000000000,
            "snapshots": 500000000,
            "hls": 0,
            "continuous": 0,
        },
        "max_storage_bytes": 10000000000,
        "max_storage_gb": 10.0,
        "max_storage_percent": 80.0,
        "media_quota_used_percent": 95.0,
        "warning_threshold_percent": 90.0,
        "is_warning": True,
        "retention_mode": "fifo_oldest_first",
        "preserve_bookmarked": True,
        "cleanup_interval_seconds": 300.0,
        "retention_runway_hours": 1.5,
        "archive_enabled": False,
        "archive_path": None,
        "archive_available": False,
        "archive_volume_total_bytes": 0,
        "archive_volume_used_bytes": 0,
        "archive_volume_available_bytes": 0,
        "archive_volume_used_percent": 0.0,
        "archive_media_total_bytes": 0,
        "archive_media_breakdown": {},
        "archive_max_storage_bytes": 0,
        "archive_max_storage_gb": None,
        "archive_max_storage_percent": None,
        "archive_quota_used_percent": 0.0,
        "archive_is_warning": False,
    }

    def fulfill_storage_status(route: Any) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(warning_payload),
        )

    page.route("**/api/storage/status", fulfill_storage_status)

    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    # Opening settings loads the default Appearance panel; the storage tab
    # triggers loadStorage(), which renders the warning banner.
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="storage"]').click()

    banner = page.locator("#storage-warning-banner")
    expect(banner).to_be_visible(timeout=8000)
    expect(banner).to_contain_text("storage", ignore_case=True)
