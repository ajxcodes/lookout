"""In-memory event repository implementation."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from lookout.domain.event_filters import EventCountSummary
from lookout.domain.histogram import EventHistogram, build_histogram
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.pagination import EventCursor
from lookout.domain.replay_merge import merge_replay_state
from lookout.domain.storage import CameraMediaReference
from lookout.domain.story_corrections import (
    StoryCorrectionConflict,
    StoryCorrectionCount,
    StoryCorrectionRecord,
    summarize_correction_counts,
)
from lookout.ports.egress import EventRepositoryPort, StoryCorrectionPort


def _as_utc(value: datetime) -> datetime:
    """Return a datetime as an aware UTC instant."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _metadata_matches(event: CameraEvent, metadata_kinds: Sequence[str]) -> bool:
    """Return True when metadata.kind or metadata.trigger is one of the kinds."""
    kinds = {str(kind).lower() for kind in metadata_kinds}
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    kind = str(metadata.get("kind", "")).lower()
    trigger = str(metadata.get("trigger", "")).lower()
    return kind in kinds or trigger in kinds


class InMemoryEventRepository(EventRepositoryPort, StoryCorrectionPort):
    """In-memory dictionary-backed event repository for testing."""

    def __init__(self) -> None:
        self._events: dict[str, CameraEvent] = {}
        self._story_corrections: dict[str, StoryCorrectionRecord] = {}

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

    async def list_camera_media_references(self, camera_id: str) -> list[CameraMediaReference]:
        """Return this camera's media/snapshot references in timestamp order."""
        rows = [
            event
            for event in self._events.values()
            if event.camera_id == camera_id
            and (event.media_uri is not None or event.snapshot_uri is not None)
        ]
        rows.sort(key=lambda event: event.timestamp)
        return [
            CameraMediaReference(
                media_uri=event.media_uri,
                snapshot_uri=event.snapshot_uri,
                at=event.timestamp,
            )
            for event in rows
        ]

    def _corrected_event_ids(self) -> set[str]:
        """Return the event IDs carrying at least one operator correction."""
        return {record.event_id for record in self._story_corrections.values()}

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
        corrected_only: bool = False,
    ) -> bool:
        """Shared matcher so ``find`` and ``count`` cannot drift."""
        if corrected_only and event.id not in self._corrected_event_ids():
            return False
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
        corrected_only: bool = False,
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
                corrected_only=corrected_only,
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
        corrected_only: bool = False,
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
                corrected_only=corrected_only,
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
        corrected_only: bool = False,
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
                corrected_only=corrected_only,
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
        corrected_only: bool = False,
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
                corrected_only=corrected_only,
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
        corrected_only: bool = False,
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
                corrected_only=corrected_only,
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

    # StoryCorrectionPort implementation
    async def save_story_correction(self, record: StoryCorrectionRecord) -> None:
        """Persist one correction; a duplicate false mark raises a conflict."""
        if record.kind == "false":
            for stored in self._story_corrections.values():
                if (
                    stored.kind == "false"
                    and stored.event_id == record.event_id
                    and stored.action == record.action
                    and stored.track_id == record.track_id
                    and _as_utc(stored.at) == _as_utc(record.at)
                ):
                    raise StoryCorrectionConflict("That action is already marked false")
        self._story_corrections[record.id] = record

    async def get_story_correction(self, correction_id: str) -> StoryCorrectionRecord | None:
        """Retrieve one correction by ID."""
        return self._story_corrections.get(correction_id)

    async def list_story_corrections(
        self,
        *,
        event_id: str | None = None,
        event_ids: Sequence[str] | None = None,
        camera_id: str | None = None,
        action: str | None = None,
        kind: str | None = None,
        limit: int | None = 100,
        offset: int = 0,
    ) -> list[StoryCorrectionRecord]:
        """Return matching corrections oldest first."""
        wanted_ids = set(event_ids) if event_ids is not None else None
        records = [
            record
            for record in self._story_corrections.values()
            if (event_id is None or record.event_id == event_id)
            and (wanted_ids is None or record.event_id in wanted_ids)
            and (camera_id is None or record.camera_id == camera_id)
            and (action is None or record.action == action)
            and (kind is None or record.kind == kind)
        ]
        records.sort(key=lambda record: (_as_utc(record.created_at), record.id))
        if limit is not None:
            return records[offset : offset + limit]
        return records[offset:]

    async def count_story_corrections(
        self,
        *,
        event_id: str | None = None,
        camera_id: str | None = None,
        action: str | None = None,
        kind: str | None = None,
    ) -> int:
        """Return the total number of corrections matching the same filters."""
        return sum(
            1
            for record in self._story_corrections.values()
            if (event_id is None or record.event_id == event_id)
            and (camera_id is None or record.camera_id == camera_id)
            and (action is None or record.action == action)
            and (kind is None or record.kind == kind)
        )

    async def delete_story_correction(self, correction_id: str) -> bool:
        """Delete a correction (undo); returns False when it never existed."""
        return self._story_corrections.pop(correction_id, None) is not None

    async def story_correction_counts(
        self,
        *,
        camera_id: str | None = None,
        action: str | None = None,
    ) -> list[StoryCorrectionCount]:
        """Aggregate false/missed counts per ``(camera_id, action)``."""
        records = [
            record
            for record in self._story_corrections.values()
            if (camera_id is None or record.camera_id == camera_id)
            and (action is None or record.action == action)
        ]
        return summarize_correction_counts(records)

    async def migrate_event_media(
        self,
        event_id: str,
        new_media_uri: str | None,
        new_snapshot_uri: str | None = None,
        new_gif_uri: str | None = None,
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
        if new_gif_uri is not None:
            event.gif_url = new_gif_uri
            if not isinstance(event.metadata, dict):
                event.metadata = {}
            event.metadata["gif_uri"] = new_gif_uri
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
        event.gif_url = None
        if not isinstance(event.metadata, dict):
            event.metadata = {}
        event.metadata["media_purged"] = True
        event.metadata.pop("gif_uri", None)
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
            gif_uri = None
            if isinstance(event.metadata, dict):
                gif_uri = event.metadata.get("gif_uri")
            if not event.media_uri and not event.snapshot_uri and not event.gif_url and not gif_uri:
                continue
            if preserve_bookmarked and (event.bookmarked or event.metadata.get("bookmarked")):
                continue
            event_tier = (event.metadata or {}).get("storage_tier", "local")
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
