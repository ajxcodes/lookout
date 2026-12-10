"""Per-camera aggregate counts are scope totals, not page counts (issue #197)."""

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


def _seed_repo() -> InMemoryEventRepository:
    repo = InMemoryEventRepository()
    base = datetime.now(UTC) - timedelta(seconds=60)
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


def _client() -> TestClient:
    return TestClient(create_app(repository=_seed_repo()))


# TR-5
def test_camera_counts_are_scope_totals_not_page_counts() -> None:
    client = _client()

    body = client.get("/api/events/camera-counts", params={"filter": "all"}).json()
    assert body["counts"] == {
        "office-cam": 55,
        "mochi-crate-cam": 120,
        "front-door": 25,
        "backyard": 90,
        "mochi-pan-cam": 270,
    }
    assert sum(body["counts"].values()) == body["total"] == 560

    # Page parameters must not change the aggregate.
    small = client.get("/api/events/camera-counts", params={"filter": "all", "limit": 5}).json()
    large = client.get("/api/events/camera-counts", params={"filter": "all", "limit": 500}).json()
    assert small["counts"] == body["counts"]
    assert large["counts"] == body["counts"]


# TR-6
def test_camera_counts_follow_the_active_chip() -> None:
    client = _client()

    body = client.get("/api/events/camera-counts", params={"filter": "vehicle"}).json()
    assert body["counts"] == {"office-cam": 18, "mochi-pan-cam": 67}
    assert body["total"] == 85
    assert "mochi-crate-cam" not in body["counts"]
