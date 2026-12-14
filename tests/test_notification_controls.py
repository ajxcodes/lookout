"""Notification controls: fan-out targets, quiet hours, rate limits, and filters."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.memory.notification import MockNotificationAdapter
from lookout.adapters.ntfy import (
    NotificationRuntime,
    NotificationTargetRuntime,
    NtfyDispatcher,
)
from lookout.adapters.web.app import _build_notification_runtime, create_app
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import (
    CameraConfig,
    HomeAssistantConfig,
    LookoutConfig,
    NotificationControlsConfig,
    NotificationTargetConfig,
    QuietHoursWindowConfig,
    ThreatLevel,
)
from lookout.domain.models import CameraEvent, DetectionMetrics, EventCategory
from lookout.domain.service import EventProcessingService


class _FakeResponse:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code


class _FakeClient:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.posts: list[str] = []
        self.calls: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.posts.append(str(url))
        headers = kwargs.get("headers") or {}
        self.calls.append({str(k).lower(): str(v) for k, v in headers.items()})
        return _FakeResponse(self.status_code)


def _event(
    event_id: str,
    *,
    threat: ThreatLevel = ThreatLevel.HIGH,
    category: EventCategory = EventCategory.UNKNOWN_VISITOR,
    summary: str = "Person detected on cam1",
    metadata: dict[str, Any] | None = None,
    confidence: float = 0.0,
) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=threat,
        summary=summary,
        metadata=metadata or {},
        metrics=DetectionMetrics(confidence=confidence),
    )


def _target(
    name: str,
    *,
    status_code: int = 200,
    threshold: ThreatLevel = ThreatLevel.LOW,
    max_per_hour: int | None = None,
    cooldown_seconds: float | None = None,
) -> tuple[NotificationTargetRuntime, _FakeClient]:
    client = _FakeClient(status_code)
    dispatcher = NtfyDispatcher(destination=f"https://ntfy.sh/{name}", client=client)
    return (
        NotificationTargetRuntime(
            name=name,
            target_type="ntfy",
            destination=f"https://ntfy.sh/{name}",
            threshold=threshold,
            dispatcher=dispatcher,
            max_per_hour=max_per_hour,
            cooldown_seconds=cooldown_seconds,
        ),
        client,
    )


def test_each_enabled_target_receives_one_dispatch() -> None:
    """TR-1 (AC1): every enabled target gets exactly one disposition."""
    first, first_client = _target("first")
    second, second_client = _target("second")
    runtime = NotificationRuntime(
        targets=[first, second],
        controls=NotificationControlsConfig(),
        timezone="UTC",
    )
    event = _event("evt-1")

    assert asyncio.run(runtime.send_notification(event)) is True

    assert len(first_client.posts) == 1
    assert len(second_client.posts) == 1
    entries = event.metadata["notification_delivery"]
    assert {entry["target"] for entry in entries} == {"first", "second"}
    assert all(entry["status"] == "delivered" for entry in entries)


def test_per_target_minimum_severity_is_independent() -> None:
    """TR-2 (AC1): a HIGH target never receives a MEDIUM event."""
    low, low_client = _target("low")
    high, high_client = _target("high", threshold=ThreatLevel.HIGH)
    runtime = NotificationRuntime(
        targets=[low, high],
        controls=NotificationControlsConfig(),
        timezone="UTC",
    )
    medium = _event("evt-medium", threat=ThreatLevel.MEDIUM)

    assert asyncio.run(runtime.send_notification(medium)) is True

    assert len(low_client.posts) == 1
    assert high_client.posts == []
    entries = {entry["target"]: entry for entry in medium.metadata["notification_delivery"]}
    assert entries["high"]["status"] == "skipped"
    assert entries["high"]["reason"] == "below_min_threat"

    high_event = _event("evt-high", threat=ThreatLevel.HIGH)
    assert asyncio.run(runtime.send_notification(high_event)) is True
    assert len(high_client.posts) == 1


def test_quiet_hours_suppresses_and_records_then_delivers_after_window() -> None:
    """TR-3 (AC2): quiet hours suppress, record, and resume after the window."""
    clock = {"now": datetime(2026, 1, 1, 23, 30, tzinfo=UTC)}
    quiet = NotificationControlsConfig(
        quiet_hours=[QuietHoursWindowConfig(start="23:00", end="07:00")],
        timezone="UTC",
    )
    first, first_client = _target("first")
    second, second_client = _target("second")
    runtime = NotificationRuntime(
        targets=[first, second],
        controls=quiet,
        timezone="UTC",
        clock=lambda: clock["now"],
    )

    event = _event("evt-night")
    assert asyncio.run(runtime.send_notification(event)) is False

    assert first_client.posts == [] and second_client.posts == []
    assert all(
        entry["status"] == "suppressed" and entry["reason"] == "quiet_hours"
        for entry in event.metadata["notification_delivery"]
    )
    assert runtime.status()["suppressed"]["total"] == 2

    clock["now"] = datetime(2026, 1, 2, 8, 0, tzinfo=UTC)
    assert asyncio.run(runtime.send_notification(_event("evt-morning"))) is True
    assert len(first_client.posts) == 1 and len(second_client.posts) == 1


def test_rate_limit_and_cooldown_suppress_count_and_resume() -> None:
    """TR-4 (AC3): caps suppress and count without losing events."""
    clock = {"now": datetime(2026, 1, 1, 12, 0, tzinfo=UTC)}
    target, client = _target("rate")
    runtime = NotificationRuntime(
        targets=[target],
        controls=NotificationControlsConfig(max_per_hour=1, timezone="UTC"),
        timezone="UTC",
        clock=lambda: clock["now"],
    )

    assert asyncio.run(runtime.send_notification(_event("evt-1"))) is True
    suppressed = _event("evt-2")
    assert asyncio.run(runtime.send_notification(suppressed)) is False
    assert suppressed.metadata["notification_delivery"][0]["reason"] == "rate_limit"
    assert runtime.status()["suppressed"]["by_reason"]["rate_limit"] == 1

    clock["now"] = datetime(2026, 1, 1, 13, 0, 1, tzinfo=UTC)
    assert asyncio.run(runtime.send_notification(_event("evt-3"))) is True
    assert len(client.posts) == 2

    cool_clock = {"now": datetime(2026, 1, 1, 12, 0, tzinfo=UTC)}
    cooldown_target, cooldown_client = _target("cooldown", cooldown_seconds=60)
    cooldown_runtime = NotificationRuntime(
        targets=[cooldown_target],
        controls=NotificationControlsConfig(),
        timezone="UTC",
        clock=lambda: cool_clock["now"],
    )
    assert asyncio.run(cooldown_runtime.send_notification(_event("evt-c1"))) is True
    blocked = _event("evt-c2")
    assert asyncio.run(cooldown_runtime.send_notification(blocked)) is False
    assert blocked.metadata["notification_delivery"][0]["reason"] == "cooldown"
    assert cooldown_runtime.status()["suppressed"]["by_reason"]["cooldown"] == 1
    assert len(cooldown_client.posts) == 1


def test_health_snapshot_exposes_per_target_delivery_and_redacted_error() -> None:
    """TR-5 (AC4): success/failure timestamps and a redacted error are exposed."""
    success, _success_client = _target("success")
    failure, _failure_client = _target("failure", status_code=500)
    runtime = NotificationRuntime(
        targets=[success, failure],
        controls=NotificationControlsConfig(),
        timezone="UTC",
    )

    asyncio.run(runtime.send_notification(_event("evt-1")))

    entries = {entry["name"]: entry for entry in runtime.status()["targets"]}
    assert entries["success"]["last_success_at"] is not None
    assert entries["failure"]["last_failure_at"] is not None
    assert entries["failure"]["last_status_code"] == 500
    assert entries["failure"]["last_error"] == "http_500"
    assert entries["failure"]["destination"].endswith("/<redacted>")
    assert "failure" not in entries["failure"]["destination"]


def test_event_serialization_exposes_notification_delivery_records() -> None:
    """TR-6 (AC2): the per-target disposition rides the event payload."""
    event = _event(
        "evt-1",
        metadata={
            "notification_delivery": [
                {"target": "quiet", "status": "suppressed", "reason": "quiet_hours"}
            ]
        },
    )

    payload = serialize_event(event)

    assert payload["notification_delivery"][0]["target"] == "quiet"
    assert payload["notification_delivery"][0]["status"] == "suppressed"
    assert payload["metadata"]["notification_delivery"][0]["target"] == "quiet"


def _write_config(tmp_path: Path) -> tuple[TestClient, Path, Any]:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("system_name: Lookout\n", encoding="utf-8")
    config = LookoutConfig(
        notification_targets=[
            NotificationTargetConfig(
                name="existing",
                target_type="ntfy",
                destination="https://ntfy.sh/secret-topic",
            )
        ]
    )
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=str(config_path),
    )
    return TestClient(app), config_path, app


def test_settings_crud_adds_edits_disables_and_removes_targets(tmp_path: Path) -> None:
    """TR-7 (AC1): target CRUD persists and never echoes the raw destination."""
    client, config_path, app = _write_config(tmp_path)

    added = client.post(
        "/api/settings/notification-targets",
        json={
            "name": "second",
            "target_type": "ntfy",
            "destination": "https://ntfy.sh/second-topic",
            "min_threat_level": "HIGH",
        },
    )
    assert added.status_code == 200, added.text
    persisted = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert [item["name"] for item in persisted["notification_targets"]] == ["existing", "second"]

    updated = client.put(
        "/api/settings/notification-targets/second",
        json={"min_threat_level": "CRITICAL", "enabled": False},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["target"]["min_threat_level"] == "CRITICAL"
    assert updated.json()["target"]["enabled"] is False

    snapshot = client.get("/api/settings/notification-targets")
    assert snapshot.status_code == 200
    assert "second-topic" not in snapshot.text
    assert all(
        target["destination"].endswith("/<redacted>") for target in snapshot.json()["targets"]
    )

    removed = client.delete("/api/settings/notification-targets/second")
    assert removed.status_code == 200, removed.text
    assert [
        item["name"] for item in client.get("/api/settings/notification-targets").json()["targets"]
    ] == ["existing"]

    fake = _FakeClient()
    remaining = app.state.notification_runtime.target_for("existing")
    assert remaining is not None and remaining.enabled
    remaining.dispatcher._client = fake  # type: ignore[union-attr]
    assert asyncio.run(app.state.notification_runtime.send_notification(_event("evt-crud"))) is True
    assert len(fake.posts) == 1


def test_settings_test_endpoint_returns_the_targets_real_result(tmp_path: Path) -> None:
    """TR-8 (AC4): the test button returns the target's actual HTTP result."""
    client, _config_path, app = _write_config(tmp_path)
    target = app.state.notification_runtime.target_for("existing")
    assert target is not None and target.dispatcher is not None

    target.dispatcher._client = _FakeClient(200)  # type: ignore[assignment]
    ok = client.post("/api/settings/notification-targets/existing/test")
    assert ok.status_code == 200, ok.text
    assert ok.json()["sent"] is True
    assert ok.json()["status_code"] == 200
    assert ok.json()["last_success_at"] is not None
    assert ok.json()["destination"].endswith("/<redacted>")

    target.dispatcher._client = _FakeClient(500)  # type: ignore[assignment]
    failed = client.post("/api/settings/notification-targets/existing/test")
    assert failed.status_code == 200, failed.text
    assert failed.json()["sent"] is False
    assert failed.json()["status_code"] == 500
    assert failed.json()["last_error"] == "http_500"
    assert "secret-topic" not in failed.text


