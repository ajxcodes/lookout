"""SQLite event repository implementing EventRepositoryPort and ViewerApiPort."""

import json
import logging
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.connection import SqliteConnectionManager
from lookout.domain.event_filters import EventCountSummary
from lookout.domain.histogram import EventHistogram, build_histogram
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.pagination import EventCursor
from lookout.domain.replay_merge import merge_replay_state
from lookout.domain.storage import CameraMediaReference
from lookout.domain.story_corrections import (
    StoryCorrectionConflict,
    StoryCorrectionCount,
    StoryCorrectionRecord,
)
from lookout.media_paths import media_file_size
from lookout.ports.egress import EventRepositoryPort, StoryCorrectionPort
from lookout.ports.ingress import ViewerApiPort

logger = logging.getLogger(__name__)

#: SQL predicate matching the doorbell ``ding`` metadata flag. ``json_extract``
#: is already used by the schema's FTS triggers, and ``json_valid`` guards
#: malformed rows.
_DING_PREDICATE = (
    "(json_valid(c.metadata_json) AND ("
    "lower(json_extract(c.metadata_json, '$.kind')) = 'ding'"
    " OR "
    "lower(json_extract(c.metadata_json, '$.trigger')) = 'ding'"
    "))"
)


def _in_clause(
    column: str, values: Sequence[str], *, negate: bool = False
) -> tuple[str, list[str]]:
    """Build an ``IN`` (or ``NOT IN``) clause and its placeholder values."""
    placeholders = ", ".join("?" for _ in values)
    operator = "NOT IN" if negate else "IN"
    return f"{column} {operator} ({placeholders})", list(values)


def _build_event_query(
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
    cursor: EventCursor | None = None,
    corrected_only: bool = False,
) -> tuple[str, list[str], list[Any]] | None:
    """Build the shared from-clause/conditions/params for event queries.

    Returns ``None`` when a full-text query sanitizes to no searchable tokens,
    which callers translate to "no matching rows" without touching SQLite.
    """
    conditions: list[str] = []
    params: list[Any] = []

    sanitized_query: str | None = None
    if query is not None:
        sanitized_query = _sanitize_fts_query(query)
        if not sanitized_query:
            return None

    if sanitized_query is not None:
        from_clause = "FROM camera_events c JOIN camera_events_fts fts ON c.id = fts.event_id"
        conditions.append("camera_events_fts MATCH ?")
        params.append(sanitized_query)
    else:
        from_clause = "FROM camera_events c"

    if camera_id is not None:
        conditions.append("c.camera_id = ?")
        params.append(camera_id)
    if camera_ids:
        clause, values = _in_clause("c.camera_id", camera_ids)
        conditions.append(clause)
        params.extend(values)
    if category is not None:
        conditions.append("c.category = ?")
        params.append(category.value)
    if categories:
        clause, values = _in_clause("c.category", [candidate.value for candidate in categories])
        conditions.append(clause)
        params.extend(values)
    if exclude_categories:
        clause, values = _in_clause(
            "c.category",
            [candidate.value for candidate in exclude_categories],
            negate=True,
        )
        conditions.append(clause)
        params.extend(values)
    if min_threat is not None:
        conditions.append("c.threat_level >= ?")
        params.append(int(min_threat))
    if metadata_kinds:
        kinds = [str(kind).lower() for kind in metadata_kinds]
        placeholders = ", ".join("?" for _ in kinds)
        conditions.append(
            "(json_valid(c.metadata_json) AND ("
            f"lower(json_extract(c.metadata_json, '$.kind')) IN ({placeholders})"
            " OR "
            f"lower(json_extract(c.metadata_json, '$.trigger')) IN ({placeholders})"
            "))"
        )
        params.extend(kinds)
        params.extend(kinds)
    if start_time is not None:
        conditions.append("c.timestamp >= ?")
        params.append(start_time.isoformat())
    if end_time is not None:
        conditions.append("c.timestamp <= ?")
        params.append(end_time.isoformat())
    if zone_id is not None:
        conditions.append("c.zone_id = ?")
        params.append(zone_id)
    if entity is not None:
        conditions.append(
            "(c.resident_id = ? OR c.pet_id = ? OR c.vehicle_id = ?"
            " OR c.matched_entities_json LIKE ?)"
        )
        params.extend([entity, entity, entity, f"%{entity}%"])
    if cursor is not None:
        conditions.append("(c.timestamp < ? OR (c.timestamp = ? AND c.id < ?))")
        cursor_timestamp = cursor.timestamp.isoformat()
        params.extend([cursor_timestamp, cursor_timestamp, cursor.event_id])
    if corrected_only:
        conditions.append("EXISTS (SELECT 1 FROM story_corrections sc WHERE sc.event_id = c.id)")

    return from_clause, conditions, params


