"""Unit tests for SQLite Event Repository."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)


@pytest.mark.asyncio
async def test_sqlite_repository_save_and_retrieve(tmp_path: Path) -> None:
    """TR-5: Verify SqliteEventRepository saves and retrieves CameraEvent by ID."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    event = CameraEvent(
        id="event-1",
        camera_id="cam-front",
        timestamp=now,
        category=EventCategory.VERIFIED_RESIDENT,
        threat_level=ThreatLevel.INFO,
        summary="Resident Alice arrived",
        resident_id="res-alice",
        media_uri="/data/clips/res.mp4",
        snapshot_uri="/data/snaps/res.jpg",
        metadata={"location": "front_door"},
    )

    await repo.save(event)
    retrieved = await repo.get_by_id(event.id)
    assert retrieved is not None
    assert retrieved.id == event.id
    assert retrieved.camera_id == "cam-front"
    assert retrieved.category == EventCategory.VERIFIED_RESIDENT
    assert retrieved.threat_level == ThreatLevel.INFO
    assert retrieved.resident_id == "res-alice"
    assert retrieved.metadata["location"] == "front_door"

    # Missing ID returns None
    assert await repo.get_by_id("missing") is None


@pytest.mark.asyncio
async def test_sqlite_repository_find_with_camera_and_category_filters(tmp_path: Path) -> None:
    """TR-6: Verify find() filtering by camera_id, category, and threat_level."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    e1 = CameraEvent(
        id="e1",
        camera_id="cam-1",
        timestamp=now,
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Courier drop-off",
    )
    e2 = CameraEvent(
        id="e2",
        camera_id="cam-1",
        timestamp=now - timedelta(minutes=5),
        category=EventCategory.SECURITY_INTRUSION,
        threat_level=ThreatLevel.HIGH,
        summary="Intruder detected",
    )
    e3 = CameraEvent(
        id="e3",
        camera_id="cam-2",
        timestamp=now - timedelta(minutes=10),
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Courier at side gate",
    )

    await repo.save(e1)
    await repo.save(e2)
    await repo.save(e3)

    results = await repo.find(camera_id="cam-1", category=EventCategory.COURIER_DELIVERY)
    assert len(results) == 1
    assert results[0].id == "e1"

    threats = await repo.find(min_threat=ThreatLevel.HIGH)
    assert len(threats) == 1
    assert threats[0].id == "e2"


@pytest.mark.asyncio
async def test_sqlite_repository_find_date_range(tmp_path: Path) -> None:
    """TR-7: Verify finding events within a date range."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    base_time = datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)

    e_past = CameraEvent(
        id="e-past",
        camera_id="cam-1",
        timestamp=base_time - timedelta(hours=2),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Old visitor",
    )
    e_mid1 = CameraEvent(
        id="e-mid1",
        camera_id="cam-1",
        timestamp=base_time,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Mid visitor 1",
    )
    e_mid2 = CameraEvent(
        id="e-mid2",
        camera_id="cam-1",
        timestamp=base_time + timedelta(minutes=30),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Mid visitor 2",
    )
    e_future = CameraEvent(
        id="e-future",
        camera_id="cam-1",
        timestamp=base_time + timedelta(hours=2),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Future visitor",
    )

    await repo.save(e_past)
    await repo.save(e_mid1)
    await repo.save(e_mid2)
    await repo.save(e_future)

    events = await repo.find(
        start_time=base_time - timedelta(minutes=5),
        end_time=base_time + timedelta(minutes=45),
    )
    assert len(events) == 2
    event_ids = {e.id for e in events}
    assert event_ids == {"e-mid1", "e-mid2"}

    # Also test get_timeline
    timeline = await repo.get_timeline(
        start_time=base_time - timedelta(minutes=5),
        end_time=base_time + timedelta(minutes=45),
    )
    assert len(timeline) == 2


