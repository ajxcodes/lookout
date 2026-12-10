"""Playwright E2E tests for settings persistence and admin guardrails."""

from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_storage_config_save_persists_across_reload(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-8: saving storage config persists across reload."""
    base_url = configured_server["standalone_base_url"]
    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()

    with page.expect_response(
        lambda r: "/api/storage/config" in r.url and r.request.method == "GET"
    ):
        page.locator('[data-settings-tab="storage"]').click()

    max_storage = page.locator("#setting-max-storage-gb")
    expect(max_storage).to_be_visible()
    expect(max_storage).not_to_have_value("")
    max_storage.fill("77")
    page.locator("#save-storage-config-btn").click()

    feedback = page.locator("#storage-action-feedback")
    expect(feedback).to_be_visible(timeout=8000)
    expect(feedback).to_contain_text("saved", ignore_case=True)

    config_res = page.request.get(f"{base_url}/api/storage/config")
    assert config_res.status == 200
    assert float(config_res.json()["max_storage_gb"]) == 77.0

    page.reload()
    expect(page.locator(".brand-logo")).to_be_visible()
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="storage"]').click()
    expect(page.locator("#setting-max-storage-gb")).to_have_value("77")


def test_ai_mode_switch_updates_runtime_mode(page: Page, configured_server: dict[str, Any]) -> None:
    """TR-9: switching AI mode updates runtime active mode."""
    base_url = configured_server["standalone_base_url"]
    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="ai-runtime"]').click()

    ai_select = page.locator("#setting-ai-mode")
    expect(ai_select).to_be_visible()
    with page.expect_response(
        lambda r: "/api/settings/ai-mode" in r.url and r.request.method == "POST"
    ):
        ai_select.select_option("local_only")
    expect(ai_select).to_have_value("local_only")

    mode_res = page.request.get(f"{base_url}/api/settings/ai-mode")
    assert mode_res.status == 200
    assert mode_res.json()["active_mode"] == "local_only"


def test_reset_confirmation_guard_cancel_does_not_execute(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-10: cancelling reset confirmation does not execute destructive reset."""
    base_url = configured_server["standalone_base_url"]
    destructive_posts: list[str] = []

    def on_request(request: Any) -> None:
        if request.method == "POST" and (
            request.url.endswith("/api/reset/execute")
            or request.url.endswith("/api/system/reset/execute")
        ):
            destructive_posts.append(request.url)

    page.on("request", on_request)

    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="reset"]').click()

    reset_btn = page.locator(".reset-btn[data-scope='event_history']")
    expect(reset_btn).to_be_visible()
    reset_btn.click()

    expect(page.locator("#reset-confirm-wrap")).to_be_visible()
    expect(page.locator("#reset-confirm-input")).to_be_visible()

    page.locator("#reset-cancel-btn").click()
    expect(page.locator("#reset-confirm-wrap")).to_be_hidden()

    assert destructive_posts == []
