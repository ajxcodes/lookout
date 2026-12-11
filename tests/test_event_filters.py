"""Viewer event-filter resolver, API matrix, counts, and 400 validation tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.domain.event_filters import (
    CHIP_FILTERS,
    FILTERS_BY_KEY,
    EventFilterSpec,
    matches_scope_payload,
    resolve_event_filter,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

SEED: tuple[tuple[EventCategory, int, ThreatLevel], ...] = (
    (EventCategory.VEHICLE, 4, ThreatLevel.LOW),
    (EventCategory.KNOWN_PET, 3, ThreatLevel.INFO),
    (EventCategory.UNKNOWN_VISITOR, 5, ThreatLevel.LOW),
    (EventCategory.FALSE_POSITIVE, 6, ThreatLevel.INFO),
    (EventCategory.VERIFIED_RESIDENT, 2, ThreatLevel.INFO),
    (EventCategory.COURIER_DELIVERY, 4, ThreatLevel.LOW),
    (EventCategory.FOOD_DELIVERY, 2, ThreatLevel.LOW),
    (EventCategory.PACKAGE_EVENT, 2, ThreatLevel.LOW),
    (EventCategory.PET_ELIMINATION, 2, ThreatLevel.INFO),
    (EventCategory.ANIMAL_WILDLIFE, 3, ThreatLevel.INFO),
    (EventCategory.ACOUSTIC_ANOMALY, 2, ThreatLevel.LOW),
    (EventCategory.MANUAL_CAPTURE, 2, ThreatLevel.INFO),
    (EventCategory.SECURITY_INTRUSION, 2, ThreatLevel.MEDIUM),
)

EXPECTED: dict[str, int] = {
    "all": 36,
    "all_events": 42,
    "doorbell": 2,
    "person": 5,
    "resident": 2,
    "vehicle": 4,
    "courier": 4,
    "food": 2,
    "package": 2,
    "pet": 5,
    "known_pet": 3,
    "pet_elimination": 2,
    "wildlife": 3,
    "threat": 2,
    "audio": 2,
    "manual_capture": 2,
    "ignored": 6,
}


def _config(tmp_path: Path) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "lookout.db"),
        )
    )


def _client(repo: InMemoryEventRepository, tmp_path: Path) -> TestClient:
    return TestClient(create_app(config=_config(tmp_path), repository=repo))


def _seed_repo() -> InMemoryEventRepository:
    repo = InMemoryEventRepository()
    now = datetime.now(UTC)
    counter = 0

    def add(
        category: EventCategory,
        threat: ThreatLevel,
        metadata: dict[str, Any] | None = None,
        camera_id: str = "front-porch",
    ) -> None:
        nonlocal counter
        counter += 1
        asyncio.run(
            repo.save(
                CameraEvent(
                    id=f"e{counter}",
                    camera_id=camera_id,
                    timestamp=now,
                    category=category,
                    threat_level=threat,
                    summary=f"{category.value} {counter}",
                    metadata=metadata or {},
                )
            )
        )

    for category, count, threat in SEED:
        for _ in range(count):
            add(category, threat)
    add(EventCategory.ABSTAINED, ThreatLevel.INFO, {"kind": "ding"})
    add(EventCategory.ABSTAINED, ThreatLevel.INFO, {"trigger": "ding"})
    add(EventCategory.ABSTAINED, ThreatLevel.INFO, {})
    return repo


@pytest.fixture
def seeded_client(tmp_path: Path) -> TestClient:
    return _client(_seed_repo(), tmp_path)


# TR-1
def test_resolver_maps_every_chip_to_its_spec() -> None:
    expected: dict[str, dict[str, Any]] = {
        "all": {
            "categories": None,
            "exclude": {EventCategory.FALSE_POSITIVE},
            "min_threat": None,
            "kinds": set(),
        },
        "all_events": {"categories": None, "exclude": set(), "min_threat": None, "kinds": set()},
        "doorbell": {
            "categories": None,
            "exclude": {EventCategory.FALSE_POSITIVE},
            "min_threat": None,
            "kinds": {"ding"},
        },
        "person": {
            "categories": {EventCategory.UNKNOWN_VISITOR},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "resident": {
            "categories": {EventCategory.VERIFIED_RESIDENT},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "vehicle": {
            "categories": {EventCategory.VEHICLE},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "courier": {
            "categories": {EventCategory.COURIER_DELIVERY},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "food": {
            "categories": {EventCategory.FOOD_DELIVERY},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "package": {
            "categories": {EventCategory.PACKAGE_EVENT},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "pet": {
            "categories": {EventCategory.KNOWN_PET, EventCategory.PET_ELIMINATION},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "known_pet": {
            "categories": {EventCategory.KNOWN_PET},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "pet_elimination": {
            "categories": {EventCategory.PET_ELIMINATION},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "wildlife": {
            "categories": {EventCategory.ANIMAL_WILDLIFE},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "threat": {
            "categories": None,
            "exclude": {EventCategory.FALSE_POSITIVE},
            "min_threat": ThreatLevel.MEDIUM,
            "kinds": set(),
        },
        "audio": {
            "categories": {EventCategory.ACOUSTIC_ANOMALY},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "manual_capture": {
            "categories": {EventCategory.MANUAL_CAPTURE},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
        "ignored": {
            "categories": {EventCategory.FALSE_POSITIVE},
            "exclude": set(),
            "min_threat": None,
            "kinds": set(),
        },
    }

    assert [spec.key for spec in CHIP_FILTERS] == list(expected)
    for key, wanted in expected.items():
        spec: EventFilterSpec = FILTERS_BY_KEY[key]
        actual_categories = set(spec.categories) if spec.categories is not None else None
        assert actual_categories == wanted["categories"], key
        assert set(spec.exclude_categories) == wanted["exclude"], key
        assert spec.min_threat == wanted["min_threat"], key
        assert set(spec.metadata_kinds) == wanted["kinds"], key

    threat = resolve_event_filter("threat")
    assert threat.min_threat == ThreatLevel.MEDIUM
    assert threat.categories is None


# TR-2
def test_unknown_and_conflicting_filters_return_400(seeded_client: TestClient) -> None:
    for payload in ({"category": "__bogus__"}, {"filter": "__bogus__"}):
        response = seeded_client.get("/api/events", params=payload)
        assert response.status_code == 400
        assert "__bogus__" in response.json()["detail"]

    conflict = seeded_client.get("/api/events", params={"filter": "person", "category": "vehicle"})
    assert conflict.status_code == 400

    invalid_threat = seeded_client.get("/api/events", params={"min_threat": 5})
    assert invalid_threat.status_code == 400


# TR-3
def test_every_chip_returns_only_matching_events(seeded_client: TestClient) -> None:
    for chip, expected in EXPECTED.items():
        body = seeded_client.get("/api/events", params={"filter": chip, "limit": 500}).json()
        assert body["total"] == expected, (chip, body["total"], expected)
        assert len(body["events"]) == expected, (chip, len(body["events"]), expected)
        spec = FILTERS_BY_KEY[chip]
        for event in body["events"]:
            assert spec.matches_payload(event), (chip, event["id"])


# TR-4
def test_default_all_hides_false_positives(seeded_client: TestClient) -> None:
    total_all_events = seeded_client.get(
        "/api/events", params={"filter": "all_events", "limit": 500}
    ).json()["total"]
    total_ignored = seeded_client.get(
        "/api/events", params={"filter": "ignored", "limit": 500}
    ).json()["total"]

    for params in ({}, {"filter": "all"}):
        body = seeded_client.get("/api/events", params={**params, "limit": 500}).json()
        assert body["total"] == total_all_events - total_ignored
        assert all(event["category"] != "false_positive" for event in body["events"])

    everything = seeded_client.get(
        "/api/events", params={"filter": "all_events", "limit": 500}
    ).json()
    assert everything["total"] == 42
    assert any(event["category"] == "false_positive" for event in everything["events"])

    ignored = seeded_client.get("/api/events", params={"filter": "ignored", "limit": 500}).json()
    assert ignored["total"] == total_ignored
    assert {event["category"] for event in ignored["events"]} == {"false_positive"}


# TR-5
def test_threats_filters_by_level_not_category(seeded_client: TestClient) -> None:
    body = seeded_client.get("/api/events", params={"filter": "threat", "limit": 500}).json()
    assert body["total"] == 2
    assert all(event["threat_level"] >= int(ThreatLevel.MEDIUM) for event in body["events"])
    assert all(event["category"] != "false_positive" for event in body["events"])
    assert all(event["category"] != "threat" for event in body["events"])

    legacy = seeded_client.get("/api/events", params={"category": "threat", "limit": 500}).json()
    assert legacy["total"] == body["total"]


# TR-6
def test_doorbell_matches_kind_and_trigger_metadata(seeded_client: TestClient) -> None:
    body = seeded_client.get("/api/events", params={"filter": "doorbell", "limit": 500}).json()
    assert body["total"] == 2
    assert len(body["events"]) == 2
    kinds = {
        (event["metadata"].get("kind"), event["metadata"].get("trigger"))
        for event in body["events"]
    }
    assert kinds == {("ding", None), (None, "ding")}

    counts = seeded_client.get("/api/events/counts").json()["counts"]
    assert counts["doorbell"] == body["total"]


# TR-7
def test_counts_endpoint_matches_chip_lists(seeded_client: TestClient) -> None:
    body = seeded_client.get("/api/events/counts").json()
    counts = body["counts"]

    assert set(body) == {"counts", "scope_total"}
    assert set(counts) == {spec.key for spec in CHIP_FILTERS}
    assert counts == EXPECTED
    assert body["scope_total"] == 42

    for chip in EXPECTED:
        listed = seeded_client.get("/api/events", params={"filter": chip, "limit": 500}).json()
        assert counts[chip] == len(listed["events"]), chip

    assert counts["all"] == counts["all_events"] - counts["ignored"]
    assert counts["pet"] == counts["known_pet"] + counts["pet_elimination"]


# TR-8
def test_counts_respects_camera_scope(tmp_path: Path) -> None:
    repo = InMemoryEventRepository()
    now = datetime.now(UTC)
    counter = 0
    for camera_id in ("cam-a", "cam-b"):
        for category in (
            EventCategory.VEHICLE,
            EventCategory.UNKNOWN_VISITOR,
            EventCategory.FALSE_POSITIVE,
        ):
            counter += 1
            asyncio.run(
                repo.save(
                    CameraEvent(
                        id=f"s{counter}",
                        camera_id=camera_id,
                        timestamp=now,
                        category=category,
                        threat_level=ThreatLevel.LOW,
                        summary=f"{category.value} {counter}",
                    )
                )
            )
    client = _client(repo, tmp_path)

    scoped = client.get("/api/events/counts", params={"camera_id": "cam-a"}).json()
    assert scoped["scope_total"] == 3
    assert scoped["counts"]["vehicle"] == 1
    assert scoped["counts"]["person"] == 1
    assert scoped["counts"]["ignored"] == 1
    assert scoped["counts"]["all"] == 2

    both = client.get(
        "/api/events/counts",
        params=[("camera_ids", "cam-a"), ("camera_ids", "cam-b")],
    ).json()
    unscoped = client.get("/api/events/counts").json()
    assert both == unscoped
    assert both["scope_total"] == 6


def test_live_shaped_dataset_hides_false_positives_from_default_surfaces(
    tmp_path: Path,
) -> None:
    """TR-12 (AC6): the live-shaped 277 rows split 173 visible / 104 ignored."""
    repo = InMemoryEventRepository()
    base = datetime.now(UTC) - timedelta(minutes=30)
    categories = [EventCategory.FALSE_POSITIVE] * 104 + [EventCategory.UNKNOWN_VISITOR] * 173
    for index, category in enumerate(categories):
        asyncio.run(
            repo.save(
                CameraEvent(
                    id=f"live-{index}",
                    camera_id="front-porch",
                    timestamp=base + timedelta(seconds=index),
                    category=category,
                    threat_level=ThreatLevel.INFO,
                    summary=f"{category.value} {index}",
                )
            )
        )
    client = _client(repo, tmp_path)

    default = client.get("/api/events", params={"limit": 500}).json()
    assert default["total"] == 173
    assert all(event["category"] != "false_positive" for event in default["events"])

    ignored = client.get("/api/events", params={"filter": "ignored", "limit": 500}).json()
    assert ignored["total"] == 104
    assert {event["category"] for event in ignored["events"]} == {"false_positive"}

    everything = client.get("/api/events", params={"filter": "all_events", "limit": 500}).json()
    assert everything["total"] == 277

    counts_body = client.get("/api/events/counts").json()
    counts = counts_body["counts"]
    assert (counts["all"], counts["ignored"], counts["all_events"]) == (173, 104, 277)
    assert counts_body["scope_total"] == 277

    window = {
        "start_time": (base - timedelta(seconds=1)).isoformat(),
        "end_time": (base + timedelta(seconds=400)).isoformat(),
        "buckets": 10,
    }
    visible_histogram = client.get("/api/events/histogram", params=window).json()
    all_histogram = client.get(
        "/api/events/histogram", params={**window, "filter": "all_events"}
    ).json()
    assert visible_histogram["total"] == 173
    assert all_histogram["total"] == 277


# TR-7
def test_scope_payload_matcher_filters_query_zone_entity_and_time() -> None:
    payload = {
        "id": "e1",
        "camera_id": "cam-front",
        "timestamp": "2026-02-01T12:00:00+00:00",
        "category": "vehicle",
        "threat_level": 3,
        "summary": "Silver Honda idling",
        "zone_id": "driveway",
        "vehicle_id": "veh-honda",
        "matched_entities": ["Silver Honda"],
        "metadata": {"tags": ["delivery"]},
    }
    start = datetime(2026, 2, 1, 11, 0, tzinfo=UTC)
    end = datetime(2026, 2, 1, 13, 0, tzinfo=UTC)
    in_scope = {
        "query": "honda delivery",
        "zone_id": "driveway",
        "entity": "Silver Honda",
        "start_time": start,
        "end_time": end,
    }
    assert matches_scope_payload(payload, **in_scope) is True

    assert matches_scope_payload(payload, **{**in_scope, "zone_id": "lawn"}) is False
    assert matches_scope_payload(payload, **{**in_scope, "entity": "Blue Civic"}) is False
    assert (
        matches_scope_payload(
            payload,
            **{
                **in_scope,
                "start_time": datetime(2026, 2, 1, 13, 0, tzinfo=UTC),
                "end_time": datetime(2026, 2, 1, 14, 0, tzinfo=UTC),
            },
        )
        is False
    )
    assert matches_scope_payload(payload, **{**in_scope, "query": "honda courier"}) is False

    # A naive stored timestamp is treated as UTC rather than rejected.
    naive = {**payload, "timestamp": "2026-02-01T12:00:00"}
    assert matches_scope_payload(naive, start_time=start, end_time=end) is True
