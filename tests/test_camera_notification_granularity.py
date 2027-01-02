"""Tests for per-camera notification granularity (TR-2 through TR-7)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from lookout.adapters.memory.notification import MockNotificationAdapter
from lookout.adapters.memory.repository import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, ThreatLevel
from lookout.domain.models import CameraEvent, EventCategory
from lookout.domain.service import EventProcessingService


def test_camera_config_notification_granularity_defaults() -> None:
    """TR-2: Verify CameraConfig notification granularity defaults."""
    cam = CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost/c1")
    assert cam.notifications_enabled is True
    assert cam.notifications_muted is False
    assert cam.notification_min_threat is None
    assert cam.notification_event_types == ["motion", "sound", "person", "ding"]
    assert cam.notify_pass1 is True
    assert cam.notify_pass2 is True


def test_should_notify_suppresses_muted_and_disabled_cameras() -> None:
    """TR-3: Verify should_notify suppresses muted and disabled cameras."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="muted_cam",
                name="Muted",
                stream_url="rtsp://localhost/muted",
                notifications_enabled=False,
            ),
            CameraConfig(
                id="disabled_cam",
                name="Disabled",
                stream_url="rtsp://localhost/disabled",
                enabled=False,
            ),
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    event_muted = CameraEvent(
        id="e1",
        camera_id="muted_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Motion on muted_cam",
    )
    event_disabled = CameraEvent(
        id="e2",
        camera_id="disabled_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Motion on disabled_cam",
    )
    assert service.should_notify(event_muted, pass_num=1) is False
    assert service.should_notify(event_disabled, pass_num=1) is False


def test_should_notify_respects_per_camera_min_threat_level() -> None:
    """TR-4: Verify should_notify respects per-camera min threat level."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="porch",
                name="Porch",
                stream_url="rtsp://localhost/porch",
                notification_min_threat=ThreatLevel.HIGH,
            )
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    event_low = CameraEvent(
        id="e1",
        camera_id="porch",
        timestamp=datetime.now(UTC),
        category=EventCategory.PACKAGE_EVENT,
        threat_level=ThreatLevel.LOW,
        summary="Package on porch",
    )
    event_high = CameraEvent(
        id="e2",
        camera_id="porch",
        timestamp=datetime.now(UTC),
        category=EventCategory.ACOUSTIC_ANOMALY,
        threat_level=ThreatLevel.HIGH,
        summary="Alarm on porch",
    )
    assert service.should_notify(event_low, pass_num=1) is False
    assert service.should_notify(event_high, pass_num=1) is True


def test_should_notify_filters_event_types() -> None:
    """TR-5: Verify should_notify filters event types."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="nursery",
                name="Nursery",
                stream_url="rtsp://localhost/nursery",
                notification_event_types=["sound", "ding"],
            )
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    motion_event = CameraEvent(
        id="e1",
        camera_id="nursery",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion on nursery",
        metadata={"trigger": "motion"},
    )
    sound_event = CameraEvent(
        id="e2",
        camera_id="nursery",
        timestamp=datetime.now(UTC),
        category=EventCategory.ACOUSTIC_ANOMALY,
        threat_level=ThreatLevel.HIGH,
        summary="Sound on nursery",
        metadata={"alarm_type": "Sound"},
    )
    ding_event = CameraEvent(
        id="e3",
        camera_id="nursery",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Doorbell ding on nursery",
        metadata={"kind": "ding"},
    )
    assert service.should_notify(motion_event, pass_num=1) is False
    assert service.should_notify(sound_event, pass_num=1) is True
    assert service.should_notify(ding_event, pass_num=1) is True