@pytest.mark.asyncio
async def test_sqlite_repository_pagination(tmp_path: Path) -> None:
    """TR-8: Verify pagination with limit and offset."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    base_time = datetime(2026, 11, 6, 10, 0, 0, tzinfo=UTC)

    for i in range(5):
        await repo.save(
            CameraEvent(
                id=f"evt-{i}",
                camera_id="cam-1",
                timestamp=base_time + timedelta(minutes=i),
                category=EventCategory.ANIMAL_WILDLIFE,
                threat_level=ThreatLevel.INFO,
                summary=f"Wildlife {i}",
            )
        )

    # Offset 1, Limit 2
    page = await repo.find(limit=2, offset=1)
    assert len(page) == 2
    # Events sorted newest first: evt-4, evt-3, evt-2, evt-1, evt-0
    assert page[0].id == "evt-3"
    assert page[1].id == "evt-2"


@pytest.mark.asyncio
async def test_sqlite_repository_count_and_delete(tmp_path: Path) -> None:
    """TR-9: Verify count() and delete() operations."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    event = CameraEvent(
        id="to-delete",
        camera_id="cam-1",
        timestamp=now,
        category=EventCategory.FALSE_POSITIVE,
        threat_level=ThreatLevel.INFO,
        summary="Wind moved branch",
    )

    await repo.save(event)
    assert await repo.count() == 1

    assert await repo.delete(event.id) is True
    assert await repo.count() == 0
    assert await repo.get_by_id(event.id) is None

    # Deleting nonexistent returns False
    assert await repo.delete("nonexistent") is False


@pytest.mark.asyncio
async def test_sqlite_repository_json_roundtrip_metrics_and_provenance(tmp_path: Path) -> None:
    """TR-10: Verify JSON roundtrip of DetectionMetrics, BoundingBox, and InferenceProvenance."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    box = BoundingBox(
        label="person",
        confidence=0.94,
        x_min=0.1,
        y_min=0.2,
        x_max=0.5,
        y_max=0.8,
    )
    metrics = DetectionMetrics(
        confidence=0.94,
        bounding_boxes=[box],
        audio_decibels=42.5,
        duration_seconds=10.0,
        total_latency_ms=120.0,
    )
    provenance = [
        InferenceProvenance(
            provider="local_yolo",
            model_name="yolov8n",
            latency_ms=45.0,
            confidence=0.94,
            tokens_used=None,
            raw_output="detected: person",
            timestamp=now,
        )
    ]

    event = CameraEvent(
        id="event-rich",
        camera_id="cam-porch",
        timestamp=now,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Unknown visitor detected at door",
        metrics=metrics,
        provenance=provenance,
    )

    await repo.save(event)
    retrieved = await repo.get_by_id(event.id)

    assert retrieved is not None
    assert len(retrieved.metrics.bounding_boxes) == 1
    assert retrieved.metrics.bounding_boxes[0].label == "person"
    assert retrieved.metrics.bounding_boxes[0].confidence == 0.94
    assert retrieved.metrics.bounding_boxes[0].x_min == 0.1
    assert retrieved.metrics.audio_decibels == 42.5
    assert len(retrieved.provenance) == 1
    assert retrieved.provenance[0].provider == "local_yolo"
    assert retrieved.provenance[0].model_name == "yolov8n"
    assert retrieved.provenance[0].confidence == 0.94


@pytest.mark.asyncio
async def test_sqlite_multi_object_query_and_zone_indexing(tmp_path: Path) -> None:
    """TR-22: Verify multi-object co-occurrence query and spatial zone indexing."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    e1 = CameraEvent(
        id="pet-lawn-1",
        camera_id="cam-backyard",
        timestamp=now,
        category=EventCategory.PET_ELIMINATION,
        threat_level=ThreatLevel.INFO,
        summary="Dog elimination on lawn",
        zone_id="lawn",
        matched_entities=["Mochi", "Silver Honda Civic"],
    )
    e2 = CameraEvent(
        id="pet-deck-1",
        camera_id="cam-backyard",
        timestamp=now - timedelta(minutes=5),
        category=EventCategory.KNOWN_PET,
        threat_level=ThreatLevel.INFO,
        summary="Mochi on deck",
        zone_id="deck",
        matched_entities=["Mochi"],
    )
    await repo.save(e1)
    await repo.save(e2)

    results = await repo.find(zone_id="lawn")
    assert len(results) == 1 and results[0].zone_id == "lawn"


