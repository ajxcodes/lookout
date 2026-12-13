"""Playwright E2E tests for saved event searches (#292)."""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

pytestmark = pytest.mark.e2e


def _filters(
    *,
    filter_key: str,
    camera_ids: list[str],
    query: str = "",
    preset: str = "any",
) -> dict[str, Any]:
    return {
        "version": 1,
        "filter": filter_key,
        "query": query,
        "camera_ids": camera_ids,
        "zone_id": "",
        "entity": "",
        "min_threat": None,
        "time": {"preset": preset, "start": None, "end": None},
    }


def _wait_for_viewer(page: Page, base_url: str) -> None:
    page.goto(base_url)
    expect(page.locator("#saved-search-select")).to_be_visible()
    expect(page.locator(".saved-search-save")).to_be_visible()


def _event_ids(page: Page) -> list[str]:
    return page.locator(".event-card").evaluate_all(
        "cards => cards.map(card => card.dataset.eventId)"
    )


def test_save_reload_restore_and_crud(configured_server: dict[str, Any], page: Page) -> None:
    base_url = configured_server["standalone_base_url"]
    _wait_for_viewer(page, base_url)

    page.locator('button.filter-chip[data-cat="courier"]').click()
    expect(page.locator('.event-card[data-event-id="evt-001"]')).to_be_visible()
    before_ids = _event_ids(page)

    page.locator(".saved-search-save").click()
    expect(page.locator(".saved-search-modal")).to_be_visible()
    page.locator(".saved-search-name").fill("Courier at the door")
    page.locator(".saved-search-name").press("Enter")
    expect(page.locator(".saved-search-modal")).to_be_hidden()
    select = page.locator("#saved-search-select")
    expect(select.locator("option:checked")).to_have_text("Courier at the door")

    page.reload()
    expect(page.locator("#saved-search-select")).to_be_visible()
    expect(page.locator("#saved-search-select option:checked")).to_have_text("Courier at the door")
    expect(page.locator('button.filter-chip[data-cat="courier"]')).to_have_class(
        re.compile("active")
    )
    expect(page.locator('.event-card[data-event-id="evt-001"]')).to_be_visible()
    assert _event_ids(page) == before_ids

    page.locator(".saved-search-manage").click()
    expect(page.locator(".saved-search-modal")).to_be_visible()
    page.locator(".saved-search-name").fill("Renamed courier")
    page.locator(".saved-search-rename").click()
    expect(page.locator("#saved-search-select option:checked")).to_have_text("Renamed courier")

    page.locator(".saved-search-duplicate").click()
    expect(page.locator("#saved-search-select option")).to_have_count(3)
    expect(page.locator("#saved-search-select option:checked")).to_have_text(
        "Renamed courier (copy)"
    )

    page.locator(".saved-search-delete").click()
    expect(page.locator(".saved-search-modal")).to_be_hidden()
    expect(page.locator("#saved-search-select option")).to_have_count(2)
    expect(page.locator("#saved-search-select")).to_have_value("")
    assert _event_ids(page) == before_ids


def test_shared_url_reproduces_filters_and_warns_about_removed_camera(
    configured_server: dict[str, Any], page: Page, browser: Browser
) -> None:
    base_url = configured_server["standalone_base_url"]
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        source = client.post(
            "/api/saved-searches",
            json={
                "name": "Courier front",
                "filters": _filters(
                    filter_key="courier",
                    camera_ids=["front-porch", "cam-gone"],
                ),
            },
        )
        assert source.status_code == 200, source.text
        own = client.post(
            "/api/saved-searches",
            json={
                "name": "Resident backyard",
                "filters": _filters(filter_key="resident", camera_ids=["backyard"]),
            },
        )
        assert own.status_code == 200, own.text
        share = client.get(f"/api/saved-searches/{source.json()['id']}/share")
        assert share.status_code == 200, share.text
        share_query = share.json()["query"]
        # The link is self-contained: deleting the source must not break it.
        assert client.delete(f"/api/saved-searches/{source.json()['id']}").status_code == 200

    context = browser.new_context()
    context.add_init_script(
        f"localStorage.setItem('lookout_active_saved_search', '{own.json()['id']}');"
    )
    second = context.new_page()
    try:
        second.goto(f"{base_url}?{share_query}")
        expect(second.locator("#saved-search-select")).to_be_visible()
        expect(second.locator("#saved-search-select")).to_have_value("")
        expect(second.locator('button.filter-chip[data-cat="courier"]')).to_have_class(
            re.compile("active")
        )
        expect(second.locator('.event-card[data-event-id="evt-001"]')).to_be_visible()
        expect(second.locator(".saved-search-status")).to_contain_text("cam-gone")

        # A normal reload drops the transient share and restores this context's
        # own stored selection.
        second.goto(base_url)
        expect(second.locator("#saved-search-select option:checked")).to_have_text(
            "Resident backyard"
        )
        expect(second.locator('button.filter-chip[data-cat="resident"]')).to_have_class(
            re.compile("active")
        )
    finally:
        context.close()


def test_saved_search_dialog_is_keyboard_and_phone_safe(
    configured_server: dict[str, Any], page: Page
) -> None:
    base_url = configured_server["standalone_base_url"]
    _wait_for_viewer(page, base_url)

    page.locator(".saved-search-save").focus()
    page.keyboard.press("Enter")
    expect(page.locator(".saved-search-modal")).to_be_visible()
    page.locator(".saved-search-name").fill("Keyboard search")
    page.keyboard.press("Enter")
    expect(page.locator(".saved-search-modal")).to_be_hidden()
    expect(page.locator("#saved-search-select option:checked")).to_have_text("Keyboard search")

    page.locator(".saved-search-manage").focus()
    page.keyboard.press("Enter")
    expect(page.locator(".saved-search-modal")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator(".saved-search-modal")).to_be_hidden()
    expect(page.locator(".saved-search-manage")).to_be_focused()

    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(page.locator("#saved-search-select")).to_be_visible()
    for selector in (".saved-search-select", ".saved-search-save", ".saved-search-manage"):
        box = page.locator(selector).bounding_box()
        assert box is not None, selector
        assert box["height"] >= 44, f"{selector} must be at least 44px high"
    no_overflow = page.evaluate(
        "() => { const el = document.getElementById('saved-search-bar');"
        " return el.scrollWidth <= el.clientWidth + 1; }"
    )
    assert no_overflow, "the saved-search toolbar must not scroll horizontally"
