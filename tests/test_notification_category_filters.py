"""TR-6 through TR-10: per-camera notification category filters and persistence."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from lookout.adapters.memory.notification import MockNotificationAdapter
from lookout.adapters.memory.repository import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StoryConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.service import EventProcessingService


def _event(
    event_id: str,
    category: EventCategory,
    *,
    camera: str = "cam1",
    metadata: dict[str, object] | None = None,
    summary: str | None = None,
    threat: ThreatLevel = ThreatLevel.HIGH,
) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id=camera,
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=threat,
        summary=summary or category.value.replace("_", " ").title(),
        metadata=metadata or {},
    )


def test_default_suppresses_abstained_and_false_positive_without_push() -> None:
    """TR-6: abstained/false_positive are suppressed by default on both passes."""
    cfg = LookoutConfig(
        cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://localhost/c1")]
    )
    repository = InMemoryEventRepository()
    mock = MockNotificationAdapter()
    service = EventProcessingService(repository=repository, notification=mock, config=cfg)

    abstained = _event(
        "a1",
        EventCategory.ABSTAINED,
        metadata={"kind": "motion", "abstain_reason": "classifier_timeout"},
    )
    false_positive = _event("f1", EventCategory.FALSE_POSITIVE)

    for event in (abstained, false_positive):
        assert service.should_notify(event, pass_num=1) is False
        assert service.should_notify(event, pass_num=2) is False

    asyncio.run(service.process_event(abstained))
    asyncio.run(service.process_event(false_positive))
    assert mock.sent_notifications == []
    assert asyncio.run(repository.get_by_id("a1")) is not None
    assert asyncio.run(repository.get_by_id("f1")) is not None


def test_explicit_category_opt_in_allows_abstained_and_false_positive() -> None:
    """TR-7: explicit camera opt-in is required to push abstained/false_positive."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="optin",
                name="OptIn",
                stream_url="rtsp://localhost/optin",
                notification_categories=["abstained", "false_positive"],
            ),
            CameraConfig(id="default", name="Default", stream_url="rtsp://localhost/default"),
        ]
    )
    mock = MockNotificationAdapter()
    service = EventProcessingService(
        repository=InMemoryEventRepository(), notification=mock, config=cfg
    )

    optin_abstained = _event(
        "a-optin",
        EventCategory.ABSTAINED,
        camera="optin",
        metadata={"kind": "motion", "abstain_reason": "classifier_timeout"},
    )
    optin_false_positive = _event("f-optin", EventCategory.FALSE_POSITIVE, camera="optin")
    default_abstained = _event(
        "a-default",
        EventCategory.ABSTAINED,
        camera="default",
        metadata={"kind": "motion", "abstain_reason": "classifier_timeout"},
    )
    default_false_positive = _event("f-default", EventCategory.FALSE_POSITIVE, camera="default")

    assert service.should_notify(optin_abstained, pass_num=1) is True
    assert service.should_notify(optin_false_positive, pass_num=1) is True
    assert service.should_notify(default_abstained, pass_num=1) is False
    assert service.should_notify(default_false_positive, pass_num=1) is False

    asyncio.run(service.process_event(optin_abstained))
    asyncio.run(service.process_event(optin_false_positive))
    assert len(mock.sent_notifications) == 2
    asyncio.run(service.process_event(default_abstained))
    asyncio.run(service.process_event(default_false_positive))
    assert len(mock.sent_notifications) == 2


