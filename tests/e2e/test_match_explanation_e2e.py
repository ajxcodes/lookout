"""E2E: match-confidence explanation on the player at phone widths (#294)."""

from __future__ import annotations

import io
from datetime import timedelta
from typing import Any

import httpx
import pytest
from PIL import Image
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

EVENT_ID = "evt-001"
REFERENCE = "/media/entities/pet-mochi/ref.png"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (205, 150, 70)).save(buffer, "PNG")
    return buffer.getvalue()


def _open_viewer(page: Page, base_url: str, width: int = 390, height: int = 844) -> None:
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".camera-chip", timeout=45000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=15000)
    page.wait_for_selector(f'.event-card[data-event-id="{EVENT_ID}"]', timeout=45000)
    page.wait_for_timeout(300)


def _enroll_pet(configured_server: dict[str, Any]) -> None:
    base_url = str(configured_server["standalone_base_url"])
    response = httpx.post(
        f"{base_url}/api/entities/pet-mochi/photos",
        files={"file": ("ref.png", _png(), "image/png")},
        data={"name": "Mochi", "entity_type": "pet"},
    )
    assert response.status_code == 200, response.text


def _matched_block() -> dict[str, Any]:
    return {
        "version": 1,
        "status": "matched",
        "min_confidence": 0.6,
        "ambiguity_margin": 0.1,
        "photo_threshold": 0.85,
        "boxes": [
            {
                "box_index": 0,
                "label": "dog",
                "entity_type": "pet",
                "status": "matched",
                "reason": None,
                "reason_label": None,
                "entity_id": "pet-mochi",
                "entity_name": "Mochi",
                "score": 0.9123,
                "source": "reference_photo",
                "source_label": "pet photo",
                "threshold": 0.85,
                "threshold_met": True,
                "margin_met": True,
                "reference": REFERENCE,
                "catalog_url": "api/entities/pet-mochi",
                "candidates": [
                    {
                        "entity_id": "pet-mochi",
                        "name": "Mochi",
                        "score": 0.9123,
                        "source": "reference_photo",
                        "source_label": "pet photo",
                        "threshold": 0.85,
                        "gate_met": True,
                        "accepted": True,
                    }
                ],
            }
        ],
    }


def _seed_matched(
    configured_server: dict[str, Any], *, story_entity: str | None = None
) -> dict[str, Any]:
    from lookout.domain.models import BoundingBox, EventCategory

    _enroll_pet(configured_server)
    event = configured_server["repository"]._events[EVENT_ID]
    event.category = EventCategory.KNOWN_PET
    event.matched_entities = ["Mochi"]
    event.pet_id = "pet-mochi"
    event.metrics.bounding_boxes = [
        BoundingBox(
            "dog",
            0.9,
            0.1,
            0.1,
            0.5,
            0.5,
            entity_id="pet-mochi",
            entity_name="Mochi",
        )
    ]
    event.metadata["identity_match"] = _matched_block()
    if story_entity is not None:
        _seed_story(configured_server, story_entity)
    return event


def _seed_unknown(configured_server: dict[str, Any]) -> dict[str, Any]:
    from lookout.domain.models import BoundingBox

    event = configured_server["repository"]._events[EVENT_ID]
    event.matched_entities = []
    event.pet_id = None
    event.metrics.bounding_boxes = [BoundingBox("dog", 0.9, 0.1, 0.1, 0.5, 0.5)]
    event.metadata["identity_match"] = {
        "version": 1,
        "status": "unknown",
        "min_confidence": 0.6,
        "ambiguity_margin": 0.1,
        "photo_threshold": 0.85,
        "boxes": [
            {
                "box_index": 0,
                "label": "dog",
                "entity_type": "pet",
                "status": "unknown",
                "reason": "below_threshold",
                "reason_label": "Below the confidence threshold",
                "entity_id": None,
                "entity_name": None,
                "score": 0.4,
                "source": "reference_photo",
                "source_label": "pet photo",
                "threshold": 0.85,
                "threshold_met": False,
                "margin_met": True,
                "reference": None,
                "candidates": [
                    {
                        "entity_id": "pet-mochi",
                        "name": "Mochi",
                        "score": 0.4,
                        "source": "reference_photo",
                        "source_label": "pet photo",
                        "threshold": 0.85,
                        "gate_met": False,
                        "accepted": False,
                    }
                ],
            }
        ],
    }
    return event