def test_should_notify_pass1_and_pass2_delivery_behavior() -> None:
    """TR-6: Verify Pass 1 and Pass 2 delivery flags."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam_p2",
                name="Pass2Only",
                stream_url="rtsp://localhost/p2",
                notify_pass1=False,
                notify_pass2=True,
            ),
            CameraConfig(
                id="cam_p1",
                name="Pass1Only",
                stream_url="rtsp://localhost/p1",
                notify_pass1=True,
                notify_pass2=False,
            ),
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    event_pass2_only = CameraEvent(
        id="e1",
        camera_id="cam_p2",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion on cam_p2",
    )
    event_pass1_only = CameraEvent(
        id="e2",
        camera_id="cam_p1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion on cam_p1",
    )
    assert service.should_notify(event_pass2_only, pass_num=1) is False
    assert service.should_notify(event_pass2_only, pass_num=2) is True
    assert service.should_notify(event_pass1_only, pass_num=1) is True
    assert service.should_notify(event_pass1_only, pass_num=2) is False


def test_patch_camera_settings_persists_notification_granularity(tmp_path: Path) -> None:
    """TR-7: Verify PATCH /api/cameras/{id}/settings persists notification granularity."""
    cfg_path = tmp_path / "lookout.yaml"
    cfg = LookoutConfig(
        cameras=[CameraConfig(id="porch", name="Porch", stream_url="rtsp://localhost/porch")]
    )
    cfg_path.write_text("system_name: Lookout\n", encoding="utf-8")
    app = create_app(config=cfg, config_path=str(cfg_path))
    with TestClient(app) as client:
        res = client.patch(
            "/api/cameras/porch/settings",
            json={
                "notifications_enabled": True,
                "notification_min_threat": "HIGH",
                "notification_event_types": ["sound", "ding"],
                "notify_pass1": False,
                "notify_pass2": True,
            },
        )
        assert res.status_code == 200
        cam_res = client.get("/api/cameras")
        assert cam_res.status_code == 200
        cdata = cam_res.json()["cameras"][0]
        assert cdata["notification_min_threat"] == "HIGH"
    updated_cam = cfg.cameras[0]
    assert updated_cam.notification_min_threat == ThreatLevel.HIGH
    assert updated_cam.notification_event_types == ["sound", "ding"]
    assert updated_cam.notify_pass1 is False


def _info_service() -> EventProcessingService:
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://localhost/cam1",
                notification_min_threat=ThreatLevel.INFO,
            )
        ]
    )
    return EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
        notification_threshold=ThreatLevel.INFO,
    )


def _event(
    category: EventCategory,
    *,
    metadata: dict[str, object] | None = None,
    threat: ThreatLevel = ThreatLevel.INFO,
) -> CameraEvent:
    return CameraEvent(
        id=f"evt-{category.value}",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=threat,
        summary=f"{category.value} on cam1",
        metadata=metadata or {},
    )


def test_should_notify_suppresses_false_positive_at_info_threshold() -> None:
    """TR-13 (AC5): a false positive never pages, on either pass."""
    service = _info_service()
    false_positive = _event(EventCategory.FALSE_POSITIVE)
    assert service.should_notify(false_positive, pass_num=1) is False
    assert service.should_notify(false_positive, pass_num=2) is False
    assert service.should_notify(_event(EventCategory.KNOWN_PET), pass_num=1) is True


def test_should_notify_suppresses_no_detection_abstained() -> None:
    """TR-14 (AC5): abstentions stay silent by default even for the AI-disabled marker."""
    service = _info_service()
    no_detection = _event(
        EventCategory.ABSTAINED,
        metadata={"kind": "motion", "abstain_reason": "no_detections"},
    )
    ai_disabled = _event(
        EventCategory.ABSTAINED,
        metadata={"kind": "motion", "abstain_reason": "ai_disabled_for_camera"},
    )
    assert service.should_notify(no_detection, pass_num=1) is False
    assert service.should_notify(ai_disabled, pass_num=1) is False


def test_pass2_does_not_renotify_previously_ignored_event() -> None:
    """TR-15 (AC5): a corrected row keeps its Pass 1 silence."""
    service = _info_service()
    corrected = _event(
        EventCategory.UNKNOWN_VISITOR,
        threat=ThreatLevel.MEDIUM,
        metadata={
            "kind": "motion",
            "pass1_state": {
                "category": EventCategory.FALSE_POSITIVE.value,
                "threat": int(ThreatLevel.INFO),
                "summary": "False positive",
            },
        },
    )
    assert service.should_notify(corrected, pass_num=2) is False
    assert service.should_notify(corrected, pass_num=1) is True


def test_pet_vocalization_opt_in_sends_notification_with_label_confidence_and_clip_link() -> None:
    """TR-1 (AC1): opted-in bark/whimper notifies with label/confidence and clip link."""
    import asyncio

    from lookout.adapters.ntfy import NtfyDispatcher

    class _FakeResponse:
        status_code = 200

    class _FakeClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []
            self.bodies: list[str] = []

        async def post(self, url: str, **kwargs):  # type: ignore[no-untyped-def]
            headers = kwargs.get("headers") or {}
            self.calls.append({str(k).lower(): str(v) for k, v in headers.items()})
            content = kwargs.get("content") or b""
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            self.bodies.append(str(content))
            return _FakeResponse()

    client = _FakeClient()
    dispatcher = NtfyDispatcher(
        destination="https://ntfy.sh/lookout",
        deep_link_base_url="https://lookout.example.com",
        client=client,
    )
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://localhost/cam1",
                notification_event_types=["motion", "sound", "person", "ding", "pet_vocalization"],
            )
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=dispatcher,
        config=cfg,
    )
    event = CameraEvent(
        id="evt-bark-1",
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

    assert service.should_notify(event, pass_num=1) is True
    asyncio.run(service.process_event(event))

    assert len(client.calls) == 1
    headers = client.calls[0]
    body = client.bodies[0]
    click = headers.get("click", "")
    actions = headers.get("actions", "")
    combined = " ".join([body, click, actions]).lower()

    assert "dog_bark" in body.lower()
    assert "87%" in body
    assert click  # clip link present
    assert "rtsp://" not in combined
    assert "rtsps://" not in combined
    assert "password" not in combined
    assert "token=" not in combined


def test_pet_vocalization_default_off_and_filtered_camera_do_not_notify_bark() -> None:
    """TR-2 (AC2): default/filtered cameras do not notify bark; motion/person unchanged."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="default_cam",
                name="Default",
                stream_url="rtsp://localhost/default",
            ),
            CameraConfig(
                id="filtered_cam",
                name="Filtered",
                stream_url="rtsp://localhost/filtered",
                notification_event_types=["sound", "ding", "person"],
            ),
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )

    bark_event_default = CameraEvent(
        id="evt-bark-default",
        camera_id="default_cam",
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
    whimper_event_filtered = CameraEvent(
        id="evt-whimper-filtered",
        camera_id="filtered_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.ANIMAL_WILDLIFE,
        threat_level=ThreatLevel.LOW,
        summary="Dog whimper detected",
        metadata={
            "trigger": "motion",
            "audio_classification": {
                "pet_vocalization": True,
                "label": "dog_whimper",
                "confidence": 0.91,
            },
        },
    )

    # Default camera does not include pet_vocalization in allowlist (opt-out).
    # The bark event is also a motion event; motion notification remains unchanged.
    assert "pet_vocalization" in service.classify_event_types(bark_event_default)
    assert "pet_vocalization" not in (cfg.cameras[0].notification_event_types or [])
    assert service.should_notify(bark_event_default, pass_num=1) is True  # motion unchanged

    # Filtered camera excludes motion and does not opt into pet_vocalization: no bark notification.
    assert service.should_notify(whimper_event_filtered, pass_num=1) is False

    # Motion/person unchanged for the filtered camera.
    motion_event = CameraEvent(
        id="evt-motion",
        camera_id="filtered_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.ANIMAL_WILDLIFE,
        threat_level=ThreatLevel.LOW,
        summary="Motion detected",
        metadata={"trigger": "motion"},
    )
    person_event = CameraEvent(
        id="evt-person",
        camera_id="filtered_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Person detected",
        metadata={"trigger": "motion", "detection_type": "person"},
    )
    assert service.should_notify(motion_event, pass_num=1) is False  # motion not allowed
    assert service.should_notify(person_event, pass_num=1) is True  # person still allowed

    # Default camera (motion allowed) still notifies plain motion as before.
    plain_motion_default = CameraEvent(
        id="evt-motion-default",
        camera_id="default_cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.ANIMAL_WILDLIFE,
        threat_level=ThreatLevel.LOW,
        summary="Motion detected",
        metadata={"trigger": "motion"},
    )
    assert service.should_notify(plain_motion_default, pass_num=1) is True


def test_pet_vocalization_below_confidence_threshold_does_not_notify() -> None:
    """TR-4 (AC4): below-threshold pet vocalization does not classify/notify."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://localhost/cam1",
                # Opt in to pet_vocalization but exclude motion so only pet_vocalization can allow.
                notification_event_types=["sound", "ding", "person", "pet_vocalization"],
            )
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    below = CameraEvent(
        id="evt-bark-low",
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
                "confidence": 0.2,
            },
        },
    )
    above = CameraEvent(
        id="evt-bark-high",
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

    assert "pet_vocalization" not in service.classify_event_types(below)
    assert service.should_notify(below, pass_num=1) is False
    assert "pet_vocalization" in service.classify_event_types(above)
    assert service.should_notify(above, pass_num=1) is True


def test_classify_event_types_pet_vocalization_is_separate_from_acoustic_sound() -> None:
    """TR-5 (AC4): benign pet vocalization is not classified as acoustic sound."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://localhost/cam1",
                notification_event_types=["motion", "sound", "person", "ding", "pet_vocalization"],
            )
        ]
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=cfg,
    )
    benign_bark = CameraEvent(
        id="evt-bark",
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
    acoustic = CameraEvent(
        id="evt-glass",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.ACOUSTIC_ANOMALY,
        threat_level=ThreatLevel.HIGH,
        summary="Glass break detected",
        metadata={"trigger": "motion"},
    )

    bark_types = service.classify_event_types(benign_bark)
    assert "pet_vocalization" in bark_types
    assert "sound" not in bark_types

    acoustic_types = service.classify_event_types(acoustic)
    assert "sound" in acoustic_types
