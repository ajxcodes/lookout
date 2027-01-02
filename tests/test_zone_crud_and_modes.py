"""TR-11 through TR-14: zone modes, ignore categories, and CRUD endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from lookout.adapters.light_ml import SpatialZoneEvaluator
from lookout.adapters.memory.notification import MockNotificationAdapter
from lookout.adapters.memory.repository import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, PolygonZoneConfig
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService


def _square() -> list[tuple[float, float]]:
    return [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]


def test_zone_config_validates_mode_polygon_and_categories() -> None:
    """TR-11: PolygonZoneConfig defaults and validation boundaries."""
    zone = PolygonZoneConfig(
        id="porch",
        name="Porch",
        camera_id="cam1",
        polygon=_square(),
    )
    assert zone.mode == "include"
    assert zone.ignore_categories == []

    with pytest.raises(ValidationError):
        PolygonZoneConfig(id="bad", name="Bad", polygon=_square(), mode="mask")
    with pytest.raises(ValidationError):
        PolygonZoneConfig(id="bad", name="Bad", polygon=[(0.0, 0.0), (1.0, 1.0)])
    with pytest.raises(ValidationError):
        PolygonZoneConfig(
            id="bad",
            name="Bad",
            polygon=[(0.0, 0.0), (1.2, 0.0), (1.0, 1.0)],
        )
    with pytest.raises(ValidationError):
        PolygonZoneConfig(id="bad", name="   ", polygon=_square())
    with pytest.raises(ValidationError):
        PolygonZoneConfig(
            id="bad",
            name="Bad",
            polygon=_square(),
            ignore_categories=["not_a_category"],
        )


def test_zone_evaluator_honors_include_and_exclude_modes() -> None:
    """TR-12: resolve_zone skips exclude zones; is_excluded honors categories."""
    include_zone = PolygonZoneConfig(
        id="porch",
        name="Porch",
        camera_id="cam1",
        polygon=_square(),
    )
    exclude_zone = PolygonZoneConfig(
        id="street",
        name="Street",
        camera_id="cam1",
        polygon=_square(),
        mode="exclude",
    )
    evaluator = SpatialZoneEvaluator(zones=[exclude_zone, include_zone])
    box = BoundingBox("car", 0.9, 0.1, 0.1, 0.5, 0.5)
    resolved = evaluator.resolve_zone(box, camera_id="cam1")
    assert resolved is not None and resolved.id == "porch"

    exclude_only = SpatialZoneEvaluator(zones=[exclude_zone])
    assert exclude_only.resolve_zone(box, camera_id="cam1") is None
    assert exclude_only.is_excluded(box, camera_id="cam1") is True

    vehicle_exclude = PolygonZoneConfig(
        id="street-vehicle",
        name="Street",
        camera_id="cam1",
        polygon=_square(),
        mode="exclude",
        ignore_categories=["vehicle"],
    )
    vehicle_eval = SpatialZoneEvaluator(zones=[vehicle_exclude])
    car_box = BoundingBox("car", 0.9, 0.1, 0.1, 0.5, 0.5)
    person_box = BoundingBox("person", 0.9, 0.1, 0.1, 0.5, 0.5)
    assert vehicle_eval.is_excluded(car_box, camera_id="cam1") is True
    assert vehicle_eval.is_excluded(person_box, camera_id="cam1") is False


def _event(
    event_id: str,
    category: EventCategory,
    box: BoundingBox,
    *,
    metadata: dict[str, object] | None = None,
) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=ThreatLevel.HIGH,
        summary=f"{category.value} detected",
        metadata=metadata or {},
        metrics=DetectionMetrics(bounding_boxes=[box]),
    )


def test_should_notify_suppresses_events_in_exclude_zone_with_ignore_categories() -> None:
    """TR-13: exclude and include zone ignore_categories both gate notifications."""
    street_zone = PolygonZoneConfig(
        id="street",
        name="Street",
        camera_id="cam1",
        polygon=_square(),
        mode="exclude",
        ignore_categories=["vehicle"],
    )
    car_box = BoundingBox("car", 0.9, 0.1, 0.1, 0.5, 0.5)
    person_box = BoundingBox("person", 0.9, 0.1, 0.1, 0.5, 0.5)
    vehicle_event = _event("inside-vehicle", EventCategory.VEHICLE, car_box)
    person_event = _event(
        "inside-person",
        EventCategory.UNKNOWN_VISITOR,
        person_box,
        metadata={"detection_type": "person"},
    )
    config = LookoutConfig(
        cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost/cam1")],
        zones=[street_zone],
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=config,
    )
    assert service.should_notify(vehicle_event, pass_num=1) is False
    assert service.should_notify(person_event, pass_num=1) is True

    include_ignore = PolygonZoneConfig(
        id="lawn",
        name="Lawn",
        camera_id="cam1",
        polygon=_square(),
        mode="include",
        ignore_categories=["vehicle"],
    )
    include_config = LookoutConfig(
        cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost/cam1")],
        zones=[include_ignore],
    )
    include_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=MockNotificationAdapter(),
        config=include_config,
    )
    assert include_service.should_notify(vehicle_event, pass_num=1) is False
    assert include_service.should_notify(person_event, pass_num=1) is True


def test_zones_crud_endpoints_validate_and_persist(tmp_path: Path) -> None:
    """TR-14: zones CRUD validates payloads, persists YAML, and keeps legacy list."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text("system_name: Lookout\n", encoding="utf-8")
    porch = PolygonZoneConfig(
        id="porch",
        name="Porch",
        camera_id="cam1",
        polygon=[(0.0, 0.0), (0.5, 0.0), (0.5, 1.0), (0.0, 1.0)],
    )
    app = create_app(
        config=LookoutConfig(
            cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost/cam1")],
            zones=[porch],
        ),
        config_path=str(config_path),
    )
    with TestClient(app) as client:
        narrow = client.get("/api/zones")
        assert narrow.status_code == 200
        assert narrow.json() == {"zones": [{"id": "porch", "name": "Porch", "camera_id": "cam1"}]}
        detail = client.get("/api/zones", params={"detail": 1}).json()["zones"]
        assert detail[0]["mode"] == "include"
        assert detail[0]["ignore_categories"] == []
        assert detail[0]["polygon"] == [[0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0]]

        created = client.post(
            "/api/zones",
            json={
                "id": "street",
                "name": "Street",
                "camera_id": "cam1",
                "polygon": [[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]],
                "mode": "exclude",
                "ignore_categories": ["vehicle"],
            },
        )
        assert created.status_code == 200, created.text
        assert created.json()["zone"]["mode"] == "exclude"

        duplicate = client.post(
            "/api/zones",
            json={
                "id": "street",
                "name": "Street",
                "camera_id": "cam1",
                "polygon": [[0.5, 0.0], [1.0, 0.0], [1.0, 1.0]],
            },
        )
        assert duplicate.status_code == 409
        invalid = client.post(
            "/api/zones",
            json={"id": "bad", "name": "Bad", "polygon": [[0.0, 0.0], [1.0, 1.0]]},
        )
        assert invalid.status_code == 422
        fetched = client.get("/api/zones/street")
        assert fetched.status_code == 200
        assert fetched.json()["zone"]["name"] == "Street"

        updated = client.put(
            "/api/zones/street",
            json={
                "id": "street",
                "name": "Street Front",
                "camera_id": "cam1",
                "polygon": [[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]],
                "mode": "exclude",
                "ignore_categories": ["vehicle", "animal"],
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["zone"]["name"] == "Street Front"
        mismatch = client.put(
            "/api/zones/street",
            json={
                "id": "other",
                "name": "Mismatch",
                "camera_id": "cam1",
                "polygon": [[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]],
            },
        )
        assert mismatch.status_code == 422
        assert (
            client.put(
                "/api/zones/missing",
                json={
                    "id": "missing",
                    "name": "Missing",
                    "camera_id": "cam1",
                    "polygon": [[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]],
                },
            ).status_code
            == 404
        )
        persisted = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert any(
            zone["id"] == "street" and zone["mode"] == "exclude" for zone in persisted["zones"]
        )
        deleted = client.delete("/api/zones/street")
        assert deleted.status_code == 200
        assert client.delete("/api/zones/street").status_code == 404
