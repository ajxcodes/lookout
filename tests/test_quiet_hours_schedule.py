"""TR-15 through TR-17: multi-window quiet hours, overrides, and timezone status."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from lookout.adapters.ntfy import NotificationRuntime, NotificationTargetRuntime
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    LookoutConfig,
    NotificationControlsConfig,
    QuietHoursWindowConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.timezones import timezone_status


class FakeDispatcher:
    last_status_code = 200
    last_error = None

    def __init__(self) -> None:
        self.sent = 0

    async def send_notification(self, **kwargs):  # type: ignore[no-untyped-def]
        self.sent += 1
        return True


def _event(event_id: str, camera: str) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id=camera,
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected",
        metadata={"detection_type": "person"},
    )


def _deliver(now, camera, controls, cameras=None):
    dispatcher = FakeDispatcher()
    target = NotificationTargetRuntime(
        name="fake",
        target_type="ntfy",
        destination="https://ntfy.sh/fake",
        threshold=ThreatLevel.LOW,
        dispatcher=dispatcher,
    )
    runtime = NotificationRuntime(
        targets=[target],
        controls=controls,
        timezone="UTC",
        cameras=cameras,
        clock=lambda: now,
    )
    ok = asyncio.run(runtime.send_notification(_event("e", camera)))
    return ok, dispatcher.sent


def test_multiple_windows_and_day_of_week_quiet_hours() -> None:
    """TR-15: multiple global windows and day-of-week filtering behave correctly."""
    controls = NotificationControlsConfig(
        quiet_hours=[
            QuietHoursWindowConfig(start="12:00", end="13:00"),
            QuietHoursWindowConfig(start="22:00", end="06:00", days=[0]),
        ],
        timezone="UTC",
    )
    assert _deliver(datetime(2026, 1, 5, 12, 30, tzinfo=UTC), "cam1", controls)[0] is False
    assert _deliver(datetime(2026, 1, 5, 14, 0, tzinfo=UTC), "cam1", controls)[0] is True
    assert _deliver(datetime(2026, 1, 5, 23, 30, tzinfo=UTC), "cam1", controls)[0] is False
    assert _deliver(datetime(2026, 1, 6, 2, 0, tzinfo=UTC), "cam1", controls)[0] is False
    assert _deliver(datetime(2026, 1, 6, 23, 30, tzinfo=UTC), "cam1", controls)[0] is True
    assert _deliver(datetime(2026, 1, 7, 2, 0, tzinfo=UTC), "cam1", controls)[0] is True


def test_per_camera_quiet_hours_override_and_timezone() -> None:
    """TR-16: per-camera windows/timezone override global quiet hours."""
    cameras = [
        CameraConfig(
            id="override",
            name="Override",
            stream_url="rtsp://localhost/override",
            quiet_hours=[QuietHoursWindowConfig(start="12:00", end="13:00")],
            quiet_hours_timezone="America/Chicago",
        ),
        CameraConfig(
            id="disabled",
            name="Disabled",
            stream_url="rtsp://localhost/disabled",
            quiet_hours=[],
        ),
        CameraConfig(id="inherit", name="Inherit", stream_url="rtsp://localhost/inherit"),
    ]
    global_quiet = NotificationControlsConfig(
        quiet_hours=[QuietHoursWindowConfig(start="23:00", end="07:00")],
        timezone="UTC",
    )
    assert (
        _deliver(datetime(2026, 1, 5, 23, 30, tzinfo=UTC), "inherit", global_quiet, cameras)[0]
        is False
    )
    assert (
        _deliver(datetime(2026, 1, 5, 23, 30, tzinfo=UTC), "override", global_quiet, cameras)[0]
        is True
    )
    assert (
        _deliver(datetime(2026, 1, 5, 18, 30, tzinfo=UTC), "override", global_quiet, cameras)[0]
        is False
    )
    assert (
        _deliver(datetime(2026, 1, 5, 23, 30, tzinfo=UTC), "disabled", global_quiet, cameras)[0]
        is True
    )


def test_timezone_status_warns_when_unset_in_utc_container(monkeypatch) -> None:
    """TR-17: unset timezone in a UTC container exposes a warning through APIs."""
    status = timezone_status(LookoutConfig(), host_tz="UTC")
    assert status["configured"] is False
    assert status["active_timezone"] == "UTC"
    assert status["warning"]
    assert (
        timezone_status(LookoutConfig(display_timezone="America/Chicago"), host_tz="UTC")["warning"]
        is None
    )
    assert (
        timezone_status(
            LookoutConfig(notifications=NotificationControlsConfig(timezone="UTC")),
            host_tz="UTC",
        )["warning"]
        is None
    )

    monkeypatch.setenv("TZ", "UTC")
    app = create_app(
        config=LookoutConfig(
            cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost/cam1")]
        )
    )
    with TestClient(app) as client:
        snapshot = client.get("/api/settings/notification-targets").json()
        assert snapshot["timezone_status"]["warning"]
        assert snapshot["timezone_status"]["active_timezone"] == "UTC"
        card = client.get("/api/cameras").json()["cameras"][0]
        assert card["effective_quiet_hours_timezone"] == "UTC"
        assert card["quiet_hours_timezone_warning"]
