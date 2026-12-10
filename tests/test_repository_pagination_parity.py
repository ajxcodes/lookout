"""Memory/SQLite cursor-order parity for equal timestamps (issue #197)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.pagination import EventCursor

SHARED_TIMESTAMP = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)


async def _seed(repository: InMemoryEventRepository | SqliteEventRepository) -> None:
    for index in range(40):
        await repository.save(
            CameraEvent(
                id=f"evt-{index:02d}",
                camera_id="cam-1",
                timestamp=SHARED_TIMESTAMP,
                category=EventCategory.VEHICLE,
                threat_level=ThreatLevel.LOW,
                summary=f"Equal timestamp {index}",
            )
        )


async def _page_ids(
    repository: InMemoryEventRepository | SqliteEventRepository, limit: int = 7
) -> list[str]:
    ids: list[str] = []
    cursor: EventCursor | None = None
    while True:
        page = await repository.find(limit=limit, cursor=cursor)
        ids.extend(event.id for event in page)
        if len(page) < limit:
            return ids
        last = page[-1]
        cursor = EventCursor(timestamp=last.timestamp, event_id=last.id)


@pytest.mark.asyncio
async def test_memory_and_sqlite_share_cursor_order_for_equal_timestamps(
    tmp_path: Path,
) -> None:
    memory = InMemoryEventRepository()
    sqlite = SqliteEventRepository(db_path=tmp_path / "lookout.db")
    try:
        await _seed(memory)
        await _seed(sqlite)

        memory_ids = await _page_ids(memory)
        sqlite_ids = await _page_ids(sqlite)

        assert memory_ids == sqlite_ids
        assert len(memory_ids) == 40
        assert len(set(memory_ids)) == 40
    finally:
        await sqlite.aclose()