def _seed_story(configured_server: dict[str, Any], entity: str) -> dict[str, Any]:
    event = configured_server["repository"]._events[EVENT_ID]
    start = event.timestamp
    story = {
        "version": 1,
        "summary": f"{entity} moved through the yard.",
        "timeline": [
            {
                "at": (start + timedelta(seconds=2)).isoformat(),
                "action": "enters",
                "entity": entity,
                "zone_id": "porch",
                "confidence": 0.9,
                "track_id": "trk-1",
                "related_track_id": None,
            },
        ],
        "tracks": [{"track_id": "trk-1", "entity": entity, "label": "dog"}],
        "window": {
            "start": start.isoformat(),
            "end": (start + timedelta(seconds=10)).isoformat(),
            "duration_seconds": 10.0,
        },
        "backend": "onnx",
        "frames_analyzed": 10,
        "scene_id": "front-porch:294",
    }
    event.metadata["story"] = story
    event.metadata["clip_started_at"] = start.isoformat()
    event.metadata["clip_duration_seconds"] = 10.0
    return story


def _play_event(page: Page) -> None:
    page.locator(f'.event-card[data-event-id="{EVENT_ID}"]').first.click()
    page.wait_for_timeout(300)


# TR-20 / AC1 + AC3 — a confident match is readable, focusable, and non-overflowing.
def test_confident_match_explanation_is_readable_at_phone_width(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _seed_matched(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))
    _play_event(page)

    explanation = page.locator("#ai-details-match-explanation")
    expect(explanation).to_be_visible()
    expect(explanation).to_contain_text("Mochi")
    expect(explanation).to_contain_text("0.912")
    expect(explanation).to_contain_text("pet photo")
    expect(explanation).to_contain_text("0.850")

    photo = explanation.locator("img.match-explanation-photo")
    expect(photo).to_have_count(1)
    page.wait_for_function(
        "() => {"
        "  const selector = '#ai-details-match-explanation img.match-explanation-photo';"
        "  const img = document.querySelector(selector);"
        "  return !!img && img.complete && img.naturalWidth > 0;"
        "}"
    )

    overflow = page.evaluate(
        "() => {"
        "  const el = document.querySelector('#ai-details-match-explanation');"
        "  return el ? el.scrollWidth - el.clientWidth : 999;"
        "}"
    )
    assert overflow <= 1, f"the explanation overflows its phone column by {overflow}px"

    anchor = explanation.locator("a.match-explanation-action")
    expect(anchor).to_have_count(1)
    page.locator("#ai-details-close-btn").focus()
    page.keyboard.press("Tab")
    page.wait_for_function(
        "() => document.activeElement"
        " && document.activeElement.classList.contains('match-explanation-action')"
    )
    page.keyboard.press("Enter")

    expect(page.locator("#settings-modal")).to_be_visible()
    expect(page.locator('[data-settings-panel="entity-catalog"]')).to_be_visible()
    page.wait_for_function(
        "() => !!document.querySelector('#entity-catalog-list [data-entity-id=\"pet-mochi\"]')"
    )
    page.wait_for_function(
        "() => document.activeElement && document.activeElement.classList.contains('entity-edit')"
    )


# TR-21 / AC2 — an unknown detection names the reason and renders no photo.
def test_unknown_explanation_has_no_photo_and_names_reason(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _seed_unknown(configured_server)
    _open_viewer(page, str(configured_server["standalone_base_url"]))
    _play_event(page)

    explanation = page.locator("#ai-details-match-explanation")
    expect(explanation).to_be_visible()
    expect(explanation).to_contain_text("Below the confidence threshold")
    expect(explanation).to_contain_text("Mochi")
    expect(explanation).to_contain_text("0.400")
    expect(explanation.locator("img")).to_have_count(0)
    expect(explanation.locator(".match-explanation-rejected")).to_have_count(1)

    detail = httpx.get(f"{configured_server['standalone_base_url']}/api/events/{EVENT_ID}").json()
    assert detail["matched_references"] == []


# TR-22 / AC1 — "Correct this match" posts one false story correction and goes away.
def test_correct_this_match_marks_the_story_action_false(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _seed_matched(configured_server, story_entity="Mochi")
    _open_viewer(page, str(configured_server["standalone_base_url"]), width=1280, height=800)

    page.evaluate(
        "(id) => window.lookoutApp.playEvent("
        "window.lookoutApp.events.find((event) => event.id === id), { openStory: true })",
        EVENT_ID,
    )
    expect(page.locator("#player-story-panel")).to_be_visible()

    story_explanation = page.locator("#player-story-match-explanation")
    expect(story_explanation).to_be_visible()
    button = story_explanation.locator("button.match-explanation-action")
    expect(button).to_have_count(1)
    button.click()

    expect(
        page.locator("#player-story-timeline .player-story-correction-badge").first
    ).to_have_text("Marked false")
    expect(story_explanation.locator("button.match-explanation-action")).to_have_count(0)

    corrections = httpx.get(
        f"{configured_server['standalone_base_url']}/api/events/{EVENT_ID}/story-corrections"
    ).json()
    assert corrections["total"] == 1
    assert corrections["corrections"][0]["kind"] == "false"
    assert corrections["corrections"][0]["entity"] == "Mochi"