def test_settings_snapshot_and_health_expose_controls_and_suppression(tmp_path: Path) -> None:
    """TR-9 (AC2, AC4): controls and suppression counters are visible."""
    client, _config_path, app = _write_config(tmp_path)
    now = datetime.now(UTC)
    start = f"{now.hour:02d}:00"
    end_hour = (now.hour + 1) % 24
    end = f"{end_hour:02d}:00"

    controls = client.put(
        "/api/settings/notification-controls",
        json={
            "quiet_hours": [{"start": start, "end": end}],
            "timezone": "UTC",
            "max_per_hour": 5,
            "cooldown_seconds": 10,
            "event_types": ["person"],
            "min_confidence": 0.4,
        },
    )
    assert controls.status_code == 200, controls.text

    snapshot = client.get("/api/settings/notification-targets").json()
    assert snapshot["controls"]["quiet_hours"][0]["start"] == start
    assert snapshot["controls"]["max_per_hour"] == 5

    event = _event("evt-suppressed", confidence=0.9)
    assert asyncio.run(app.state.notification_runtime.send_notification(event)) is False

    health = client.get("/health").json()["checks"]["notifications"]
    assert health["controls"]["quiet_hours"][0]["start"] == start
    assert health["controls"]["max_per_hour"] == 5
    assert health["suppressed"]["total"] == 1
    assert "quiet_hours" not in health["reasons"]
    assert "rate_limit" not in health["reasons"]