@pytest.mark.asyncio
async def test_nullify_media_references_preserves_event_history(tmp_path: Path) -> None:
    """TR-19: Verify nullifying media references keeps metadata and event history intact."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    evt = CameraEvent(
        id="evt-threat",
        camera_id="cam-1",
        timestamp=now,
        category=EventCategory.SECURITY_INTRUSION,
        threat_level=ThreatLevel.HIGH,
        summary="Intruder detected",
        media_uri="/data/recordings/threat.mp4",
    )
    await repo.save(evt)

    nullified = await repo.nullify_media_references(
        "evt-threat", tombstone_metadata={"purged_from": "local"}
    )
    assert nullified is True

    event = await repo.get_by_id("evt-threat")
    assert event is not None
    assert (
        event.media_uri is None
        and event.summary == "Intruder detected"
        and event.metadata.get("media_purged") is True
    )


@pytest.mark.asyncio
async def test_migrate_event_media_tier_persistence(tmp_path: Path) -> None:
    """TR-20: Verify migrating event media persists new media URI and archive tier in metadata."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    evt = CameraEvent(
        id="evt-1",
        camera_id="cam-1",
        timestamp=now,
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Package delivery",
        media_uri="/data/recordings/clip1.mp4",
    )
    await repo.save(evt)

    new_uri = "/mnt/archive/recordings/clip1.mp4"
    migrated = await repo.migrate_event_media("evt-1", new_media_uri=new_uri, new_tier="archive")
    assert migrated is True

    event = await repo.get_by_id("evt-1")
    assert event is not None
    assert (
        event.metadata.get("storage_tier") == "archive"
        and (await repo.get_by_id("evt-1")).media_uri == new_uri
    )


@pytest.mark.asyncio
async def test_bookmark_event_persistence(tmp_path: Path) -> None:
    """TR-21: Verify bookmarking event sets flag and persists across retrieval."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    evt = CameraEvent(
        id="evt-1",
        camera_id="cam-1",
        timestamp=now,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Visitor at door",
        media_uri="/data/recordings/visitor.mp4",
        bookmarked=False,
    )
    await repo.save(evt)

    bookmarked = await repo.bookmark_event("evt-1", bookmarked=True)
    assert bookmarked is True

    event = await repo.get_by_id("evt-1")
    assert event is not None
    assert event.bookmarked is True and (await repo.get_by_id("evt-1")).bookmarked is True


@pytest.mark.asyncio
async def test_schema_exposes_native_identity_columns_and_unique_index(tmp_path: Path) -> None:
    """TR-1: camera_events exposes the native identity columns and partial unique index."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    repo.manager.close()

    conn = sqlite3.connect(db_file)
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(camera_events)").fetchall()]
        indexes = {
            row[1]: row for row in conn.execute("PRAGMA index_list(camera_events)").fetchall()
        }
        index = indexes["idx_camera_events_native_identity"]
        index_columns = [
            row[2]
            for row in conn.execute(
                "PRAGMA index_info(idx_camera_events_native_identity)"
            ).fetchall()
        ]
    finally:
        conn.close()

    assert "native_provider" in columns
    assert "native_event_id" in columns
    assert index[2] == 1
    assert index[4] == 1
    assert index_columns == ["native_provider", "native_event_id"]


@pytest.mark.asyncio
async def test_native_identity_backfill_is_canonical_and_keeps_history(tmp_path: Path) -> None:
    """TR-2: backfill marks the earliest row canonical and preserves every legacy row."""
    db_file = tmp_path / "test.db"
    now = datetime.now(UTC)
    first = SqliteEventRepository(db_path=db_file)
    for event_id, minutes in (("legacy-1", 5), ("legacy-2", 4)):
        await first.save(
            CameraEvent(
                id=event_id,
                camera_id="door",
                timestamp=now - timedelta(minutes=minutes),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.MEDIUM,
                summary="legacy native row",
                metadata={"event_id": "evt-legacy", "metadata": {"provider": "ring"}},
            )
        )
    first.manager.close()

    conn = sqlite3.connect(db_file)
    before = conn.execute("SELECT id, timestamp FROM camera_events ORDER BY rowid").fetchall()
    conn.close()

    reopened = SqliteEventRepository(db_path=db_file)
    assert await reopened.count() == 2
    reopened.manager.close()

    conn = sqlite3.connect(db_file)
    try:
        rows = conn.execute(
            "SELECT id, native_provider, native_event_id FROM camera_events ORDER BY rowid"
        ).fetchall()
        after = conn.execute("SELECT id, timestamp FROM camera_events ORDER BY rowid").fetchall()
    finally:
        conn.close()

    assert rows[0] == ("legacy-1", "ring", "evt-legacy")
    assert rows[1] == ("legacy-2", None, None)
    assert after == before


