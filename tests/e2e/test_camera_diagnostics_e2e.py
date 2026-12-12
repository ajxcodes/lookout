"""Playwright E2E for the phone-safe, redacted camera diagnostics panel (#288)."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e

SECRET = "rtsp://user:pass@10.0.0.5/live?token=SECRET"
ERROR_AT = "2026-12-12T18:00:00+00:00"
RECOVERED_AT = "2026-12-12T17:59:00+00:00"


def _payload(camera_id: str) -> dict[str, Any]:
    return {
        "camera": {
            "id": camera_id,
            "name": camera_id.replace("-", " ").title(),
            "provider": None,
            "enabled": True,
        },
        "generated_at": ERROR_AT,
        "summary": {
            "state": "failing",
            "label": "Failing",
            "detail": f"3 consecutive capture error(s); last MediaCaptureError · {SECRET}",
        },
        "recorder": {
            "available": True,
            "state": "recording",
            "running": True,
            "healthy": True,
            "supported": True,
            "unsupported_reason": None,
            "enabled": True,
            "last_error": None,
            "failure_reason": None,
            "last_segment": "12-00-00.mp4",
            "last_segment_at": ERROR_AT,
            "last_segment_age_seconds": 60,
            "segments_written": 4,
            "bytes_written": 1024,
            "restart_count": 0,
            "backoff_seconds": 1,
        },
        "buffer": {
            "available": True,
            "frames": 12,
            "seconds": 45,
            "bytes": 2048,
            "max_seconds": 45,
            "max_bytes": 1048576,
            "capacity_used_percent": 0.2,
            "pressure": False,
            "latest_age_seconds": 1.2,
            "dropped_age": 0,
            "dropped_pressure": 0,
        },
        "sampling": {
            "available": True,
            "status": "failing",
            "detail": f"3 consecutive capture error(s); last MediaCaptureError · {SECRET}",
            "errors": 3,
            "consecutive_failures": 3,
            "interval_seconds": 6,
            "last_error": "MediaCaptureError",
            "last_error_at": ERROR_AT,
            "last_successful_sample_at": None,
            "recovered_at": RECOVERED_AT,
        },
        "detection": {
            "available": True,
            "enabled": True,
            "mode": "local",
            "running": True,
            "candidates": 4,
            "deduped": 1,
            "dropped_busy": 0,
            "ai_runs": 2,
            "ai_classified": 2,
            "recorded": 1,
            "threshold": 0.015,
            "min_frames": 1,
            "cooldown_seconds": 30,
            "last_motion_at": ERROR_AT,
            "last_ai_at": None,
            "last_recorded_at": None,
        },
        "rtsp": {
            "available": True,
            "requested_rtsp_port": 8554,
            "rtsp_port": 8554,
            "rtsp_port_source": "configured",
            "rtsp_bound": True,
            "rtsp_port_conflict": False,
            "last_bind_error": None,
            "rtsp_url": "rtsp://127.0.0.1:8554",
        },
        "stream": {
            "available": True,
            "status": "ok",
            "classification": "unknown",
            "error": None,
            "consecutive_failures": 0,
            "retry_after_seconds": 0,
            "backoff_active": False,
            "source_scheme": "rtsp",
        },
        "audio": {
            "available": False,
            "enabled": True,
            "record_audio": True,
            "reason": "model_format_unsupported",
            "model_path": "models/yamnet.tflite",
            "class_map_path": "models/yamnet_class_map.csv",
        },
        "events": {
            "available": True,
            "last_event_at": ERROR_AT,
            "last_event_age_seconds": 120,
            "silent": False,
            "silence_age_seconds": 120,
            "threshold_seconds": 14400,
        },
        "notifications": {
            "available": True,
            "configured": True,
            "ok": True,
            "reasons": [],
            "targets": [
                {
                    "name": "phone",
                    "target_type": "ntfy",
                    "enabled": True,
                    "destination": "https://ntfy.sh/<redacted>",
                    "last_success_at": None,
                    "last_failure_at": None,
                    "last_error": None,
                }
            ],
        },
        "logs": {"url": f"/api/cameras/{camera_id}/diagnostics/logs", "since": ERROR_AT},
    }


def test_camera_diagnostics_panel_is_phone_safe_and_redacted(
    page: Page, configured_server: dict[str, Any]
) -> None:
    """TR-18 (AC1/AC4): 390×844 card shows failing + timestamps and leaks nothing."""
    base_url = configured_server["standalone_base_url"]
    page.set_viewport_size({"width": 390, "height": 844})

    def diagnostics_route(route: Any) -> None:
        match = re.search(r"/api/cameras/([^/]+)/diagnostics", route.request.url)
        camera_id = unquote(match.group(1)) if match else "front-porch"
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_payload(camera_id)),
        )

    page.route("**/api/cameras/*/diagnostics", diagnostics_route)
    page.route(
        "**/api/native/status",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({})
        ),
    )

    page.goto(base_url)
    expect(page.locator(".brand-logo")).to_be_visible()

    page.locator("#open-settings-btn").click()
    expect(page.locator("#settings-modal")).to_be_visible()
    page.locator('[data-settings-tab="camera-management"]').click()

    card = page.locator('[data-diagnostics-camera="front-porch"]')
    expect(card).to_be_visible()
    sampling = card.locator('[data-diagnostics-field="sampling"]')
    expect(sampling).to_contain_text("failing")
    expect(card.locator('[data-diagnostics-field="sampling-error"]')).to_contain_text(
        "MediaCaptureError"
    )
    expect(card.locator('[data-diagnostics-field="sampling-error-at"]')).to_contain_text(ERROR_AT)
    expect(card.locator('[data-diagnostics-field="sampling-recovery"]')).to_contain_text(
        RECOVERED_AT
    )

    text = card.inner_text()
    for secret in ("SECRET", "pass@", "10.0.0.5"):
        assert secret not in text, secret

    box = card.bounding_box()
    assert box is not None
    assert box["x"] >= 0, box
    assert box["x"] + box["width"] <= 390, box
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