def test_global_event_type_allowlist_filters_but_stores_event() -> None:
    """TR-10 (AC5): a non-matching type is stored but never pushed."""
    config = LookoutConfig(notifications=NotificationControlsConfig(event_types=["person"]))
    repository = InMemoryEventRepository()
    mock = MockNotificationAdapter()
    service = EventProcessingService(
        repository=repository,
        notification=mock,
        config=config,
    )

    sound = _event(
        "evt-sound",
        category=EventCategory.ACOUSTIC_ANOMALY,
        summary="Sound alarm detected on cam1",
        threat=ThreatLevel.HIGH,
    )
    assert service.should_notify(sound, pass_num=1) is False
    asyncio.run(service.process_event(sound))
    assert asyncio.run(repository.get_by_id("evt-sound")) is not None
    assert mock.sent_notifications == []

    person = _event("evt-person", threat=ThreatLevel.MEDIUM)
    assert service.should_notify(person, pass_num=1) is True
    asyncio.run(service.process_event(person))
    assert len(mock.sent_notifications) == 1


def test_global_min_confidence_blocks_low_confidence_but_stores_event() -> None:
    """TR-11 (AC5): low-confidence detections are stored without a push."""
    config = LookoutConfig(notifications=NotificationControlsConfig(min_confidence=0.8))
    repository = InMemoryEventRepository()
    mock = MockNotificationAdapter()
    service = EventProcessingService(
        repository=repository,
        notification=mock,
        config=config,
    )

    low = _event("evt-low", confidence=0.4)
    assert service.should_notify(low, pass_num=1) is False
    asyncio.run(service.process_event(low))
    assert asyncio.run(repository.get_by_id("evt-low")) is not None
    assert mock.sent_notifications == []

    high = _event("evt-high", confidence=0.9)
    assert service.should_notify(high, pass_num=1) is True
    asyncio.run(service.process_event(high))
    assert len(mock.sent_notifications) == 1