def _sanitize_fts_query(raw_query: str) -> str:
    """Sanitize raw user query into safe FTS5 query tokens with prefix and boolean support."""
    cleaned = re.sub(r"\b(has|resident|vehicle|zone):", "", raw_query)
    raw_tokens = re.findall(r"[\w*]+", cleaned)
    if not raw_tokens:
        return ""

    tokens: list[str] = []
    for t in raw_tokens:
        if t in ("OR", "AND", "NOT"):
            if tokens and tokens[-1] not in ("OR", "AND", "NOT"):
                tokens.append(t)
        else:
            clean = t.strip("*")
            if clean:
                tokens.append(f'"{clean}"*')

    while tokens and tokens[-1] in ("OR", "AND", "NOT"):
        tokens.pop()

    return " ".join(tokens)


def _serialize_metrics(metrics: DetectionMetrics) -> str:
    """Serialize DetectionMetrics to JSON string."""
    return json.dumps(
        {
            "confidence": metrics.confidence,
            "bounding_boxes": [
                {
                    "label": b.label,
                    "confidence": b.confidence,
                    "x_min": b.x_min,
                    "y_min": b.y_min,
                    "x_max": b.x_max,
                    "y_max": b.y_max,
                    "entity_id": b.entity_id,
                    "entity_name": b.entity_name,
                }
                for b in metrics.bounding_boxes
            ],
            "audio_decibels": metrics.audio_decibels,
            "duration_seconds": metrics.duration_seconds,
            "total_latency_ms": metrics.total_latency_ms,
            "tracked_entities": metrics.tracked_entities,
            "posture_telemetry": metrics.posture_telemetry,
            "zone_id": metrics.zone_id,
        }
    )


def _deserialize_metrics(raw_json: str) -> DetectionMetrics:
    """Deserialize DetectionMetrics from JSON string."""
    data = json.loads(raw_json)
    bounding_boxes = [
        BoundingBox(
            label=bb["label"],
            confidence=float(bb["confidence"]),
            x_min=float(bb["x_min"]),
            y_min=float(bb["y_min"]),
            x_max=float(bb["x_max"]),
            y_max=float(bb["y_max"]),
            entity_id=bb.get("entity_id"),
            entity_name=bb.get("entity_name"),
        )
        for bb in data.get("bounding_boxes", [])
    ]
    return DetectionMetrics(
        confidence=float(data.get("confidence", 0.0)),
        bounding_boxes=bounding_boxes,
        audio_decibels=data.get("audio_decibels"),
        duration_seconds=float(data.get("duration_seconds", 0.0)),
        total_latency_ms=float(data.get("total_latency_ms", 0.0)),
        tracked_entities=data.get("tracked_entities", []),
        posture_telemetry=data.get("posture_telemetry"),
        zone_id=data.get("zone_id"),
    )


def _serialize_provenance(provenance_list: list[InferenceProvenance]) -> str:
    """Serialize list of InferenceProvenance to JSON string."""
    return json.dumps(
        [
            {
                "provider": p.provider,
                "model_name": p.model_name,
                "latency_ms": p.latency_ms,
                "confidence": p.confidence,
                "tokens_used": p.tokens_used,
                "raw_output": p.raw_output,
                "summary": p.summary,
                "timestamp": p.timestamp.isoformat(),
            }
            for p in provenance_list
        ]
    )


