"""Server-side keyset pagination tests (issue #197)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

#: Per-camera seed shape shared by the new issue-197 suites (620 rows, 60 FPs).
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
                        metadata=(
                            {"kind": "ding"}
                            if category
                            in (EventCategory.COURIER_DELIVERY, EventCategory.FOOD_DELIVERY)
                            else {}
                        ),
                        matched_entities=["Mochi"] if category is EventCategory.KNOWN_PET else [],
                    )
                )
            )
            counter += 1
    return repo


def _client(repo: InMemoryEventRepository | None = None) -> TestClient:
    return TestClient(create_app(repository=repo or _seed_repo()))


# TR-1
def test_all_events_reachable_across_pages() -> None:
    client = _client()

    page = client.get("/api/events", params={"filter": "all", "limit": 50}).json()
    assert page["total"] == 560
    assert len(page["events"]) == 50
    assert page["has_more"] is True
    assert page["next_cursor"]

    seen = {event["id"] for event in page["events"]}
    cursor = page["next_cursor"]
    pages = 1
    final_page_size = len(page["events"])
    while cursor:
        nxt = client.get(
            "/api/events", params={"filter": "all", "limit": 50, "cursor": cursor}
        ).json()
        ids = [event["id"] for event in nxt["events"]]
        assert not set(ids) & seen, "a cursor page repeated a row"
        seen.update(ids)
        assert nxt["total"] == 560
        final_page_size = len(ids)
        pages += 1
        cursor = nxt["next_cursor"] if nxt["has_more"] else None

    assert len(seen) == 560
    assert pages == 12
    assert final_page_size < 50


# TR-2
def test_filtered_total_is_not_a_page_count() -> None:
    client = _client()

    vehicle = client.get("/api/events", params={"filter": "vehicle", "limit": 50}).json()
    assert vehicle["total"] == 85
    assert len(vehicle["events"]) == 50
    assert vehicle["has_more"] is True


# TR-3
def test_sse_insert_at_head_does_not_duplicate_or_skip_cursor_pages() -> None:
    repo = _seed_repo()
    client = _client(repo)

    def pre_insert_ids() -> set[str]:
        collected: set[str] = set()
        cursor: str | None = None
        while True:
            params: dict[str, object] = {"filter": "all", "limit": 500}
            if cursor:
                params["cursor"] = cursor
            body = client.get("/api/events", params=params).json()
            collected.update(event["id"] for event in body["events"])
            if not body["has_more"]:
                return collected
            cursor = body["next_cursor"]

    expected = pre_insert_ids()
    assert len(expected) == 560

    first = client.get("/api/events", params={"filter": "all", "limit": 50}).json()
    first_ids = {event["id"] for event in first["events"]}
    cursor = first["next_cursor"]
    assert cursor

    asyncio.run(
        repo.save(
            CameraEvent(
                id="inserted-at-head",
                camera_id="front-door",
                timestamp=datetime.now(UTC) + timedelta(seconds=5),
                category=EventCategory.COURIER_DELIVERY,
                threat_level=ThreatLevel.LOW,
                summary="Inserted at head during a scroll",
            )
        )
    )

    seen = set(first_ids)
    while cursor:
        nxt = client.get(
            "/api/events", params={"filter": "all", "limit": 50, "cursor": cursor}
        ).json()
        ids = [event["id"] for event in nxt["events"]]
        assert not set(ids) & seen, "insert at head shifted the cursor page"
        seen.update(ids)
        cursor = nxt["next_cursor"] if nxt["has_more"] else None

    assert seen == expected
    assert "inserted-at-head" not in seen


# TR-4
def test_legacy_offset_pagination_still_pages() -> None:
    client = _client()

    first = client.get("/api/events", params={"filter": "all", "limit": 50}).json()
    second = client.get("/api/events", params={"filter": "all", "limit": 50, "offset": 50}).json()

    first_ids = {event["id"] for event in first["events"]}
    second_ids = {event["id"] for event in second["events"]}
    assert len(second_ids) == 50
    assert not first_ids & second_ids
    assert second["total"] == 560
    assert second["offset"] == 50