def test_per_camera_event_types_only_narrow_the_global_allowlist() -> None:
    """TR-12 (AC5): a camera list can never broaden the global allowlist."""
    broad_camera = CameraConfig(
        id="cam1",
        name="Cam",
        stream_url="rtsp://localhost/cam1",
        notification_event_types=["person"],
    )
    narrow_config = LookoutConfig(
        cameras=[broad_camera],
        notifications=NotificationControlsConfig(event_types=["person", "sound"]),
    )
    narrow_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=narrow_config,
    )
    sound = _event(
        "evt-sound",
        category=EventCategory.ACOUSTIC_ANOMALY,
        summary="Sound alarm detected on cam1",
    )
    person = _event("evt-person", threat=ThreatLevel.MEDIUM)
    assert narrow_service.should_notify(sound, pass_num=1) is False
    assert narrow_service.should_notify(person, pass_num=1) is True

    blocked_camera = CameraConfig(
        id="cam1",
        name="Cam",
        stream_url="rtsp://localhost/cam1",
        notification_event_types=["person"],
    )
    blocked_config = LookoutConfig(
        cameras=[blocked_camera],
        notifications=NotificationControlsConfig(event_types=["sound"]),
    )
    blocked_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=blocked_config,
    )
    assert blocked_service.should_notify(sound, pass_num=1) is False
    assert blocked_service.should_notify(person, pass_num=1) is False


