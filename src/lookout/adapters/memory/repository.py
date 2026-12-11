"""In-memory event repository implementation."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from lookout.domain.event_filters import EventCountSummary
from lookout.domain.histogram import EventHistogram, build_histogram
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.pagination import EventCursor
from lookout.domain.replay_merge import merge_replay_state
from lookout.ports.egress import EventRepositoryPort


def _metadata_matches(event: CameraEvent, metadata_kinds: Sequence[str]) -> bool:
    """Return True when metadata.kind or metadata.trigger is one of the kinds."""
    kinds = {str(kind).lower() for kind in metadata_kinds}
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    kind = str(metadata.get("kind", "")).lower()
    trigger = str(metadata.get("trigger", "")).lower()
    return kind in kinds or trigger in kinds


class InMemoryEventRepository(EventRepositoryPort):
    """In-memory dictionary-backed event repository for testing."""

    def __init__(self) -> None:
        self._events: dict[str, CameraEvent] = {}

    async def save(self, event: CameraEvent) -> None:
        """Persist event in memory dictionary, canonicalizing native replays."""
        if event.native_provider and event.native_event_id:
            for existing in self._events.values():
                if (
                    existing.native_provider == event.native_provider
                    and existing.native_event_id == event.native_event_id
                ):
                    event.id = existing.id
                    event.metadata, event.bookmarked = merge_replay_state(
                        existing.metadata,
                        bool(existing.bookmarked or existing.metadata.get("bookmarked", False)),
                        event.metadata,
                        bool(event.bookmarked or event.metadata.get("bookmarked", False)),
                    )
                    break
        self._events[event.id] = event

    async def get_by_id(self, event_id: str) -> CameraEvent | None:
        """Retrieve event by ID if present."""
        return self._events.get(event_id)

    def _matches(
        self,
        event: CameraEvent,
        *,
        camera_id: str | None = None,
        camera_ids: Sequence[str] | None = None,
        category: EventCategory | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        metadata_kinds: Sequence[str] | None = None,
    ) -> bool:
        """Shared matcher so ``find`` and ``count`` cannot drift."""
        if camera_id is not None and event.camera_id != camera_id:
            return False
        if camera_ids and event.camera_id not in camera_ids:
            return False
        if category is not None and event.category != category:
            return False
        if categories and event.category not in categories:
            return False
        if exclude_categories and event.category in exclude_categories:
            return False
        if min_threat is not None and event.threat_level < min_threat:
            return False
        if metadata_kinds and not _metadata_matches(event, metadata_kinds):
            return False
        if start_time is not None and event.timestamp < start_time:
            return False
        if end_time is not None and event.timestamp > end_time:
            return False
        if zone_id is not None and event.zone_id != zone_id:
            return False
        if entity is not None:
            e_lower = entity.lower()
            matched = [m.lower() for m in event.matched_entities]
            if (
                e_lower not in matched
                and (event.resident_id or "").lower() != e_lower
                and (event.pet_id or "").lower() != e_lower
                and (event.vehicle_id or "").lower() != e_lower
            ):
                return False
        if query is not None:
            q = query.lower()
            tags_str = ""
            raw_tags = event.metadata.get("tags")
            if isinstance(raw_tags, list):
                tags_str = " ".join(str(t) for t in raw_tags).lower()
            elif isinstance(raw_tags, str):
                tags_str = raw_tags.lower()
            matched_str = " ".join(m.lower() for m in event.matched_entities)
            if (
                q not in event.summary.lower()
                and q not in event.category.value.lower()
                and q not in tags_str
                and q not in matched_str
            ):
                return False
        return True

    async def find(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
        cursor: EventCursor | None = None,
    ) -> list[CameraEvent]:
        """Find matching events with filtering and pagination."""
        results = [
            event
            for event in self._events.values()
            if self._matches(
                event,
                camera_id=camera_id,
                camera_ids=camera_ids,
                category=category,
                categories=categories,
                exclude_categories=exclude_categories,
                min_threat=min_threat,
                start_time=start_time,
                end_time=end_time,
                query=query,
                zone_id=zone_id,
                entity=entity,
                metadata_kinds=metadata_kinds,
            )
        ]

        # Total order: newest first, id descending to break timestamp ties, so
        # equal timestamps can neither shift page membership nor duplicate a row.
        results.sort(key=lambda e: (e.timestamp, e.id), reverse=True)
        if cursor is not None:
            results = [
                event
                for event in results
                if event.timestamp < cursor.timestamp
                or (event.timestamp == cursor.timestamp and event.id < cursor.event_id)
            ]
        return results[offset : offset + limit]

    async def count(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
    ) -> int:
        """Return the number of stored events matching the supplied filters."""
        return sum(
            1
            for event in self._events.values()
            if self._matches(
                event,
                camera_id=camera_id,
                camera_ids=camera_ids,
                category=category,
                categories=categories,
                exclude_categories=exclude_categories,
                min_threat=min_threat,
                start_time=start_time,
                end_time=end_time,
                query=query,
                zone_id=zone_id,
                entity=entity,
                metadata_kinds=metadata_kinds,
            )
        )

    async def count_by_camera(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
    ) -> dict[str, int]:
        """Return ``camera_id -> count`` for the same predicate as ``find``/``count``."""
        counts: dict[str, int] = {}
        for event in self._events.values():
            if not self._matches(
                event,
                camera_id=camera_id,
                camera_ids=camera_ids,
                category=category,
                categories=categories,
                exclude_categories=exclude_categories,
                min_threat=min_threat,
                start_time=start_time,
                end_time=end_time,
                query=query,
                zone_id=zone_id,
                entity=entity,
                metadata_kinds=metadata_kinds,
            ):
                continue
            counts[event.camera_id] = counts.get(event.camera_id, 0) + 1
        return counts

    async def histogram(
        self,
        *,
        start_time: datetime,
        end_time: datetime,
        bucket_count: int = 48,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
    ) -> EventHistogram:
        """Bucket the matched window's timestamps through the shared helper."""
        timestamps = [
            event.timestamp
            for event in self._events.values()
            if self._matches(
                event,
                camera_id=camera_id,
                camera_ids=camera_ids,
                category=category,
                categories=categories,
                exclude_categories=exclude_categories,
                min_threat=min_threat,
                start_time=start_time,
                end_time=end_time,
                query=query,
                zone_id=zone_id,
                entity=entity,
                metadata_kinds=metadata_kinds,
            )
        ]
        return build_histogram(timestamps, start_time, end_time, bucket_count)

    async def count_summary(
        self,
        camera_id: str | None = None,
        camera_ids: Sequence[str] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        min_threat: ThreatLevel | None = None,
    ) -> EventCountSummary:
        """Tally the same scope matcher into the per-chip counts contract."""
        by_category: dict[EventCategory, int] = {}
        total = 0
        doorbell = 0
        threat_medium_or_higher = 0
        for event in self._events.values():
            if not self._matches(
                event,
                camera_id=camera_id,
                camera_ids=camera_ids,
                start_time=start_time,
                end_time=end_time,
                query=query,
                zone_id=zone_id,
                entity=entity,
                min_threat=min_threat,
            ):
                continue
            total += 1
            by_category[event.category] = by_category.get(event.category, 0) + 1
            if event.category == EventCategory.FALSE_POSITIVE:
                continue
            if event.threat_level >= ThreatLevel.MEDIUM:
                threat_medium_or_higher += 1
            if _metadata_matches(event, ("ding",)):
                doorbell += 1
        return EventCountSummary(
            total=total,
            by_category=by_category,
            doorbell=doorbell,
            threat_medium_or_higher=threat_medium_or_higher,
        )

    async def delete(self, event_id: str) -> bool:
        """Delete event by ID; returns True if deleted, False if not found."""
        if event_id in self._events:
            del self._events[event_id]
            return True
        return False

    async def migrate_event_media(
        self,
        event_id: str,
        new_media_uri: str | None,
        new_snapshot_uri: str | None = None,
        new_tier: str = "archive",
    ) -> bool:
        """Update media URIs and storage tier for in-memory event."""
        event = self._events.get(event_id)
        if not event:
            return False
        if new_media_uri is not None:
            event.media_uri = new_media_uri
        if new_snapshot_uri is not None:
            event.snapshot_uri = new_snapshot_uri
        event.metadata["storage_tier"] = new_tier
        return True

    async def nullify_media_references(
        self,
        event_id: str,
        tombstone_metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Nullify media references and mark as purged."""
        event = self._events.get(event_id)
        if not event:
            return False
        event.media_uri = None
        event.snapshot_uri = None
        event.metadata["media_purged"] = True
        if tombstone_metadata:
            event.metadata.update(tombstone_metadata)
        return True

    async def bookmark_event(self, event_id: str, bookmarked: bool = True) -> bool:
        """Toggle bookmark status on in-memory event."""
        event = self._events.get(event_id)
        if not event:
            return False
        event.bookmarked = bookmarked
        event.metadata["bookmarked"] = bookmarked
        return True

    async def get_eviction_candidates(
        self,
        limit: int = 100,
        preserve_bookmarked: bool = True,
        retention_mode: str = "fifo_oldest_first",
        tier: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve candidates for eviction from in-memory events."""
        candidates: list[CameraEvent] = []
        for event in self._events.values():
            if not event.media_uri and not event.snapshot_uri:
                continue
            if preserve_bookmarked and (event.bookmarked or event.metadata.get("bookmarked")):
                continue
            event_tier = event.metadata.get("storage_tier", "local")
            if tier == "archive" and event_tier != "archive":
                continue
            if tier == "local" and event_tier == "archive":
                continue
            candidates.append(event)

        if retention_mode == "events_priority":
            candidates.sort(key=lambda e: (e.threat_level, e.timestamp))
        else:
            candidates.sort(key=lambda e: e.timestamp)

        selected = candidates[:limit]
        return [
            {
                "id": e.id,
                "media_uri": e.media_uri,
                "snapshot_uri": e.snapshot_uri,
                "event": e,
                "metadata": e.metadata,
            }
            for e in selected
        ]