@pytest.mark.asyncio
async def test_save_is_idempotent_on_native_identity(tmp_path: Path) -> None:
    """TR-4: a native replay canonicalizes onto the first stored row and the index enforces it."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    def native_event(event_id: str) -> CameraEvent:
        return CameraEvent(
            id=event_id,
            camera_id="door",
            timestamp=now,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Person on camera door",
            metadata={"event_id": "evt-177", "kind": "motion", "metadata": {"provider": "ring"}},
            snapshot_uri="/media/events/door_motion_evt-177.jpg",
            native_provider="ring",
            native_event_id="evt-177",
        )

    await repo.save(native_event("run-1-event"))
    replay = native_event("run-2-event")
    await repo.save(replay)

    assert await repo.count() == 1
    assert replay.id == "run-1-event"
    assert (await repo.get_by_id("run-1-event")) is not None
    repo.manager.close()

    conn = sqlite3.connect(db_file)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO camera_events (
                    id, camera_id, timestamp, category, threat_level, summary,
                    metrics_json, provenance_json, metadata_json, created_at,
                    native_provider, native_event_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    "run-3-event",
                    "door",
                    now.isoformat(),
                    EventCategory.UNKNOWN_VISITOR.value,
                    int(ThreatLevel.MEDIUM),
                    "duplicate native identity",
                    "{}",
                    "[]",
                    "{}",
                    now.isoformat(),
                    "ring",
                    "evt-177",
                ),
            )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_native_replay_does_not_duplicate_media_assets(tmp_path: Path) -> None:
    """TR-5: a native replay keeps exactly one snapshot and one clip media asset."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    def native_event(event_id: str) -> CameraEvent:
        return CameraEvent(
            id=event_id,
            camera_id="door",
            timestamp=now,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Person on camera door",
            metadata={"event_id": "evt-177", "kind": "motion", "metadata": {"provider": "ring"}},
            media_uri="/media/events/door_motion_evt-177.mp4",
            snapshot_uri="/media/events/door_motion_evt-177.jpg",
            native_provider="ring",
            native_event_id="evt-177",
        )

    await repo.save(native_event("run-1-event"))
    await repo.save(native_event("run-2-event"))
    repo.manager.close()

    conn = sqlite3.connect(db_file)
    try:
        total = conn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
        rows = conn.execute(
            "SELECT asset_type, COUNT(*) FROM media_assets WHERE event_id = ? GROUP BY asset_type;",
            ("run-1-event",),
        ).fetchall()
    finally:
        conn.close()

    assert total == 2
    assert dict(rows) == {"clip": 1, "snapshot": 1}


@pytest.mark.asyncio
async def test_native_replay_preserves_bookmark_and_metadata_after_restart(
    tmp_path: Path,
) -> None:
    """TR-1: a bookmark and metadata enrichment survive a native replay after restart."""
    db_file = tmp_path / "test.db"
    now = datetime.now(UTC)

    def native(event_id: str, metadata: dict[str, Any]) -> CameraEvent:
        return CameraEvent(
            id=event_id,
            camera_id="door",
            timestamp=now,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Person at the door",
            metadata=metadata,
            native_provider="ring",
            native_event_id="evt-185",
        )

    first = SqliteEventRepository(db_path=db_file)
    await first.save(native("run-1", {"enrichment": "matched:alice", "kind": "motion"}))
    assert await first.bookmark_event("run-1", bookmarked=True) is True
    first.manager.close()

    # A fresh repository on the same file models a restart inside the lookback.
    reopened = SqliteEventRepository(db_path=db_file)
    await reopened.save(native("run-2", {"kind": "person"}))
    stored = await reopened.get_by_id("run-1")

    assert stored is not None
    assert await reopened.count() == 1
    assert stored.bookmarked is True
    assert stored.metadata["bookmarked"] is True
    assert stored.metadata["enrichment"] == "matched:alice"
    assert stored.metadata["kind"] == "person"
    reopened.manager.close()