def test_multiple_targets_keep_public_url_links_and_ha_precedence() -> None:
    """TR-13 (AC6): every target shares the unchanged #252 link base."""
    public_config = LookoutConfig(
        public_url="https://lookout.example.com",
        notification_targets=[
            NotificationTargetConfig(
                name="first", target_type="ntfy", destination="https://ntfy.sh/first"
            ),
            NotificationTargetConfig(
                name="second", target_type="ntfy", destination="https://ntfy.sh/second"
            ),
        ],
    )
    runtime = _build_notification_runtime(public_config)
    assert runtime is not None
    for name in ("first", "second"):
        target = runtime.target_for(name)
        assert target is not None and target.dispatcher is not None
        assert target.dispatcher.deep_link_base_url == "https://lookout.example.com"

    ingress_config = LookoutConfig(
        public_url="https://lookout.example.com",
        home_assistant=HomeAssistantConfig(
            ingress_url="https://ha.example.com/api/hassio_ingress/abc"
        ),
        notification_targets=[
            NotificationTargetConfig(
                name="first", target_type="ntfy", destination="https://ntfy.sh/first"
            ),
            NotificationTargetConfig(
                name="second", target_type="ntfy", destination="https://ntfy.sh/second"
            ),
        ],
    )
    ingress_runtime = _build_notification_runtime(ingress_config)
    assert ingress_runtime is not None
    clients: dict[str, _FakeClient] = {}
    for name in ("first", "second"):
        target = ingress_runtime.target_for(name)
        assert target is not None and target.dispatcher is not None
        assert (
            target.dispatcher.deep_link_base_url == "https://ha.example.com/api/hassio_ingress/abc"
        )
        client = _FakeClient()
        target.dispatcher._client = client  # type: ignore[assignment]
        clients[name] = client

    assert asyncio.run(ingress_runtime.send_notification(_event("evt-links"))) is True
    for client in clients.values():
        assert "https://ha.example.com/api/hassio_ingress/abc" in client.calls[0]["click"]


def test_pet_vocalization_notifications_dedupe_within_configured_cooldown() -> None:
    """TR-3 (AC3): repeated bark events within cooldown dedupe to one notification."""
    target, client = _target("bark")
    runtime = NotificationRuntime(
        targets=[target],
        controls=NotificationControlsConfig(cooldown_seconds=60.0),
        timezone="UTC",
    )
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://localhost/cam1",
                notification_event_types=["motion", "sound", "person", "ding", "pet_vocalization"],
            )
        ],
        notifications=NotificationControlsConfig(cooldown_seconds=60.0),
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=runtime,
        config=cfg,
    )

    def _bark(event_id: str) -> CameraEvent:
        return CameraEvent(
            id=event_id,
            camera_id="cam1",
            timestamp=datetime.now(UTC),
            category=EventCategory.ANIMAL_WILDLIFE,
            threat_level=ThreatLevel.LOW,
            summary="Dog bark detected",
            metadata={
                "trigger": "motion",
                "audio_classification": {
                    "pet_vocalization": True,
                    "label": "dog_bark",
                    "confidence": 0.87,
                },
            },
        )

    first = _bark("evt-bark-1")
    second = _bark("evt-bark-2")

    assert service.should_notify(first, pass_num=1) is True
    assert asyncio.run(service.process_event(first)) is first
    assert asyncio.run(service.process_event(second)) is second

    assert len(client.posts) == 1
    second_entries = second.metadata["notification_delivery"]
    assert len(second_entries) == 1
    assert second_entries[0]["status"] == "suppressed"
    assert second_entries[0]["reason"] == "cooldown"
