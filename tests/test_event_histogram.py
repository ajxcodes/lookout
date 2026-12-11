"""Server-side 24-hour histogram tests (issue #197)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

CAMERAS: dict[str, tuple[int, list[EventCategory]]] = {
    "office-cam": (
        55,
        [EventCategory.VERIFIED_RESIDENT, EventCategory.UNKNOWN_VISITOR, EventCategory.VEHICLE],
    ),
    "mochi-crate-cam": (
        180,
        [EventCategory.KNOWN_PET, EventCategory.PET_ELIMINATION, EventCategory.FALSE_POSITIVE],
    ),
    "front-door": (
        25,
        [EventCategory.COURIER_DELIVERY, EventCategory.FOOD_DELIVERY, EventCategory.PACKAGE_EVENT],
    ),
    "backyard": (
        90,
        [EventCategory.ANIMAL_WILDLIFE, EventCategory.KNOWN_PET, EventCategory.SECURITY_INTRUSION],
    ),
    "mochi-pan-cam": (
        270,
        [
            EventCategory.KNOWN_PET,
            EventCategory.VERIFIED_RESIDENT,
            EventCategory.VEHICLE,
            EventCategory.ACOUSTIC_ANOMALY,
        ],
    ),
}


def _seed_repo(base: datetime) -> InMemoryEventRepository:
    repo = InMemoryEventRepository()
    counter = 0
    for camera_id, (count, categories) in CAMERAS.items():
        for index in range(count):
            category = categories[index % len(categories)]
            asyncio.run(
                repo.save(
                    CameraEvent(
                        id=f"{camera_id}-{index:03d}",
                        camera_id=camera_id,
                        timestamp=base - timedelta(minutes=counter),
                        category=category,
                        threat_level=(
                            ThreatLevel.MEDIUM
                            if category is EventCategory.SECURITY_INTRUSION
                            else ThreatLevel.LOW
                        ),
                        summary=f"Seeded {category.value} on {camera_id}",
                    )
                )
            )
            counter += 1
    return repo


def _client(repo: InMemoryEventRepository) -> TestClient:
    return TestClient(create_app(repository=repo))


# TR-7
def test_histogram_buckets_sum_to_filtered_total() -> None:
    repo = _seed_repo(datetime.now(UTC) - timedelta(seconds=60))
    client = _client(repo)

    end = datetime.now(UTC) + timedelta(minutes=5)
    start = end - timedelta(hours=25)
    params = {
        "filter": "all",
        "buckets": 48,
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
    }
    body = client.get("/api/events/histogram", params=params).json()

    assert len(body["buckets"]) == 48
    assert body["total"] == 560
    assert sum(bucket["count"] for bucket in body["buckets"]) == 560

    # The list page size cannot change the density window.
    assert client.get("/api/events", params={"filter": "all", "limit": 5}).json()["total"] == 560
    again = client.get("/api/events/histogram", params=params).json()
    assert again["total"] == body["total"]
    assert [bucket["count"] for bucket in again["buckets"]] == [
        bucket["count"] for bucket in body["buckets"]
    ]


# TR-8
def test_histogram_window_excludes_events_outside_range() -> None:
    base = datetime.now(UTC) - timedelta(minutes=10)
    repo = _seed_repo(base)
    client = _client(repo)

    start = base - timedelta(minutes=9)
    params = {
        "filter": "all",
        "buckets": 20,
        "start_time": start.isoformat(),
        "end_time": base.isoformat(),
    }
    body = client.get("/api/events/histogram", params=params).json()

    assert body["total"] == 10
    assert sum(bucket["count"] for bucket in body["buckets"]) == 10
    assert len(body["buckets"]) == 20
    # Only the 10-event slice is inside the window; the remaining buckets are zero.
    assert sum(1 for bucket in body["buckets"] if bucket["count"] == 0) == 10
    assert body["buckets"][1]["count"] == 0
    assert body["buckets"][-1]["count"] == 1