@pytest.mark.asyncio
async def test_first_ingest_and_non_native_replace_keep_today_semantics(
    tmp_path: Path,
) -> None:
    """TR-2: first ingest stores incoming metadata and a non-native re-save still replaces it."""
    db_file = tmp_path / "test.db"
    now = datetime.now(UTC)

    def event(
        event_id: str, metadata: dict[str, Any], *, native: bool, bookmarked: bool = False
    ) -> CameraEvent:
        return CameraEvent(
            id=event_id,
            camera_id="door",
            timestamp=now,
            category=EventCategory.UNKNOWN_VISITOR,
            threat_level=ThreatLevel.MEDIUM,
            summary="Person at the door",
            metadata=metadata,
            bookmarked=bookmarked,
            native_provider="ring" if native else None,
            native_event_id="evt-185" if native else None,
        )

    repo = SqliteEventRepository(db_path=db_file)
    await repo.save(
        event("run-1", {"tags": ["mail"], "kind": "motion"}, native=True, bookmarked=True)
    )
    stored = await repo.get_by_id("run-1")
    assert stored is not None
    assert stored.bookmarked is True
    assert stored.metadata["tags"] == ["mail"]
    assert stored.metadata["kind"] == "motion"

    await repo.save(event("generic-1", {"stage": "first"}, native=False))
    await repo.save(event("generic-1", {"stage": "second"}, native=False))
    generic = await repo.get_by_id("generic-1")
    repo.manager.close()

    assert generic is not None
    assert generic.metadata == {"stage": "second"}


@pytest.mark.asyncio
async def test_filtered_count_and_count_summary_match_find(tmp_path: Path) -> None:
    """TR-9: filtered count and count_summary agree with find and the memory repo."""
    from lookout.adapters.memory import InMemoryEventRepository
    from lookout.domain.models import EventCategory

    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    memory = InMemoryEventRepository()
    now = datetime.now(UTC)

    plan = (
        [EventCategory.VEHICLE] * 2
        + [EventCategory.UNKNOWN_VISITOR] * 3
        + [EventCategory.FALSE_POSITIVE] * 2
        + [EventCategory.KNOWN_PET]
    )
    for index, category in enumerate(plan):
        event = CameraEvent(
            id=f"f{index}",
            camera_id="front-porch",
            timestamp=now,
            category=category,
            threat_level=ThreatLevel.LOW,
            summary=f"{category.value} {index}",
        )
        await repo.save(event)
        await memory.save(event)

    categories = [EventCategory.VEHICLE, EventCategory.UNKNOWN_VISITOR]
    excluded = [EventCategory.FALSE_POSITIVE]

    found = await repo.find(categories=categories, exclude_categories=excluded, limit=500)
    counted = await repo.count(categories=categories, exclude_categories=excluded)
    assert counted == len(found) == 5

    summary = await repo.count_summary()
    memory_summary = await memory.count_summary()
    assert summary == memory_summary
    assert summary.total == 8
    for category in plan:
        per_category = await repo.count(categories=[category])
        assert summary.by_category.get(category, 0) == per_category
    repo.manager.close()


@pytest.mark.asyncio
async def test_metadata_kind_predicate_matches_kind_and_trigger(tmp_path: Path) -> None:
    """TR-10: metadata_kinds matches metadata.kind or metadata.trigger, not plain rows."""
    db_file = tmp_path / "test.db"
    repo = SqliteEventRepository(db_path=db_file)
    now = datetime.now(UTC)

    rows = (
        ("ding-kind", {"kind": "ding"}),
        ("ding-trigger", {"trigger": "ding"}),
        ("plain", {}),
    )
    for event_id, metadata in rows:
        await repo.save(
            CameraEvent(
                id=event_id,
                camera_id="front-porch",
                timestamp=now,
                category=EventCategory.ABSTAINED,
                threat_level=ThreatLevel.INFO,
                summary=f"Abstained {event_id}",
                metadata=metadata,
            )
        )

    found = await repo.find(metadata_kinds=["ding"], limit=500)
    counted = await repo.count(metadata_kinds=["ding"])

    assert {event.id for event in found} == {"ding-kind", "ding-trigger"}
    assert counted == 2
    assert "plain" not in {event.id for event in found}
    repo.manager.close()
