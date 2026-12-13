"""Playwright E2E: per-camera storage usage, day delete, and over-quota surface (#291)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.media_inventory import write_export_manifest

pytestmark = pytest.mark.e2e

CAMERA = "front-porch"
OTHER = "backyard"


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def _segment(media: Path, camera: str, when: datetime, size: int = 100) -> Path:
    path = media / "continuous" / camera / f"{when:%Y-%m-%d_%H-%M-%S}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42fake-segment" + b"x" * size)
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _open_storage(page: Page, base_url: str) -> None:
    page.goto(base_url)
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)
    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="storage"]').click()
    expect(page.locator("#storage-camera-usage")).to_be_visible()


def _open_recordings(page: Page, base_url: str, day: str) -> None:
    page.goto(base_url)
    page.wait_for_function("() => Boolean(window.lookoutApp)", timeout=15000)
    page.locator("#recordings-tab").click()
    page.locator("#recordings-day").fill(day)
    page.locator("#recordings-day").dispatch_event("change")
    page.wait_for_selector(".recording-segment", timeout=15000)


def test_storage_usage_and_day_delete_flow(page: Page, configured_server: dict[str, Any]) -> None:
    """SS-25: usage/forecast render, day delete runs, event media survives."""
    env = configured_server["env"]
    media = Path(env["storage_dir"])
    now = datetime.now().astimezone()
    day = now.date().isoformat()
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    old = _segment(media, CAMERA, start_of_day + timedelta(minutes=5))
    newer = _segment(media, CAMERA, start_of_day + timedelta(minutes=10))
    other_media = _segment(media, OTHER, start_of_day + timedelta(minutes=15))

    exports = media / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    export_id = "f" * 32
    export_path = exports / f"{export_id}.mp4"
    export_path.write_bytes(b"e" * 300)
    write_export_manifest(
        exports,
        export_id,
        CAMERA,
        start_of_day + timedelta(minutes=6),
        start_of_day + timedelta(minutes=8),
        300,
    )

    events = media / "events"
    events.mkdir(parents=True, exist_ok=True)
    event_clip = events / "e2e-291-event.mp4"
    event_clip.write_bytes(b"v" * 400)
    configured_server["repository"]._events["evt-291"] = CameraEvent(
        id="evt-291",
        camera_id=CAMERA,
        timestamp=start_of_day + timedelta(minutes=7),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="E2E event",
        media_uri="/media/events/e2e-291-event.mp4",
    )

    base_url = configured_server["standalone_base_url"]
    _open_storage(page, base_url)
    row = page.locator(".storage-camera-row", has_text="Front Porch")
    expect(row).to_be_visible()
    expect(page.locator("#storage-forecast")).to_contain_text("Retention")

    _open_recordings(page, base_url, day)
    page.locator("#recordings-delete-start").fill(start_of_day.strftime("%H:%M:%S"))
    page.locator("#recordings-delete-end").fill(
        (start_of_day + timedelta(minutes=20)).strftime("%H:%M:%S")
    )
    page.locator("#recordings-delete-preview-btn").click()
    expect(page.locator("#recordings-delete-status")).to_contain_text("Ready to confirm")
    expect(page.locator(".recordings-delete-summary")).to_contain_text("segment(s)")

    page.locator("#recordings-delete-confirm-btn").click()
    expect(page.locator("#recordings-delete-status")).to_contain_text("Event clips", timeout=15000)

    assert not old.exists()
    assert not newer.exists()
    assert not export_path.exists()
    assert other_media.exists()
    assert event_clip.exists()

    usage = page.request.get(f"{base_url}/api/storage/cameras/{CAMERA}").json()
    assert usage["classes"]["continuous"]["count"] == 0


def test_over_quota_badge_and_health_surface(page: Page, configured_server: dict[str, Any]) -> None:
    """SS-26: a tiny camera cap shows over_quota in Storage, status, and health."""
    media = Path(configured_server["env"]["storage_dir"])
    configured_server["app"].state.config.continuous_recording.enabled = True
    now = datetime.now().astimezone()
    _segment(media, CAMERA, now - timedelta(seconds=5), size=5000)

    base_url = configured_server["standalone_base_url"]
    patched = page.request.patch(
        f"{base_url}/api/storage/cameras/{CAMERA}",
        data={"max_storage_gb": 0.000001},
    )
    assert patched.status == 200, patched.text()

    _open_storage(page, base_url)
    badge = page.locator(".storage-usage-badge").first
    expect(badge).to_contain_text("Over quota")

    status = page.request.get(f"{base_url}/api/recordings/status").json()
    assert status[CAMERA]["over_quota"] is True

    # /health normally serves the monitor's cached snapshot; force a fresh probe
    # so this assertion observes the just-applied cap deterministically.
    configured_server["app"].state.runtime_health_snapshot = None
    health = page.request.get(f"{base_url}/health")
    assert health.status == 200
    body = health.json()
    assert body["checks"]["storage"]["ok"] is False
    assert f"storage_over_quota:{CAMERA}" in body["reasons"]

    page.set_viewport_size({"width": 390, "height": 844})
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1
