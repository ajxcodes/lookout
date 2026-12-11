"""TR-1…TR-6: advanced event search, scope filters, zones, and entity create."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, PolygonZoneConfig, StorageConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

ZONE = PolygonZoneConfig(
    id="driveway",
    name="Driveway",
    camera_id="cam-front",
    polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)],
)


def _config(tmp_path: Path, zones: list[PolygonZoneConfig] | None = None) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "data" / "lookout.db"),
        ),
        zones=zones if zones is not None else [ZONE],
    )


def _client(tmp_path: Path, zones: list[PolygonZoneConfig] | None = None) -> TestClient:
    config = _config(tmp_path, zones)
    repo = SqliteEventRepository(db_path=config.storage.database_path)
    return TestClient(create_app(config=config, repository=repo))


def _save(repo: SqliteEventRepository, events: list[CameraEvent]) -> None:
    async def seed() -> None:
        for event in events:
            await repo.save(event)

    asyncio.run(seed())


def _search_seed(repo: SqliteEventRepository) -> None:
    """Three events whose only shared FTS token is a distinct one each."""
    base = datetime.now(UTC) - timedelta(minutes=10)
    _save(
        repo,
        [
            CameraEvent(
                id="priority-event",
                camera_id="cam-front",
                timestamp=base,
                category=EventCategory.PACKAGE_EVENT,
                threat_level=ThreatLevel.LOW,
                summary="Package with overnight priority sticker",
            ),
            CameraEvent(
                id="category-vehicle",
                camera_id="cam-front",
                timestamp=base + timedelta(minutes=1),
                category=EventCategory.VEHICLE,
                threat_level=ThreatLevel.LOW,
                summary="Unmarked van idling",
            ),
            CameraEvent(
                id="tag-event",
                camera_id="cam-front",
                timestamp=base + timedelta(minutes=2),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.INFO,
                summary="Visitor at the door",
                metadata={"tags": ["delivery"]},
            ),
        ],
    )


def _pagination_seed(repo: SqliteEventRepository) -> datetime:
    """Five in-scope vehicle rows plus two out-of-scope rows."""
    base = datetime.now(UTC) - timedelta(minutes=5)
    events = [
        CameraEvent(
            id="courier-summary",
            camera_id="cam-front",
            timestamp=base,
            category=EventCategory.COURIER_DELIVERY,
            threat_level=ThreatLevel.LOW,
            summary="Courier with overnight priority delivery",
        ),
        CameraEvent(
            id="vehicle-match",
            camera_id="cam-front",
            timestamp=base + timedelta(minutes=1),
            category=EventCategory.VEHICLE,
            threat_level=ThreatLevel.HIGH,
            summary="Unmarked van idling",
            zone_id="driveway",
            vehicle_id="veh-honda",
            matched_entities=["Silver Honda"],
            metadata={"tags": ["delivery", "van"]},
        ),
    ]
    for index in range(4):
        events.append(
            CameraEvent(
                id=f"vehicle-page-{index}",
                camera_id="cam-front",
                timestamp=base + timedelta(minutes=2 + index),
                category=EventCategory.VEHICLE,
                threat_level=ThreatLevel.MEDIUM,
                summary=f"Vehicle in driveway {index}",
                zone_id="driveway",
                vehicle_id="veh-honda",
                matched_entities=["Silver Honda"],
            )
        )
    events.append(
        CameraEvent(
            id="lawn-other-zone",
            camera_id="cam-front",
            timestamp=base + timedelta(minutes=8),
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.INFO,
            summary="Lawn care worker",
            zone_id="lawn",
        )
    )
    _save(repo, events)
    return base


def _scope_params(base: datetime) -> dict[str, str | int]:
    return {
        "start_time": (base - timedelta(minutes=1)).isoformat(),
        "end_time": (base + timedelta(minutes=10)).isoformat(),
        "min_threat": 2,
        "zone_id": "driveway",
        "entity": "Silver Honda",
    }


# TR-1
def test_entity_create_round_trip_survives_runtime_clear(tmp_path: Path) -> None:
    client = _client(tmp_path)
    created = client.post(
        "/api/entities",
        json={
            "id": "pet-mochi",
            "name": "Mochi",
            "entity_type": "pet",
            "species": "corgi",
            "emoji": "🐕",
        },
    )
    assert created.status_code == 200, created.text

    client.app.state.custom_entities.clear()
    listed = client.get("/api/entities").json()["entities"]
    row = next(entity for entity in listed if entity["id"] == "pet-mochi")
    assert row["emoji"] == "🐕"
    assert row["species"] == "corgi"


# TR-2
def test_entity_create_rejects_invalid_type_and_blank_name(tmp_path: Path) -> None:
    client = _client(tmp_path)
    before = client.get("/api/entities").json()["entities"]

    invalid_type = client.post(
        "/api/entities", json={"id": "bad", "name": "Bad", "entity_type": "dragon"}
    )
    assert invalid_type.status_code == 422

    blank_name = client.post(
        "/api/entities", json={"id": "pet-blank", "name": "   ", "entity_type": "pet"}
    )
    assert blank_name.status_code == 422

    after = client.get("/api/entities").json()["entities"]
    assert len(after) == len(before)
    assert {entity["id"] for entity in after}.isdisjoint({"bad", "pet-blank"})


# TR-3
def test_search_matches_summary_category_and_tags(tmp_path: Path) -> None:
    config = _config(tmp_path)
    repo = SqliteEventRepository(db_path=config.storage.database_path)
    _search_seed(repo)
    client = TestClient(create_app(config=config, repository=repo))

    def ids_for(query: str) -> set[str]:
        response = client.get("/api/events", params={"query": query, "limit": 50})
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["events"]}

    assert ids_for("priority") == {"priority-event"}
    assert ids_for("vehicle") == {"category-vehicle"}
    assert ids_for("delivery") == {"tag-event"}


# TR-4
def test_filters_compose_with_category_and_cursor_pagination(tmp_path: Path) -> None:
    config = _config(tmp_path)
    repo = SqliteEventRepository(db_path=config.storage.database_path)
    base = _pagination_seed(repo)
    client = TestClient(create_app(config=config, repository=repo))

    scope = {**_scope_params(base), "filter": "vehicle"}
    first = client.get("/api/events", params={**scope, "limit": 2}).json()
    assert first["total"] == 5
    assert first["has_more"] is True

    second = client.get(
        "/api/events", params={**scope, "limit": 2, "cursor": first["next_cursor"]}
    ).json()
    third = client.get(
        "/api/events", params={**scope, "limit": 2, "cursor": second["next_cursor"]}
    ).json()

    ids = [row["id"] for row in first["events"] + second["events"] + third["events"]]
    assert len(ids) == 5
    assert len(set(ids)) == 5


# TR-5
def test_scope_counts_match_filtered_list_under_advanced_scope(tmp_path: Path) -> None:
    config = _config(tmp_path)
    repo = SqliteEventRepository(db_path=config.storage.database_path)
    base = _pagination_seed(repo)
    client = TestClient(create_app(config=config, repository=repo))

    params = _scope_params(base)
    body = client.get("/api/events/counts", params=params).json()
    assert body["scope_total"] == 5
    assert body["counts"]["all"] == 5
    assert body["counts"]["vehicle"] == 5
    assert body["counts"]["threat"] == 5

    invalid = client.get("/api/events/counts", params={**params, "min_threat": 9})
    assert invalid.status_code == 400


# TR-6
def test_zones_endpoint_lists_only_configured_zones(tmp_path: Path) -> None:
    zone = PolygonZoneConfig(
        id="front-yard",
        name="Front Yard",
        camera_id="cam-front",
        polygon=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)],
    )
    client = _client(tmp_path, zones=[zone])
    response = client.get("/api/zones")
    assert response.status_code == 200
    assert response.json() == {
        "zones": [{"id": "front-yard", "name": "Front Yard", "camera_id": "cam-front"}]
    }
