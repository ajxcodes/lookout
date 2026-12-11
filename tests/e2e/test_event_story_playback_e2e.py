"""E2E: the player story panel is visible, synced, and accessible (#238, TR-8).

The persisted story is seeded on ``evt-001`` before the page loads. The test
opens the event from the card's "Play story" link, checks the player-owned
summary/timeline, drives the synchronized highlight, exercises the keyboard
disclosure, and proves the stored MP4 bytes never change.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _open_viewer(page: Page, base_url: str) -> None:
    page.set_viewport_size({"width": 1280, "height": 800})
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
            },
            {
                "at": (start + timedelta(seconds=6)).isoformat(),
                "action": "pauses",
                "entity": "courier",
                "confidence": 0.8,
            },
            {
                "at": (start + timedelta(seconds=9)).isoformat(),
                "action": "leaves",
                "entity": "courier",
                "confidence": 0.8,
            },
        ],
        "tracks": [],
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
    return story


def test_story_panel_syncs_and_stays_accessible(
    page: Page, configured_server: dict[str, Any]
) -> None:
    story = _seed_story(configured_server)
    summary = story["summary"]
    media_path = Path(configured_server["env"]["media_dir"]) / "front-porch" / "evt-001.mp4"
    before = media_path.read_bytes()

    _open_viewer(page, str(configured_server["standalone_base_url"]))

    card = page.locator('.event-card[data-event-id="evt-001"]')
    expect(card.locator(".event-story-play")).to_have_count(1)
    card.locator(".event-story-play").click()

    # AC1: the player now shows a Story control.
    story_button = page.locator("#player-story-btn")
    expect(story_button).to_be_visible()
    expect(story_button).to_have_attribute("aria-expanded", "true")

    # AC2: the panel carries the summary and the full timeline.
    panel = page.locator("#player-story-panel")
    expect(panel).to_be_visible()
    expect(page.locator("#player-story-summary")).to_have_text(summary)
    expect(page.locator("#player-story-timeline .player-story-row")).to_have_count(3)

    # The panel is focused on open, and it is a labelled region.
    expect(panel).to_have_attribute("role", "region")
    expect(panel).to_have_attribute("aria-labelledby", "player-story-title")
    assert page.evaluate("() => document.activeElement && document.activeElement.id") == (
        "player-story-panel"
    )

    # AC2: at t=6 the "pauses" step is the only highlighted row. Pause first so
    # no queued timeupdate can race the manual sync.
    page.evaluate(
        """() => {
            const player = window.lookoutApp.eventPlayer;
            if (player.video) player.video.pause();
        }"""
    )
    page.wait_for_timeout(300)
    page.evaluate("() => window.lookoutApp.eventPlayer.updateStoryPlayback(6)")
    active = page.locator('#player-story-timeline .player-story-row[aria-current="step"]')
    expect(active).to_have_count(1)
    expect(active).to_have_attribute("aria-current", "step")
    expect(active).to_contain_text("pauses")
    expect(page.locator("#player-story-status")).to_contain_text("Step 2 of 3")

    # AC5: Enter opens the disclosure and Escape closes it, returning focus.
    page.evaluate("() => window.lookoutApp.eventPlayer.setStoryOpen(false)")
    page.evaluate("() => document.querySelector('#player-story-btn').focus()")
    page.keyboard.press("Enter")
    expect(panel).to_be_visible()
    assert page.evaluate("() => document.activeElement && document.activeElement.id") == (
        "player-story-panel"
    )
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(story_button).to_be_focused()

    # AC3: the card details and the AI drawer keep their story content.
    expect(card.locator("details.event-story")).to_have_count(1)
    expect(card.locator(".event-story-summary")).to_contain_text(summary)
    expect(page.locator("#ai-story-block .ai-story-summary")).to_contain_text(summary)
    expect(page.locator("#ai-story-block")).not_to_have_attribute("hidden", "")

    # AC4: playback does not rewrite or re-encode the stored MP4.
    expect(story_button).to_be_visible()
    after = media_path.read_bytes()
    assert after == before
