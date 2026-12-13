"""Playwright fault-injection coverage for issue #203 mutation feedback."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _goto_viewer(page: Page, base_url: str) -> None:
    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()
    page.wait_for_selector(".event-card", timeout=20000)


def test_camera_settings_failure_keeps_modal_open_with_inline_error(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-14: a failed PATCH keeps the dialog open with the server detail."""
    base_url = configured_server["standalone_base_url"]
    page.route(
        "**/api/cameras/*/settings",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": "simulated settings failure"}),
        ),
    )
    _goto_viewer(page, base_url)

    page.wait_for_function("() => window.lookoutApp && window.lookoutApp.cameras.length > 0")
    page.evaluate("window.lookoutApp.openCameraSettings(window.lookoutApp.cameras[0])")
    expect(page.locator("#camera-settings-modal")).to_be_visible()

    page.locator("#cs-save-btn").click()

    expect(page.locator("#cs-save-error")).to_be_visible(timeout=10000)
    expect(page.locator("#cs-save-error")).to_contain_text("simulated settings failure")
    expect(page.locator("#camera-settings-modal")).to_be_visible()
    expect(page.locator("#cs-save-btn")).to_be_enabled()
    expect(page.locator("#capture-toast-stack .capture-toast-error")).to_contain_text(
        "simulated settings failure", timeout=10000
    )


def test_event_delete_confirms_then_undo_restores_without_request(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-15: deleting is confirmed, deferred, and undoable with zero DELETEs."""
    base_url = configured_server["standalone_base_url"]
    deletes: list[str] = []
    page.on(
        "request",
        lambda request: deletes.append(request.url) if request.method == "DELETE" else None,
    )
    _goto_viewer(page, base_url)

    cards = page.locator(".event-card")
    expect(cards).to_have_count(2)

    cards.first.locator(".btn-icon-delete").click()
    dialog = page.locator(".confirm-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Courier delivered package")
    page.locator(".confirm-cancel").click()
    expect(dialog).to_have_count(0)
    expect(cards).to_have_count(2)

    cards.first.locator(".btn-icon-delete").click()
    page.locator(".confirm-confirm").click()
    expect(cards).to_have_count(1)
    expect(page.get_by_role("button", name="Undo")).to_be_visible()

    assert deletes == [], "no DELETE before the undo window closes"

    page.get_by_role("button", name="Undo").click()
    expect(cards).to_have_count(2)
    assert deletes == [], "undo must not send a request"


def test_entity_delete_confirms_and_reports_failure(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-16: entity deletion is confirmed and a failure is visible."""
    base_url = configured_server["standalone_base_url"]
    existing = page.request.get(f"{base_url}/api/entities")
    assert existing.status == 200, existing.text()
    baseline = len(existing.json()["entities"])

    seed = page.request.post(
        f"{base_url}/api/entities",
        data={
            "id": "milo",
            "name": "Milo",
            "entity_type": "pet",
            "emoji": "🐶",
        },
    )
    assert seed.status == 200, seed.text()

    page.route(
        "**/api/entities/milo",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": "simulated entity failure"}),
        ),
    )
    _goto_viewer(page, base_url)
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('a[href="#section-catalog"]').click()
    rows = page.locator(".entity-row")
    milo = page.locator('.entity-row[data-entity-id="milo"]')
    expect(milo).to_be_visible()
    expect(rows).to_have_count(baseline + 1)

    milo.locator(".entity-delete").click()
    dialog = page.locator(".confirm-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Milo")
    page.locator(".confirm-cancel").click()
    expect(dialog).to_have_count(0)
    expect(rows).to_have_count(baseline + 1)

    milo.locator(".entity-delete").click()
    page.locator(".confirm-confirm").click()
    expect(rows).to_have_count(baseline + 1)
    expect(page.locator("#capture-toast-stack .capture-toast-error")).to_contain_text(
        "simulated entity failure", timeout=10000
    )

    listed = page.request.get(f"{base_url}/api/entities").json()
    assert any(entity["id"] == "milo" for entity in listed["entities"])


def test_sse_disconnect_is_visible_and_marks_the_feed_stale(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-17: a disconnected stream is visible and the timeline is stale."""
    base_url = configured_server["standalone_base_url"]
    page.route("**/api/events/stream*", lambda route: route.abort())
    _goto_viewer(page, base_url)

    pill = page.locator("#connection-state-pill")
    expect(pill).to_be_visible(timeout=10000)
    expect(pill).not_to_have_text("Live")
    expect(page.locator("#timeline-list.is-stale")).to_have_count(1)

    page.evaluate("window.dispatchEvent(new Event('offline'))")
    expect(pill).to_have_attribute("data-state", "offline")
    expect(pill).to_have_text("Offline")
    expect(page.locator("#timeline-list")).to_have_class(re.compile(r"\bis-stale\b"))


def test_events_load_failure_shows_retry_then_recovers(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-18: a failed events load renders Retry and recovers."""
    base_url = configured_server["standalone_base_url"]
    state = {"forward": False}

    def handler(route: Any) -> None:
        if not state["forward"]:
            route.fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"detail": "simulated events failure"}),
            )
            return
        route.continue_()

    page.route("**/api/events?*", handler)
    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    error = page.locator("#timeline-list .timeline-load-error")
    expect(error).to_be_visible(timeout=20000)
    expect(error).to_contain_text("Couldn't load events")

    state["forward"] = True
    page.locator("#timeline-list .list-error-retry").click()
    expect(page.locator(".event-card")).to_have_count(2, timeout=20000)
    expect(page.locator("#timeline-list .timeline-load-error")).to_have_count(0)
