"""TR-27…TR-30: continuous recordings browse/play, lane, states, and export UI."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

CAMERA = "front-porch"


def _seed(configured_server: dict[str, Any]) -> str:
    day = (datetime.now().astimezone() - timedelta(days=1)).date().isoformat()
    base = Path(configured_server["env"]["storage_dir"])
    camera_dir = base / "continuous" / CAMERA
    camera_dir.mkdir(parents=True, exist_ok=True)
    for hour in (0, 6, 12):
        (camera_dir / f"{day}_{hour:02d}-00-00.mp4").write_bytes(
            b"\x00\x00\x00\x18ftypmp42fake-segment"
        )
    cfg = configured_server["app"].state.config
    cfg.continuous_recording.enabled = True
    cfg.continuous_recording.segment_seconds = 3600
    return day


def _open_recordings(page: Page, base_url: str, day: str) -> None:
    page.goto(base_url)
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)
    page.locator("#recordings-tab").click()
    page.locator("#recordings-day").fill(day)
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_selector(".recording-segment", timeout=15000)


def test_browse_and_play_continuous_segments(page: Page, configured_server: dict[str, Any]) -> None:
    day = _seed(configured_server)
    base_url = configured_server["standalone_base_url"]
    _open_recordings(page, base_url, day)

    rows = page.locator(".recording-segment")
    expect(rows).to_have_count(3)
    expect(page.locator(".recording-gap")).to_have_count(2)

    rows.nth(2).click()
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.media_uri.includes('12-00-00')",
        timeout=15000,
    )


def test_coverage_lane_opens_covering_segment_and_reports_uncovered(
    page: Page, configured_server: dict[str, Any]
) -> None:
    day = _seed(configured_server)
    base_url = configured_server["standalone_base_url"]
    _open_recordings(page, base_url, day)

    page.locator(".recording-segment").nth(0).click()
    page.wait_for_selector(".sd-coverage-track", timeout=15000)
    lane = page.locator(".sd-coverage-track")
    box = lane.bounding_box()
    assert box is not None

    lane.click(position={"x": box["width"] * (12.25 / 24), "y": box["height"] / 2})
    page.wait_for_function(
        "() => window.lookoutApp.currentEventItem"
        " && window.lookoutApp.currentEventItem.media_uri.includes('12-00-00')",
        timeout=15000,
    )

    lane.click(position={"x": box["width"] * (18 / 24), "y": box["height"] / 2})
    page.wait_for_function(
        "() => { const el = document.querySelector('.sd-coverage-status');"
        " return el && el.textContent.includes('No recording'); }",
        timeout=15000,
    )


def test_unsupported_and_empty_states_no_horizontal_overflow(
    page: Page, configured_server: dict[str, Any]
) -> None:
    from lookout.config.schema import CameraConfig

    day = _seed(configured_server)
    cfg = configured_server["app"].state.config
    cfg.cameras.append(
        CameraConfig(id="ring1", name="Ring", stream_url="ring://1", provider="ring")
    )
    base_url = configured_server["standalone_base_url"]

    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base_url)
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)

    page.locator("#events-tab").focus()
    page.keyboard.press("ArrowRight")
    page.wait_for_function(
        "() => document.activeElement && document.activeElement.id === 'recordings-tab'",
        timeout=15000,
    )
    assert page.locator("#recordings-tab").get_attribute("aria-selected") == "true"

    page.locator("#recordings-day").fill(day)
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_selector(".recording-segment", timeout=15000)

    page.locator("#recordings-camera").select_option("ring1")
    page.wait_for_function(
        "() => { const el = document.querySelector('.recordings-empty');"
        ' return el && el.textContent.includes("isn\'t supported"); }',
        timeout=15000,
    )
    expect(page.locator(".recordings-empty")).to_contain_text("Ring continuous recording")

    page.locator("#recordings-camera").select_option(CAMERA)
    page.locator("#recordings-day").fill("2020-01-01")
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_function(
        "() => { const el = document.querySelector('.recordings-empty');"
        " return el && el.textContent.includes('No continuous recordings'); }",
        timeout=15000,
    )
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")


def test_export_ui_states_and_download(page: Page, configured_server: dict[str, Any]) -> None:
    day = _seed(configured_server)
    base_url = configured_server["standalone_base_url"]
    state = {"phase": "ready"}
    export_id = "a" * 32

    def fulfil_post(route: Any) -> None:
        route.fulfill(
            status=202,
            content_type="application/json",
            body=json.dumps(
                {
                    "export_id": export_id,
                    "state": "running",
                    "camera_id": CAMERA,
                    "status_url": f"/api/recordings/exports/{export_id}",
                    "download_url": None,
                    "media_uri": None,
                }
            ),
        )

    def fulfil_status(route: Any) -> None:
        if state["phase"] == "ready":
            body = {
                "export_id": export_id,
                "state": "ready",
                "camera_id": CAMERA,
                "media_uri": f"/media/exports/{export_id}.mp4",
                "filename": "front-porch_export.mp4",
                "size": 10,
                "range_seconds": 1800,
            }
        else:
            body = {
                "export_id": export_id,
                "state": "failed",
                "camera_id": CAMERA,
                "detail": "Export range has no continuous recording",
            }
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/recordings/exports", fulfil_post)
    page.route("**/api/recordings/exports/*", fulfil_status)

    _open_recordings(page, base_url, day)
    page.locator("#recordings-export-start").fill("12:00:00")
    page.locator("#recordings-export-end").fill("12:30:00")
    page.locator("#recordings-export-btn").click()
    expect(page.locator("#recordings-export-status")).to_contain_text("Preparing export")

    page.wait_for_function(
        "() => { const el = document.querySelector('#recordings-export-status');"
        " return el && el.textContent.includes('Export ready'); }",
        timeout=15000,
    )
    link = page.locator(".recordings-export-download")
    expect(link).to_have_attribute("href", f"/media/exports/{export_id}.mp4")

    state["phase"] = "failed"
    page.locator("#recordings-export-start").fill("12:00:00")
    page.locator("#recordings-export-end").fill("12:30:00")
    page.locator("#recordings-export-btn").click()
    page.wait_for_function(
        "() => { const el = document.querySelector('#recordings-export-status');"
        " return el && el.textContent.includes('no continuous recording'); }",
        timeout=15000,
    )