def test_ignored_categories_and_allowlist_filter_vehicle_but_allow_person() -> None:
    """TR-8: per-camera allow/ignore lists filter vehicle while allowing person."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="office-cam",
                name="Office",
                stream_url="rtsp://localhost/office",
                ignored_categories=["vehicle"],
            ),
            CameraConfig(
                id="allowlist",
                name="Allowlist",
                stream_url="rtsp://localhost/allowlist",
                notification_categories=["unknown_visitor"],
            ),
            CameraConfig(
                id="ignored-wins",
                name="IgnoredWins",
                stream_url="rtsp://localhost/ignored",
                notification_categories=["unknown_visitor", "person"],
                ignored_categories=["unknown_visitor"],
            ),
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )

    def vehicle(camera: str) -> CameraEvent:
        return _event(
            f"v-{camera}",
            EventCategory.VEHICLE,
            camera=camera,
            summary="Vehicle detected",
            metadata={"trigger": "motion", "detection_type": "car"},
        )

    def person(camera: str) -> CameraEvent:
        return _event(
            f"p-{camera}",
            EventCategory.UNKNOWN_VISITOR,
            camera=camera,
            summary="Person detected",
            metadata={"trigger": "motion", "detection_type": "person"},
        )

    assert service.should_notify(vehicle("office-cam"), pass_num=1) is False
    assert service.should_notify(person("office-cam"), pass_num=1) is True
    assert service.should_notify(vehicle("allowlist"), pass_num=1) is False
    assert service.should_notify(person("allowlist"), pass_num=1) is True
    assert service.should_notify(person("ignored-wins"), pass_num=1) is False


def test_ignore_stationary_vehicles_suppresses_parked_vehicle() -> None:
    """TR-9: ignore_stationary_vehicles suppresses parked but not moving vehicles."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="stationary-cam",
                name="Stationary",
                stream_url="rtsp://localhost/stationary",
                ignore_stationary_vehicles=True,
            )
        ],
        story=StoryConfig(suppress_stationary_objects=False),
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    parked = _event(
        "parked",
        EventCategory.VEHICLE,
        camera="stationary-cam",
        summary="Vehicle detected",
        metadata={
            "trigger": "motion",
            "stationary_vehicle": True,
            "motion_state": "parked",
        },
    )
    moving = _event(
        "moving",
        EventCategory.VEHICLE,
        camera="stationary-cam",
        summary="Vehicle detected",
        metadata={"trigger": "motion"},
    )
    assert service.should_notify(parked, pass_num=1) is False
    assert service.should_notify(moving, pass_num=1) is True


def test_camera_settings_persist_category_filters_and_quiet_hours(tmp_path: Path) -> None:
    """TR-10: PATCH persists category filters/quiet hours and rejects invalid tokens."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text("system_name: Lookout\n", encoding="utf-8")
    app = create_app(
        config=LookoutConfig(
            cameras=[
                CameraConfig(id="office-cam", name="Office", stream_url="rtsp://localhost/office")
            ]
        ),
        config_path=str(config_path),
    )
    with TestClient(app) as client:
        response = client.patch(
            "/api/cameras/office-cam/settings",
            json={
                "notification_categories": ["unknown_visitor", "vehicle"],
                "ignored_categories": ["vehicle"],
                "ignore_stationary_vehicles": True,
                "quiet_hours": [{"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4]}],
                "quiet_hours_timezone": "America/Chicago",
            },
        )
        assert response.status_code == 200, response.text
        card = client.get("/api/cameras").json()["cameras"][0]
        assert card["notification_categories"] == ["unknown_visitor", "vehicle"]
        assert card["ignored_categories"] == ["vehicle"]
        assert card["ignore_stationary_vehicles"] is True
        assert card["quiet_hours"][0]["start"] == "22:00"
        assert card["quiet_hours"][0]["days"] == [0, 1, 2, 3, 4]
        assert card["quiet_hours_timezone"] == "America/Chicago"

        invalid_category = client.patch(
            "/api/cameras/office-cam/settings",
            json={"notification_categories": ["not_a_category"]},
        )
        assert invalid_category.status_code == 422
        invalid_ignored = client.patch(
            "/api/cameras/office-cam/settings",
            json={"ignored_categories": ["not_a_category"]},
        )
        assert invalid_ignored.status_code == 422
        invalid_timezone = client.patch(
            "/api/cameras/office-cam/settings",
            json={"quiet_hours_timezone": "Not/AZone"},
        )
        assert invalid_timezone.status_code == 422

    persisted = config_path.read_text(encoding="utf-8")
    assert "ignored_categories" in persisted
    assert "ignore_stationary_vehicles" in persisted
    assert "quiet_hours_timezone" in persisted