def _deserialize_provenance(raw_json: str) -> list[InferenceProvenance]:
    """Deserialize list of InferenceProvenance from JSON string."""
    data = json.loads(raw_json)
    result: list[InferenceProvenance] = []
    for p in data:
        ts = datetime.fromisoformat(p["timestamp"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        result.append(
            InferenceProvenance(
                provider=p["provider"],
                model_name=p["model_name"],
                latency_ms=float(p["latency_ms"]),
                confidence=float(p["confidence"]),
                tokens_used=p.get("tokens_used"),
                raw_output=p.get("raw_output"),
                summary=p.get("summary"),
                timestamp=ts,
            )
        )
    return result


def _row_to_event(row: sqlite3.Row) -> CameraEvent:
    """Convert database row to CameraEvent domain model."""
    ts = datetime.fromisoformat(row["timestamp"])
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    keys = row.keys()
    zone_id = row["zone_id"] if "zone_id" in keys else None
    vehicle_id = row["vehicle_id"] if "vehicle_id" in keys else None
    matched_entities = (
        json.loads(row["matched_entities_json"])
        if "matched_entities_json" in keys and row["matched_entities_json"]
        else []
    )
    metadata = (
        json.loads(row["metadata_json"]) if "metadata_json" in keys and row["metadata_json"] else {}
    )
    is_bookmarked = bool(
        (row["bookmarked"] if "bookmarked" in keys and row["bookmarked"] is not None else False)
        or metadata.get("bookmarked", False)
    )
    if is_bookmarked:
        metadata["bookmarked"] = True
    native_provider = row["native_provider"] if "native_provider" in keys else None
    native_event_id = row["native_event_id"] if "native_event_id" in keys else None

    raw_category = row["category"]
    try:
        category = EventCategory(raw_category)
    except ValueError:
        # A newer writer may persist a category this build does not know yet;
        # degrade to ABSTAINED instead of failing the whole query.
        logger.warning("Unknown stored event category %r; using ABSTAINED", raw_category)
        category = EventCategory.ABSTAINED

    gif_uri = metadata.get("gif_uri")
    gif_url = gif_uri if isinstance(gif_uri, str) and gif_uri else None

    return CameraEvent(
        id=row["id"],
        camera_id=row["camera_id"],
        timestamp=ts,
        category=category,
        threat_level=ThreatLevel(row["threat_level"]),
        summary=row["summary"],
        metrics=_deserialize_metrics(row["metrics_json"]),
        provenance=_deserialize_provenance(row["provenance_json"]),
        resident_id=row["resident_id"],
        pet_id=row["pet_id"],
        media_uri=row["media_uri"],
        snapshot_uri=row["snapshot_uri"],
        gif_url=gif_url,
        metadata=metadata,
        zone_id=zone_id,
        vehicle_id=vehicle_id,
        matched_entities=matched_entities,
        bookmarked=is_bookmarked,
        native_provider=native_provider,
        native_event_id=native_event_id,
    )


def _query_story_corrections(
    conn: sqlite3.Connection,
    conditions: Sequence[str],
    params: Sequence[Any],
    *,
    limit: int | None = 100,
    offset: int = 0,
) -> list[StoryCorrectionRecord]:
    """Run one ordered correction query with optional paging."""
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"SELECT * FROM story_corrections {where_clause} ORDER BY created_at ASC, id ASC"
    query_params: list[Any] = list(params)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        query_params.extend([max(0, int(limit)), max(0, int(offset))])
    cursor = conn.cursor()
    cursor.execute(sql, query_params)
    return [_row_to_story_correction(row) for row in cursor.fetchall()]


def _row_to_story_correction(row: sqlite3.Row) -> StoryCorrectionRecord:
    """Convert a ``story_corrections`` row into its frozen domain record."""
    return StoryCorrectionRecord.from_dict(dict(row))


class SqliteEventRepository(EventRepositoryPort, StoryCorrectionPort, ViewerApiPort):
    """SQLite-backed event repository supporting FTS5 search, WAL mode, and flexible queries."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        wal_mode: bool = True,
        busy_timeout_ms: int = 5000,
        connection_manager: SqliteConnectionManager | None = None,
        media_base_path: str | Path | None = None,
    ) -> None:
        self._manager = connection_manager or SqliteConnectionManager(
            db_path=db_path,
            wal_mode=wal_mode,
            busy_timeout_ms=busy_timeout_ms,
        )
        self._media_base_path: Path | None = (
            Path(media_base_path) if media_base_path is not None else None
        )

    @property
    def manager(self) -> SqliteConnectionManager:
        """Return the underlying connection manager."""
        return self._manager

    @property
    def media_base_path(self) -> Path | None:
        """Return the storage root used to resolve relative media URIs."""
        return self._media_base_path

    def set_media_base_path(self, base_path: str | Path | None) -> None:
        """Attach or clear the storage root used to size media files."""
        self._media_base_path = Path(base_path) if base_path is not None else None

    async def save(self, event: CameraEvent) -> None:
        """Persist a camera event and synchronize related media assets."""

        def _write(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            is_bm = bool(event.bookmarked or event.metadata.get("bookmarked", False))
            if is_bm:
                event.bookmarked = True
                event.metadata["bookmarked"] = True

            if event.native_provider and event.native_event_id:
                cursor.execute(
                    "SELECT * FROM camera_events "
                    "WHERE native_provider = ? AND native_event_id = ? LIMIT 1;",
                    (event.native_provider, event.native_event_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    stored = _row_to_event(existing)
                    event.id = str(stored.id)
                    event.metadata, is_bm = merge_replay_state(
                        stored.metadata, stored.bookmarked, event.metadata, is_bm
                    )
                    event.bookmarked = is_bm

            gif_uri = event.gif_url or event.metadata.get("gif_uri")
            if isinstance(gif_uri, str) and gif_uri:
                event.gif_url = gif_uri
                event.metadata["gif_uri"] = gif_uri
            else:
                gif_uri = None

            cursor.execute(
                """
                INSERT INTO camera_events (
                    id, camera_id, timestamp, category, threat_level, summary,
                    metrics_json, provenance_json, resident_id, pet_id,
                    media_uri, snapshot_uri, metadata_json, zone_id, vehicle_id,
                    matched_entities_json, created_at, bookmarked,
                    native_provider, native_event_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    camera_id = excluded.camera_id,
                    timestamp = excluded.timestamp,
                    category = excluded.category,
                    threat_level = excluded.threat_level,
                    summary = excluded.summary,
                    metrics_json = excluded.metrics_json,
                    provenance_json = excluded.provenance_json,
                    resident_id = excluded.resident_id,
                    pet_id = excluded.pet_id,
                    media_uri = COALESCE(excluded.media_uri, camera_events.media_uri),
                    snapshot_uri = COALESCE(excluded.snapshot_uri, camera_events.snapshot_uri),
                    metadata_json = excluded.metadata_json,
                    zone_id = excluded.zone_id,
                    vehicle_id = excluded.vehicle_id,
                    matched_entities_json = excluded.matched_entities_json,
                    bookmarked = excluded.bookmarked;
                """,
                (
                    event.id,
                    event.camera_id,
                    event.timestamp.isoformat(),
                    event.category.value,
                    int(event.threat_level),
                    event.summary,
                    _serialize_metrics(event.metrics),
                    _serialize_provenance(event.provenance),
                    event.resident_id,
                    event.pet_id,
                    event.media_uri,
                    event.snapshot_uri,
                    json.dumps(event.metadata),
                    event.zone_id,
                    event.vehicle_id,
                    json.dumps(event.matched_entities),
                    datetime.now(UTC).isoformat(),
                    1 if is_bm else 0,
                    event.native_provider,
                    event.native_event_id,
                ),
            )

            # Record media asset rows (clip, snapshot, gif) keyed deterministically.
            retention_days = 30 if event.threat_level >= ThreatLevel.HIGH else 7
            expires_at = (event.timestamp + timedelta(days=retention_days)).isoformat()

            def _upsert_asset(asset_id: str, asset_type: str, uri: str) -> None:
                size = media_file_size(uri, self._media_base_path)
                cursor.execute(
                    """
                    INSERT INTO media_assets (
                        id, event_id, asset_type, file_path, file_size_bytes, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        event_id = excluded.event_id,
                        asset_type = excluded.asset_type,
                        file_path = excluded.file_path,
                        file_size_bytes = CASE
                            WHEN excluded.file_size_bytes > 0 THEN excluded.file_size_bytes
                            ELSE media_assets.file_size_bytes
                        END,
                        expires_at = excluded.expires_at;
                    """,
                    (
                        asset_id,
                        event.id,
                        asset_type,
                        uri,
                        size,
                        event.timestamp.isoformat(),
                        expires_at,
                    ),
                )

            if event.media_uri:
                _upsert_asset(f"{event.id}-media", "clip", event.media_uri)
            if event.snapshot_uri:
                _upsert_asset(f"{event.id}-snapshot", "snapshot", event.snapshot_uri)
            if gif_uri:
                _upsert_asset(f"{event.id}-gif", "gif", gif_uri)

        await self._manager.execute_write(_write)

    async def get_by_id(self, event_id: str) -> CameraEvent | None:
        """Retrieve an event by ID."""

        def _read(conn: sqlite3.Connection) -> CameraEvent | None:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM camera_events WHERE id = ?;", (event_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            return _row_to_event(row)

        return await self._manager.execute_read(_read)

    async def list_camera_media_references(self, camera_id: str) -> list[CameraMediaReference]:
        """Return this camera's media/snapshot references in timestamp order."""

        def _read(conn: sqlite3.Connection) -> list[CameraMediaReference]:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT media_uri, snapshot_uri, timestamp FROM camera_events "
                "WHERE camera_id = ? AND (media_uri IS NOT NULL OR snapshot_uri IS NOT NULL) "
                "ORDER BY timestamp;",
                (camera_id,),
            )
            references: list[CameraMediaReference] = []
            for media_uri, snapshot_uri, timestamp in cursor.fetchall():
                try:
                    at = datetime.fromisoformat(str(timestamp))
                except (TypeError, ValueError):
                    continue
                references.append(
                    CameraMediaReference(
                        media_uri=str(media_uri) if media_uri else None,
                        snapshot_uri=str(snapshot_uri) if snapshot_uri else None,
                        at=at,
                    )
                )
            return references

        return await self._manager.execute_read(_read)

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
        """Find events matching search criteria with pagination and optional FTS search."""
        built = _build_event_query(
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
            cursor=cursor,
            corrected_only=corrected_only,
        )
        if built is None:
            return []
        from_clause, conditions, params = built

        def _read(conn: sqlite3.Connection) -> list[CameraEvent]:
            cursor_row = conn.cursor()
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            sql = (
                f"SELECT c.* {from_clause} {where_clause} "
                f"ORDER BY c.timestamp DESC, c.id DESC LIMIT ? OFFSET ?;"
            )
            query_params = [*params, limit, offset]

            cursor_row.execute(sql, query_params)
            rows = cursor_row.fetchall()
            return [_row_to_event(row) for row in rows]

        return await self._manager.execute_read(_read)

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
        """Return the number of saved events matching the supplied filters."""
        built = _build_event_query(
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
        if built is None:
            return 0
        from_clause, conditions, params = built

        def _read(conn: sqlite3.Connection) -> int:
            cursor = conn.cursor()
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cursor.execute(f"SELECT COUNT(*) {from_clause} {where_clause};", params)
            row = cursor.fetchone()
            return int(row[0]) if row else 0

        return await self._manager.execute_read(_read)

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
        built = _build_event_query(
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
        if built is None:
            return {}
        from_clause, conditions, params = built

        def _read(conn: sqlite3.Connection) -> dict[str, int]:
            cursor = conn.cursor()
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            sql = (
                f"SELECT c.camera_id AS camera_id, COUNT(*) AS total_count "
                f"{from_clause} {where_clause} GROUP BY c.camera_id;"
            )
            cursor.execute(sql, params)
            return {str(row["camera_id"]): int(row["total_count"]) for row in cursor.fetchall()}

        return await self._manager.execute_read(_read)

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
        """Bucket the filtered window's timestamps for the 24-hour scrubber."""
        built = _build_event_query(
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
        if built is None:
            return build_histogram([], start_time, end_time, bucket_count)
        from_clause, conditions, params = built

        def _read(conn: sqlite3.Connection) -> list[datetime]:
            cursor = conn.cursor()
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cursor.execute(f"SELECT c.timestamp {from_clause} {where_clause};", params)
            timestamps: list[datetime] = []
            for row in cursor.fetchall():
                timestamp = datetime.fromisoformat(row["timestamp"])
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)
                timestamps.append(timestamp)
            return timestamps

        timestamps = await self._manager.execute_read(_read)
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
        """Return the scope aggregate behind the per-chip counts contract."""
        built = _build_event_query(
            camera_id=camera_id,
            camera_ids=camera_ids,
            start_time=start_time,
            end_time=end_time,
            query=query,
            zone_id=zone_id,
            entity=entity,
            min_threat=min_threat,
            corrected_only=corrected_only,
        )
        if built is None:
            return EventCountSummary(
                total=0,
                by_category={},
                doorbell=0,
                threat_medium_or_higher=0,
            )
        from_clause, conditions, params = built

        def _read(conn: sqlite3.Connection) -> EventCountSummary:
            cursor = conn.cursor()
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            sql = (
                "SELECT c.category AS category, COUNT(*) AS total_count, "
                "SUM(CASE WHEN c.threat_level >= ? THEN 1 ELSE 0 END) AS threat_count, "
                f"SUM(CASE WHEN {_DING_PREDICATE} THEN 1 ELSE 0 END) AS doorbell_count "
                f"{from_clause} {where_clause} GROUP BY c.category;"
            )
            cursor.execute(sql, [int(ThreatLevel.MEDIUM), *params])

            by_category: dict[EventCategory, int] = {}
            total = 0
            doorbell = 0
            threat_medium_or_higher = 0
            for row in cursor.fetchall():
                raw_category = row["category"]
                try:
                    category = EventCategory(raw_category)
                except ValueError:
                    logger.warning(
                        "Unknown stored event category %r; folding into ABSTAINED",
                        raw_category,
                    )
                    category = EventCategory.ABSTAINED
                count = int(row["total_count"])
                by_category[category] = by_category.get(category, 0) + count
                total += count
                if category == EventCategory.FALSE_POSITIVE:
                    continue
                threat_medium_or_higher += int(row["threat_count"] or 0)
                doorbell += int(row["doorbell_count"] or 0)
            return EventCountSummary(
                total=total,
                by_category=by_category,
                doorbell=doorbell,
                threat_medium_or_higher=threat_medium_or_higher,
            )

        return await self._manager.execute_read(_read)

    async def delete(self, event_id: str) -> bool:
        """Delete an event by ID; returns True if deleted, False if not found."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM camera_events WHERE id = ?;", (event_id,))
            return cursor.rowcount > 0

        return await self._manager.execute_write(_write)

    # StoryCorrectionPort implementation
    async def save_story_correction(self, record: StoryCorrectionRecord) -> None:
        """Persist one correction; a duplicate false mark surfaces as a conflict."""

        def _write(conn: sqlite3.Connection) -> None:
            payload = record.to_dict()
            try:
                conn.execute(
                    """
                    INSERT INTO story_corrections (
                        id, event_id, camera_id, kind, action, at, track_id, entity,
                        action_index, expected_action, note, reviewer, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        payload["id"],
                        payload["event_id"],
                        payload["camera_id"],
                        payload["kind"],
                        payload["action"],
                        payload["at"],
                        payload["track_id"],
                        payload["entity"],
                        payload["action_index"],
                        payload["expected_action"],
                        payload["note"],
                        payload["reviewer"],
                        payload["created_at"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise StoryCorrectionConflict("That action is already marked false") from exc

        await self._manager.execute_write(_write)

    async def get_story_correction(self, correction_id: str) -> StoryCorrectionRecord | None:
        """Retrieve one correction by ID."""

        def _read(conn: sqlite3.Connection) -> StoryCorrectionRecord | None:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM story_corrections WHERE id = ?;", (correction_id,))
            row = cursor.fetchone()
            return _row_to_story_correction(row) if row is not None else None

        return await self._manager.execute_read(_read)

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
        """Return matching corrections oldest first, chunking batched event IDs."""

        def _read(conn: sqlite3.Connection) -> list[StoryCorrectionRecord]:
            conditions: list[str] = []
            params: list[Any] = []
            if event_id is not None:
                conditions.append("event_id = ?")
                params.append(event_id)
            if camera_id is not None:
                conditions.append("camera_id = ?")
                params.append(camera_id)
            if action is not None:
                conditions.append("action = ?")
                params.append(action)
            if kind is not None:
                conditions.append("kind = ?")
                params.append(kind)
            if event_ids is not None:
                ids = list(dict.fromkeys(str(candidate) for candidate in event_ids))
                if not ids:
                    return []
                records: list[StoryCorrectionRecord] = []
                for start in range(0, len(ids), 400):
                    chunk = ids[start : start + 400]
                    clause = ", ".join("?" for _ in chunk)
                    chunk_conditions = [*conditions, f"event_id IN ({clause})"]
                    records.extend(
                        _query_story_corrections(conn, chunk_conditions, [*params, *chunk])
                    )
                records.sort(key=lambda record: (record.created_at, record.id))
                if limit is not None:
                    return records[offset : offset + limit]
                return records[offset:]
            return _query_story_corrections(conn, conditions, params, limit=limit, offset=offset)

        return await self._manager.execute_read(_read)

    async def count_story_corrections(
        self,
        *,
        event_id: str | None = None,
        camera_id: str | None = None,
        action: str | None = None,
        kind: str | None = None,
    ) -> int:
        """Return the total number of corrections matching the same filters."""

        def _read(conn: sqlite3.Connection) -> int:
            conditions: list[str] = []
            params: list[Any] = []
            if event_id is not None:
                conditions.append("event_id = ?")
                params.append(event_id)
            if camera_id is not None:
                conditions.append("camera_id = ?")
                params.append(camera_id)
            if action is not None:
                conditions.append("action = ?")
                params.append(action)
            if kind is not None:
                conditions.append("kind = ?")
                params.append(kind)
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cursor = conn.cursor()
            cursor.execute(f"SELECT COUNT(*) FROM story_corrections {where_clause};", params)
            row = cursor.fetchone()
            return int(row[0]) if row else 0

        return await self._manager.execute_read(_read)

    async def delete_story_correction(self, correction_id: str) -> bool:
        """Delete a correction (undo); returns False when it never existed."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM story_corrections WHERE id = ?;", (correction_id,))
            return cursor.rowcount > 0

        return await self._manager.execute_write(_write)

    async def story_correction_counts(
        self,
        *,
        camera_id: str | None = None,
        action: str | None = None,
    ) -> list[StoryCorrectionCount]:
        """Aggregate false/missed counts per ``(camera_id, action)``."""

        def _read(conn: sqlite3.Connection) -> list[StoryCorrectionCount]:
            conditions: list[str] = []
            params: list[Any] = []
            if camera_id is not None:
                conditions.append("camera_id = ?")
                params.append(camera_id)
            if action is not None:
                conditions.append("action = ?")
                params.append(action)
            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            cursor = conn.cursor()
            cursor.execute(
                "SELECT camera_id, action, "
                "SUM(CASE WHEN kind = 'false' THEN 1 ELSE 0 END) AS false_count, "
                "SUM(CASE WHEN kind = 'missed' THEN 1 ELSE 0 END) AS missed_count "
                f"FROM story_corrections {where_clause} "
                "GROUP BY camera_id, action ORDER BY camera_id, action;",
                params,
            )
            return [
                StoryCorrectionCount(
                    camera_id=str(row["camera_id"]),
                    action=str(row["action"]),
                    false_count=int(row["false_count"] or 0),
                    missed_count=int(row["missed_count"] or 0),
                )
                for row in cursor.fetchall()
            ]

        return await self._manager.execute_read(_read)

    # ViewerApiPort implementation
    async def get_event(self, event_id: str) -> CameraEvent | None:
        """Retrieve a single event by unique identifier."""
        return await self.get_by_id(event_id)

    async def list_events(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        limit: int = 50,
        offset: int = 0,
        zone_id: str | None = None,
        entity: str | None = None,
    ) -> list[CameraEvent]:
        """List events filtered by camera, category, threat level, zone, or entity."""
        return await self.find(
            camera_id=camera_id,
            category=category,
            min_threat=min_threat,
            limit=limit,
            offset=offset,
            zone_id=zone_id,
            entity=entity,
        )

    async def get_timeline(self, start_time: datetime, end_time: datetime) -> list[CameraEvent]:
        """Retrieve events occurring within a specified time interval."""
        return await self.find(start_time=start_time, end_time=end_time, limit=1000)

    async def search(self, query: str, limit: int = 50, offset: int = 0) -> list[CameraEvent]:
        """Full-text search query across event summaries, categories, and tags."""
        return await self.find(query=query, limit=limit, offset=offset)

    async def migrate_event_media(
        self,
        event_id: str,
        new_media_uri: str | None,
        new_snapshot_uri: str | None = None,
        new_gif_uri: str | None = None,
        new_tier: str = "archive",
    ) -> bool:
        """Update media URIs and record new storage tier in event metadata."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT media_uri, snapshot_uri, metadata_json FROM camera_events WHERE id = ?;",
                (event_id,),
            )
            row = cursor.fetchone()
            if not row:
                return False
            meta = json.loads(row["metadata_json"] or "{}")
            meta["storage_tier"] = new_tier
            if new_gif_uri is not None:
                meta["gif_uri"] = new_gif_uri

            med_uri = new_media_uri if new_media_uri is not None else row["media_uri"]
            snap_uri = new_snapshot_uri if new_snapshot_uri is not None else row["snapshot_uri"]

            cursor.execute(
                """
                UPDATE camera_events
                SET media_uri = ?, snapshot_uri = ?, metadata_json = ?
                WHERE id = ?;
                """,
                (med_uri, snap_uri, json.dumps(meta), event_id),
            )

            def _update_asset(asset_type: str, uri: str) -> None:
                cursor.execute(
                    "UPDATE media_assets SET file_path = ?, file_size_bytes = ? "
                    "WHERE event_id = ? AND asset_type = ?;",
                    (uri, media_file_size(uri, self._media_base_path), event_id, asset_type),
                )

            if new_media_uri is not None:
                _update_asset("clip", new_media_uri)
            if new_snapshot_uri is not None:
                _update_asset("snapshot", new_snapshot_uri)
            if new_gif_uri is not None:
                _update_asset("gif", new_gif_uri)
            return True

        return await self._manager.execute_write(_write)

    async def nullify_media_references(
        self,
        event_id: str,
        tombstone_metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Nullify media references, record tombstone metadata, and prune media assets."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("SELECT metadata_json FROM camera_events WHERE id = ?;", (event_id,))
            row = cursor.fetchone()
            if not row:
                return False
            meta = json.loads(row["metadata_json"] or "{}")
            meta["media_purged"] = True
            meta.pop("gif_uri", None)
            if tombstone_metadata:
                meta.update(tombstone_metadata)

            cursor.execute(
                """
                UPDATE camera_events
                SET media_uri = NULL, snapshot_uri = NULL, metadata_json = ?
                WHERE id = ?;
                """,
                (json.dumps(meta), event_id),
            )
            cursor.execute("DELETE FROM media_assets WHERE event_id = ?;", (event_id,))
            return True

        return await self._manager.execute_write(_write)

    async def bookmark_event(self, event_id: str, bookmarked: bool = True) -> bool:
        """Set or update bookmark status for an event."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("SELECT metadata_json FROM camera_events WHERE id = ?;", (event_id,))
            row = cursor.fetchone()
            if not row:
                return False
            meta = json.loads(row["metadata_json"] or "{}")
            meta["bookmarked"] = bookmarked

            cursor.execute(
                """
                UPDATE camera_events
                SET metadata_json = ?, bookmarked = ?
                WHERE id = ?;
                """,
                (json.dumps(meta), 1 if bookmarked else 0, event_id),
            )
            return True

        return await self._manager.execute_write(_write)

    async def get_eviction_candidates(
        self,
        limit: int = 100,
        preserve_bookmarked: bool = True,
        retention_mode: str = "fifo_oldest_first",
        tier: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query eviction candidates based on policy, tier, and bookmark protection."""

        def _read(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            cursor = conn.cursor()
            conditions: list[str] = [
                "(media_uri IS NOT NULL OR snapshot_uri IS NOT NULL "
                "OR (json_extract(metadata_json, '$.gif_uri') IS NOT NULL "
                "AND json_extract(metadata_json, '$.gif_uri') != ''))"
            ]
            params: list[Any] = []

            if tier == "archive":
                conditions.append("json_extract(metadata_json, '$.storage_tier') = 'archive'")
            elif tier == "local":
                conditions.append(
                    "(json_extract(metadata_json, '$.storage_tier') IS NULL "
                    "OR json_extract(metadata_json, '$.storage_tier') != 'archive')"
                )

            if preserve_bookmarked:
                conditions.append(
                    "(bookmarked = 0 OR bookmarked IS NULL) AND "
                    "(json_extract(metadata_json, '$.bookmarked') IS NULL "
                    "OR json_extract(metadata_json, '$.bookmarked') = 0 "
                    "OR json_extract(metadata_json, '$.bookmarked') = false)"
                )

            where_clause = " AND ".join(conditions)
            order_clause = (
                "threat_level ASC, timestamp ASC"
                if retention_mode == "events_priority"
                else "timestamp ASC"
            )

            query = (
                f"SELECT * FROM camera_events WHERE {where_clause} ORDER BY {order_clause} LIMIT ?;"
            )
            params.append(limit)
            cursor.execute(query, params)
            rows = cursor.fetchall()
            candidates: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["event"] = _row_to_event(r)
                item["metadata"] = json.loads(r["metadata_json"] or "{}")
                candidates.append(item)
            return candidates

        return await self._manager.execute_read(_read)

    def close(self) -> None:
        """Close underlying database connection manager."""
        self._manager.close()

    async def aclose(self) -> None:
        """Close underlying database connection manager asynchronously."""
        await self._manager.aclose()

    async def __aenter__(self) -> "SqliteEventRepository":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()
