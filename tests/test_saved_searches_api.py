"""API tests for installation-scoped saved event searches (#292)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository, InMemorySavedSearchRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.sqlite.saved_searches import SqliteSavedSearchRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.saved_searches import (
    DuplicateSavedSearchNameError,
    SavedSearchFilters,
    filters_from_query_params,
    new_saved_search,
)

BASE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _config(tmp_path: Path, camera_ids: tuple[str, ...] = ("cam-front",)) -> LookoutConfig:
    return LookoutConfig(
        system_name="saved-search-tests",
        storage=StorageConfig(base_path=str(tmp_path / "data"), database_path=":memory:"),
        cameras=[
            CameraConfig(
                id=camera_id,
                name=camera_id.replace("-", " ").title(),
                stream_url=f"rtsp://localhost:8554/{camera_id}",
                camera_type="generic",
                enabled=True,
            )
            for camera_id in camera_ids
        ],
    )


def _seed(repository: InMemoryEventRepository) -> None:
    events = (
        CameraEvent(
            id="evt-courier",
            camera_id="cam-front",
            timestamp=BASE,
            category=EventCategory.COURIER_DELIVERY,
            threat_level=ThreatLevel.LOW,
            summary="Courier left a package at the front door",
        ),
        CameraEvent(
            id="evt-resident",
            camera_id="cam-front",
            timestamp=BASE + timedelta(minutes=1),
            category=EventCategory.VERIFIED_RESIDENT,
            threat_level=ThreatLevel.INFO,
            summary="Resident came home",
        ),
        CameraEvent(
            id="evt-vehicle",
            camera_id="cam-front",
            timestamp=BASE + timedelta(minutes=2),
            category=EventCategory.VEHICLE,
            threat_level=ThreatLevel.MEDIUM,
            summary="Vehicle idling in the driveway",
        ),
    )
    asyncio.run(_save_all(repository, events))


async def _save_all(repository: InMemoryEventRepository, events: tuple[CameraEvent, ...]) -> None:
    for event in events:
        await repository.save(event)


def _filters() -> dict[str, object]:
    return {
        "version": 1,
        "filter": "courier",
        "query": "package",
        "camera_ids": ["cam-front"],
        "zone_id": "",
        "entity": "",
        "min_threat": 1,
        "time": {
            "preset": "custom",
            "start": (BASE - timedelta(hours=1)).isoformat(),
            "end": (BASE + timedelta(hours=1)).isoformat(),
        },
    }


def _snapshot(repository: InMemoryEventRepository) -> str:
    rows = [
        dataclasses.asdict(event)
        for event in sorted(repository._events.values(), key=lambda event: event.id)
    ]
    return json.dumps(rows, sort_keys=True, default=str)


def test_saved_search_survives_sqlite_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "lookout.db"
    config = _config(tmp_path)
    config.storage.database_path = str(db_path)
    repository = SqliteEventRepository(db_path=db_path)

    with TestClient(create_app(config=config, repository=repository)) as client:
        created = client.post(
            "/api/saved-searches", json={"name": "Doorstep packages", "filters": _filters()}
        )
        assert created.status_code == 200, created.text
        record = created.json()
        search_id = record["id"]

    repository.manager.close()

    second_repository = SqliteEventRepository(db_path=db_path)
    with TestClient(create_app(config=config, repository=second_repository)) as client:
        restored = client.get("/api/saved-searches")
        assert restored.status_code == 200
        searches = restored.json()["searches"]
        assert [row["id"] for row in searches] == [search_id]
        assert searches[0]["name"] == "Doorstep packages"
        assert searches[0]["filters"] == record["filters"]
        assert searches[0]["created_at"] == record["created_at"]

    second_repository.manager.close()


def test_saved_search_returns_the_same_events_as_a_manual_query(tmp_path: Path) -> None:
    repository = InMemoryEventRepository()
    _seed(repository)
    app = create_app(
        config=_config(tmp_path),
        repository=repository,
        saved_search_repository=InMemorySavedSearchRepository(),
    )
    filters = _filters()
    with TestClient(app) as client:
        created = client.post(
            "/api/saved-searches", json={"name": "Courier packages", "filters": filters}
        )
        assert created.status_code == 200, created.text
        search_id = created.json()["id"]
        share = client.get(f"/api/saved-searches/{search_id}/share").json()

        saved_view = client.get(f"/api/events?{share['query']}").json()
        manual_view = client.get(
            "/api/events",
            params={
                "filter": "courier",
                "query": "package",
                "camera_ids": ["cam-front"],
                "min_threat": 1,
                "start_time": filters["time"]["start"],  # type: ignore[index]
                "end_time": filters["time"]["end"],  # type: ignore[index]
            },
        ).json()

        assert [row["id"] for row in saved_view["events"]] == ["evt-courier"]
        assert [row["id"] for row in saved_view["events"]] == [
            row["id"] for row in manual_view["events"]
        ]
        assert saved_view["total"] == manual_view["total"] == 1


def test_rename_duplicate_and_delete_never_mutate_events(tmp_path: Path) -> None:
    repository = InMemoryEventRepository()
    _seed(repository)
    app = create_app(
        config=_config(tmp_path),
        repository=repository,
        saved_search_repository=InMemorySavedSearchRepository(),
    )
    before = _snapshot(repository)

    with TestClient(app) as client:
        created = client.post(
            "/api/saved-searches", json={"name": "Doorstep packages", "filters": _filters()}
        ).json()
        search_id = created["id"]

        renamed = client.put(
            f"/api/saved-searches/{search_id}", json={"name": "Doorstep deliveries"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["id"] == search_id
        assert renamed.json()["filters"] == created["filters"]
        assert renamed.json()["created_at"] == created["created_at"]

        updated_filters = {**_filters(), "filter": "vehicle", "query": ""}
        replaced = client.put(f"/api/saved-searches/{search_id}", json={"filters": updated_filters})
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["filters"]["filter"] == "vehicle"

        duplicated = client.post(
            f"/api/saved-searches/{search_id}/duplicate", json={"name": "Doorstep copy"}
        )
        assert duplicated.status_code == 200, duplicated.text
        duplicate = duplicated.json()
        assert duplicate["id"] != search_id
        assert duplicate["filters"] == replaced.json()["filters"]
        assert duplicate["created_at"] != duplicate["id"]

        source = client.get("/api/saved-searches").json()["searches"]
        source_row = next(row for row in source if row["id"] == search_id)
        assert source_row["filters"] == replaced.json()["filters"]
        assert source_row["created_at"] == created["created_at"]

        assert client.delete(f"/api/saved-searches/{duplicate['id']}").status_code == 200
        remaining = client.get("/api/saved-searches").json()["searches"]
        assert [row["id"] for row in remaining] == [search_id]

    assert _snapshot(repository) == before
    assert repository._events["evt-courier"].bookmarked is False


def test_duplicate_uses_copy_suffixes_and_enforces_unique_names(tmp_path: Path) -> None:
    repository = InMemoryEventRepository()
    app = create_app(
        config=_config(tmp_path),
        repository=repository,
        saved_search_repository=InMemorySavedSearchRepository(),
    )
    with TestClient(app) as client:
        created = client.post(
            "/api/saved-searches", json={"name": "Packages", "filters": _filters()}
        ).json()
        search_id = created["id"]

        first = client.post(f"/api/saved-searches/{search_id}/duplicate", json={})
        assert first.status_code == 200, first.text
        assert first.json()["name"] == "Packages (copy)"

        second = client.post(f"/api/saved-searches/{search_id}/duplicate", json={})
        assert second.status_code == 200, second.text
        assert second.json()["name"] == "Packages (copy 2)"

        assert (
            client.post(
                "/api/saved-searches", json={"name": "Packages", "filters": _filters()}
            ).status_code
            == 409
        )
        other = client.post(
            "/api/saved-searches", json={"name": "Other", "filters": _filters()}
        ).json()
        assert (
            client.put(f"/api/saved-searches/{other['id']}", json={"name": "Packages"}).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/saved-searches/{search_id}/duplicate", json={"name": "Packages"}
            ).status_code
            == 409
        )

        long_name = "N" * 80
        long_created = client.post(
            "/api/saved-searches", json={"name": long_name, "filters": _filters()}
        )
        assert long_created.status_code == 200, long_created.text
        long_duplicate = client.post(
            f"/api/saved-searches/{long_created.json()['id']}/duplicate", json={}
        )
        assert long_duplicate.status_code == 200, long_duplicate.text
        assert len(long_duplicate.json()["name"]) <= 80
        assert long_duplicate.json()["name"].endswith("(copy)")

        assert (
            client.post(
                "/api/saved-searches", json={"name": "X" * 81, "filters": _filters()}
            ).status_code
            == 422
        )
        assert (
            client.put(f"/api/saved-searches/{search_id}", json={"name": "X" * 81}).status_code
            == 422
        )


def test_share_query_contains_only_filter_fields_and_warns_on_missing_cameras(
    tmp_path: Path,
) -> None:
    repository = InMemoryEventRepository()
    app = create_app(
        config=_config(tmp_path, camera_ids=("cam-front",)),
        repository=repository,
        saved_search_repository=InMemorySavedSearchRepository(),
    )
    filters = {**_filters(), "camera_ids": ["cam-front", "cam-gone"]}
    with TestClient(app) as client:
        record = client.post(
            "/api/saved-searches", json={"name": "Front and gone", "filters": filters}
        ).json()
        response = client.get(f"/api/saved-searches/{record['id']}/share")
        assert response.status_code == 200
        payload = response.json()

        query = payload["query"]
        assert payload["path"] == f"?{query}"
        assert "saved=1" in query
        assert query.endswith("&saved=1")
        lowered = query.lower()
        for secret in ("api_key", "token", "password", "secret", "authorization"):
            assert secret not in lowered
        assert record["name"] not in query
        assert record["id"] not in query

        parsed = filters_from_query_params(query)
        assert parsed.camera_ids == ("cam-front", "cam-gone")
        assert payload["warnings"] == [{"code": "unknown_camera", "camera_id": "cam-gone"}]


def test_unknown_camera_is_stored_and_degrades_at_apply_time(tmp_path: Path) -> None:
    repository = InMemoryEventRepository()
    _seed(repository)
    app = create_app(
        config=_config(tmp_path),
        repository=repository,
        saved_search_repository=InMemorySavedSearchRepository(),
    )
    filters = {**_filters(), "camera_ids": ["cam-ghost"]}
    with TestClient(app) as client:
        created = client.post(
            "/api/saved-searches", json={"name": "Ghost camera", "filters": filters}
        )
        assert created.status_code == 200, created.text

        share = client.get(f"/api/saved-searches/{created.json()['id']}/share").json()
        parsed = filters_from_query_params(share["query"])
        assert parsed.camera_ids == ("cam-ghost",)
        assert share["warnings"] == [{"code": "unknown_camera", "camera_id": "cam-ghost"}]

        events = client.get("/api/events", params={"camera_ids": ["cam-ghost"]})
        assert events.status_code == 200
        assert events.json()["total"] == 0


def test_sqlite_saved_search_repository_orders_and_skips_corrupt_rows(
    tmp_path: Path,
) -> None:
    repository = SqliteSavedSearchRepository(db_path=tmp_path / "saved.db")

    async def _exercise() -> None:
        filters = SavedSearchFilters.from_dict({"filter": "courier"})
        beta = await repository.create_saved_search(new_saved_search("beta", filters))
        alpha = await repository.create_saved_search(new_saved_search("Alpha", filters))
        with pytest.raises(DuplicateSavedSearchNameError):
            await repository.create_saved_search(new_saved_search("ALPHA", filters))

        def _insert_corrupt(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO saved_event_searches "
                "(id, name, name_key, filters_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?);",
                (
                    "corrupt",
                    "Corrupt row",
                    "corrupt row",
                    "{not json",
                    datetime.now(UTC).isoformat(),
                    datetime.now(UTC).isoformat(),
                ),
            )

        await repository.manager.execute_write(_insert_corrupt)
        listed = await repository.list_saved_searches()
        assert [search.id for search in listed] == [alpha.id, beta.id]
        assert [search.name for search in listed] == ["Alpha", "beta"]
        assert await repository.get_saved_search("corrupt") is None

        updated = await repository.update_saved_search(
            new_saved_search("Gamma", filters, search_id=alpha.id)
        )
        assert updated is not None and updated.id == alpha.id
        assert await repository.delete_saved_search(beta.id) is True
        assert await repository.delete_saved_search(beta.id) is False

    asyncio.run(_exercise())
