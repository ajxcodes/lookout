"""E2E: focus stages shrink-wrap snapshot media on phones (#236)."""

from __future__ import annotations

import io
from datetime import timedelta
from typing import Any

import pytest
from PIL import Image
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

VIEWPORTS = ((390, 844), (360, 740))
SNAPSHOT_EVENT = "evt-002"
CLIP_EVENT = "evt-001"
SNAPSHOT_ROUTE = "**/media/front-porch/evt-002.jpg"
PROBE = """() => {
  const rect = (selector) => {
    const el = document.querySelector(selector);
    return el ? el.getBoundingClientRect() : null;
  };
  const stage = rect('#focus-stage');
  const container = rect('#video-container');
  const image = rect('#snapshot-card-img');
  const reveal = rect('#focus-reveal-controls-btn');
  const timeline = rect('.timeline-section');
  return {
    stage: stage && stage.height,
    stageTop: stage && stage.top,
    stageBottom: stage && stage.bottom,
    container: container && container.height,
    image: image && image.height,
    reveal: reveal && {top: reveal.top, bottom: reveal.bottom, height: reveal.height},
    eventsTop: timeline && timeline.top,
    page: document.documentElement.scrollHeight,
    available: parseFloat(getComputedStyle(document.querySelector('#focus-stage'))
      .getPropertyValue('--focus-available-height')),
    snapshotOnly: document.querySelector('#video-container').classList.contains('snapshot-only'),
    objectFit: getComputedStyle(document.querySelector('.video-player')).objectFit,
  };
}"""
PLAY = """(id) => window.lookoutApp.playEvent(
  window.lookoutApp.events.find((event) => event.id === id)
)"""
PLAY_STORY = """(id) => window.lookoutApp.playEvent(
  window.lookoutApp.events.find((event) => event.id === id),
  { openStory: true }
)"""


def _jpeg(width: int = 1200, height: int = 800) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (30, 64, 96)).save(buffer, "JPEG")
    return buffer.getvalue()


def _open_viewer(page: Page, base_url: str) -> None:
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)
    page.wait_for_selector(".event-card", timeout=45000)
    page.wait_for_timeout(300)


def _seed_story(configured_server: dict[str, Any]) -> dict[str, Any]:
    event = configured_server["repository"]._events[CLIP_EVENT]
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


def test_snapshot_stage_shrink_wraps_media_on_phone(
    page: Page, configured_server: dict[str, Any]
) -> None:
    page.route(
        SNAPSHOT_ROUTE,
        lambda route: route.fulfill(status=200, content_type="image/jpeg", body=_jpeg()),
    )
    base_url = str(configured_server["standalone_base_url"])

    for width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        _open_viewer(page, base_url)
        page.evaluate(PLAY, SNAPSHOT_EVENT)
        page.wait_for_function(
            "() => document.querySelector('#video-container').classList.contains('snapshot-only')",
            timeout=15000,
        )
        page.wait_for_function(
            "() => { const img = document.querySelector('#snapshot-card-img');"
            " return img && img.complete && img.naturalWidth > 0; }",
            timeout=15000,
        )
        page.wait_for_timeout(300)
        snapshot: dict[str, Any] = page.evaluate(PROBE)
        assert snapshot["stage"] - snapshot["image"] <= 100, snapshot
        assert snapshot["container"] - snapshot["image"] <= 100, snapshot
        assert snapshot["eventsTop"] < height, snapshot
        assert snapshot["page"] < 2000, snapshot

        page.evaluate("() => window.lookoutApp.setControlsVisible(false)")
        page.wait_for_timeout(150)
        revealed: dict[str, Any] = page.evaluate(PROBE)
        assert revealed["reveal"] is not None, revealed
        assert revealed["reveal"]["bottom"] <= revealed["stageBottom"] + 0.5, revealed
        assert revealed["reveal"]["top"] >= revealed["stageTop"] - 0.5, revealed

        page.evaluate(
            "() => { const stage = document.querySelector('#focus-stage');"
            " stage.classList.add('maximized'); window.lookoutApp.fitFocusStage(); }"
        )
        page.wait_for_timeout(150)
        immersive: dict[str, Any] = page.evaluate(PROBE)
        assert immersive["container"] >= height - 100, immersive
        page.evaluate(
            "() => { const stage = document.querySelector('#focus-stage');"
            " stage.classList.remove('maximized'); window.lookoutApp.fitFocusStage(); }"
        )


def test_event_video_stage_stays_fitted_on_phone(
    page: Page, configured_server: dict[str, Any]
) -> None:
    _seed_story(configured_server)
    base_url = str(configured_server["standalone_base_url"])

    for width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        _open_viewer(page, base_url)
        page.evaluate(PLAY_STORY, CLIP_EVENT)
        page.wait_for_function(
            "() => !document.querySelector('#video-container').classList.contains('snapshot-only')",
            timeout=15000,
        )
        page.wait_for_selector("#player-story-panel", state="visible", timeout=15000)
        page.wait_for_timeout(500)
        clip: dict[str, Any] = page.evaluate(PROBE)
        assert not clip["snapshotOnly"], clip
        assert clip["objectFit"] == "contain", clip
        assert abs(clip["stage"] - clip["available"]) <= 1.0, clip
        assert clip["stage"] <= height, clip
        assert clip["stageTop"] + clip["stage"] <= height + 1, clip
        assert clip["page"] < 2000, clip


def test_missing_snapshot_image_keeps_a_usable_stage(
    page: Page, configured_server: dict[str, Any]
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.route(
        SNAPSHOT_ROUTE,
        lambda route: route.fulfill(status=404, body=""),
    )

    _open_viewer(page, str(configured_server["standalone_base_url"]))
    page.evaluate(PLAY, SNAPSHOT_EVENT)
    page.wait_for_function(
        "() => document.querySelector('#video-container').classList.contains('snapshot-only')",
        timeout=15000,
    )
    page.wait_for_timeout(500)
    purged: dict[str, Any] = page.evaluate(PROBE)
    assert 150 <= purged["stage"] <= 300, purged
    assert purged["eventsTop"] < 844, purged
    assert purged["page"] < 2000, purged
