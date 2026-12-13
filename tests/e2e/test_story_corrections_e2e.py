"""E2E: operator story corrections from the player and Settings (#290)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _open_viewer(page: Page, base_url: str, width: int = 1280, height: int = 800) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    page.wait_for_selector('.event-card[data-event-id="evt-001"]', timeout=45000)
    page.wait_for_timeout(300)


def _seed_story(configured_server: dict[str, Any]) -> dict[str, Any]:
    event = configured_server["repository"]._events["evt-001"]
    start = event.timestamp
    story = {
        "version": 1,
        "summary": "A courier entered, paused, and left.",
        "timeline": [
            {
                "at": (start + timedelta(seconds=2)).isoformat(),
                "action": "enters",
                "entity": "courier",
                "zone_id": "porch",
                "confidence": 0.9,
                "track_id": "trk-1",
                "related_track_id": None,
            },
            {
                "at": (start + timedelta(seconds=6)).isoformat(),
                "action": "pauses",
                "entity": "courier",
                "confidence": 0.8,
                "track_id": "trk-1",
                "related_track_id": None,
            },
            {
                "at": (start + timedelta(seconds=9)).isoformat(),
                "action": "leaves",
                "entity": "courier",
                "confidence": 0.8,
                "track_id": "trk-1",
                "related_track_id": None,
            },
        ],
        "tracks": [{"track_id": "trk-1", "entity": "courier", "label": "person"}],
        "window": {
            "start": start.isoformat(),
            "end": (start + timedelta(seconds=10)).isoformat(),
            "duration_seconds": 10.0,
        },
        "backend": "onnx",
        "frames_analyzed": 10,
        "scene_id": "front-porch:1",
    }
    event.metadata["story"] = story
    event.metadata["clip_started_at"] = start.isoformat()
    event.metadata["clip_duration_seconds"] = 10.0
    return story


def _open_story(page: Page) -> None:
    card = page.locator('.event-card[data-event-id="evt-001"]')
    card.locator(".event-story-play").click()
    expect(page.locator("#player-story-panel")).to_be_visible()
    expect(page.locator("#player-story-timeline .player-story-row")).to_have_count(3)


def test_mark_false_and_undo_with_keyboard(page: Page, configured_server: dict[str, Any]) -> None:
    story = _seed_story(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))
    _open_story(page)

    false_button = page.locator("#player-story-timeline .player-story-false").first
    expect(false_button).to_be_visible()
    false_button.focus()
    page.keyboard.press("Enter")

    badge = page.locator("#player-story-timeline .player-story-correction-badge").first
    expect(badge).to_have_text("Marked false")
    expect(page.locator("#player-story-correction-status")).to_contain_text("enters")
    expect(page.locator("#player-story-timeline .player-story-false")).to_have_count(2)
    expect(page.locator("#player-story-timeline .player-story-undo")).to_have_count(1)
    page.wait_for_function("() => document.activeElement.classList.contains('player-story-undo')")

    # Persisted: the badge survives a reload.
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector('.event-card[data-event-id="evt-001"]', timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    _open_story(page)
    expect(page.locator("#player-story-timeline .player-story-correction-badge")).to_have_text(
        "Marked false"
    )

    undo_button = page.locator("#player-story-timeline .player-story-undo").first
    undo_button.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#player-story-timeline .player-story-correction-badge")).to_have_count(0)
    expect(page.locator("#player-story-timeline .player-story-false")).to_have_count(3)
    expect(page.locator("#player-story-correction-status")).to_contain_text("undone")
    page.wait_for_function("() => document.activeElement.classList.contains('player-story-false')")

    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector('.event-card[data-event-id="evt-001"]', timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    _open_story(page)
    expect(page.locator("#player-story-timeline .player-story-correction-badge")).to_have_count(0)

    stored = configured_server["repository"]._events["evt-001"].metadata["story"]
    assert stored == story


def test_report_missed_and_review_in_settings(
    page: Page, configured_server: dict[str, Any]
) -> None:
    story = _seed_story(configured_server)
    base_url = str(configured_server["standalone_base_url"])
    _open_viewer(page, base_url)
    _open_story(page)

    page.select_option("#player-story-expected-action", "approaches")
    page.fill("#player-story-offset", "7")
    page.fill("#player-story-note", "walked up the path")
    page.fill("#player-story-reviewer", "operator")
    page.locator("#player-story-correction-submit").click()

    rows = page.locator("#player-story-timeline .player-story-row")
    expect(rows).to_have_count(4)
    missed_row = rows.filter(has_text="approaches")
    expect(missed_row).to_have_count(1)
    expect(missed_row.locator(".player-story-correction-badge")).to_have_text("Missed")
    expect(missed_row.locator(".player-story-false")).to_have_count(0)
    expect(page.locator("#player-story-correction-status")).to_contain_text("No track was created")

    detail = page.request.get(f"{base_url}/api/events/evt-001")
    assert detail.status == 200
    payload = detail.json()
    synthetic = [row for row in payload["story"]["timeline"] if row["action"] == "approaches"]
    assert len(synthetic) == 1
    assert synthetic[0]["track_id"] == ""
    assert payload["story"]["tracks"] == story["tracks"]
    stored = configured_server["repository"]._events["evt-001"].metadata["story"]
    assert stored == story

    # Settings -> Camera Management -> Story Corrections shows the aggregate/list.
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="camera-management"]').click()
    summary_row = page.locator("#story-corrections-summary .story-corrections-summary-row").first
    expect(summary_row).to_contain_text("front-porch")
    expect(summary_row).to_contain_text("approaches")
    review_item = page.locator("#story-corrections-list .story-correction-item").first
    expect(review_item).to_contain_text("Missed")
    expect(review_item.locator(".story-correction-undo")).to_be_visible()


def test_phone_layout_keeps_correction_controls_usable(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _seed_story(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]), width=390, height=844)
    _open_story(page)

    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    for selector in (
        "#player-story-timeline .player-story-false",
        "#player-story-correction-submit",
    ):
        target = page.locator(selector).first
        expect(target).to_be_visible()
        box = target.bounding_box()
        assert box is not None, selector
        assert box["width"] >= 44, (selector, box)
        assert box["height"] >= 44, (selector, box)

    # The form stacks into one column and still fits the phone viewport.
    fieldset = page.locator(".player-story-correction-fieldset")
    box = fieldset.bounding_box()
    assert box is not None
    assert box["x"] >= 0
    assert box["x"] + box["width"] <= 390
    story = configured_server["repository"]._events["evt-001"].metadata["story"]
    assert story["summary"] == "A courier entered, paused, and left."
