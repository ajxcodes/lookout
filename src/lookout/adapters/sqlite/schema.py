"""SQLite database schema, DDL statements, FTS5 virtual tables, and initialization."""

import contextlib
import json
import sqlite3

SCHEMA_DDL = """
-- Aggregate camera events table
CREATE TABLE IF NOT EXISTS camera_events (
    id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    category TEXT NOT NULL,
    threat_level INTEGER NOT NULL,
    summary TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    resident_id TEXT,
    pet_id TEXT,
    media_uri TEXT,
    snapshot_uri TEXT,
    metadata_json TEXT NOT NULL,
    zone_id TEXT,
    vehicle_id TEXT,
    matched_entities_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    bookmarked INTEGER NOT NULL DEFAULT 0,
    native_provider TEXT,
    native_event_id TEXT
);

-- Indexes for performance
CREATE INDEX IF NOT EXISTS idx_camera_events_timestamp ON camera_events(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_camera_events_timestamp_id ON camera_events(timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_camera_events_camera_id ON camera_events(camera_id);
CREATE INDEX IF NOT EXISTS idx_camera_events_camera_timestamp_id
    ON camera_events(camera_id, timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_camera_events_threat_level ON camera_events(threat_level);
CREATE INDEX IF NOT EXISTS idx_camera_events_category ON camera_events(category);
CREATE INDEX IF NOT EXISTS idx_camera_events_zone_id ON camera_events(zone_id);
CREATE INDEX IF NOT EXISTS idx_camera_events_vehicle_id ON camera_events(vehicle_id);

-- Media assets tracking associated media files
CREATE TABLE IF NOT EXISTS media_assets (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES camera_events(id) ON DELETE CASCADE,
    asset_type TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_assets_event_id ON media_assets(event_id);
CREATE INDEX IF NOT EXISTS idx_media_assets_expires_at ON media_assets(expires_at);

-- Operator corrections overlay over rule-derived story actions. There is no FK
-- cascade: corrections are audit data and outlive event retention.
CREATE TABLE IF NOT EXISTS story_corrections (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    camera_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    action TEXT NOT NULL,
    at TEXT NOT NULL,
    track_id TEXT NOT NULL DEFAULT '',
    entity TEXT NOT NULL DEFAULT '',
    action_index INTEGER,
    expected_action TEXT,
    note TEXT NOT NULL DEFAULT '',
    reviewer TEXT NOT NULL DEFAULT 'local',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_story_corrections_event_id
    ON story_corrections(event_id);
CREATE INDEX IF NOT EXISTS idx_story_corrections_camera_id
    ON story_corrections(camera_id);
CREATE INDEX IF NOT EXISTS idx_story_corrections_camera_action
    ON story_corrections(camera_id, action);
CREATE UNIQUE INDEX IF NOT EXISTS idx_story_corrections_false_unique
    ON story_corrections(event_id, at, action, track_id)
    WHERE kind = 'false';

-- Installation-scoped named event searches. Viewer state only: there is no FK
-- to camera_events, so CRUD never touches event rows.
CREATE TABLE IF NOT EXISTS saved_event_searches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    filters_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_event_searches_name_key
    ON saved_event_searches(name_key);

-- Household members table for residents, pets, vehicles, and things
CREATE TABLE IF NOT EXISTS household_members (
    id TEXT PRIMARY KEY,
    member_type TEXT NOT NULL,
    name TEXT NOT NULL,
    species TEXT,
    enrolled_faces_json TEXT NOT NULL DEFAULT '[]',
    enrolled_photos_json TEXT NOT NULL DEFAULT '[]',
    notification_targets_json TEXT NOT NULL DEFAULT '[]',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_household_members_type ON household_members(member_type);

-- PTZ presets table
CREATE TABLE IF NOT EXISTS ptz_presets (
    camera_id TEXT NOT NULL,
    name TEXT NOT NULL,
    pan REAL NOT NULL DEFAULT 0.0,
    tilt REAL NOT NULL DEFAULT 0.0,
    zoom REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (camera_id, name)
);

CREATE INDEX IF NOT EXISTS idx_ptz_presets_camera_id ON ptz_presets(camera_id);

-- Structured audit logging table
CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    details_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(action);

-- FTS5 full-text search table
CREATE VIRTUAL TABLE IF NOT EXISTS camera_events_fts USING fts5(
    event_id UNINDEXED,
    summary,
    category,
    tags,
    zone_id,
    matched_entities,
    tokenize = 'porter'
);

-- Triggers for automatic FTS synchronization
CREATE TRIGGER IF NOT EXISTS trg_camera_events_ai AFTER INSERT ON camera_events
BEGIN
    INSERT INTO camera_events_fts(event_id, summary, category, tags, zone_id, matched_entities)
    VALUES (
        NEW.id,
        NEW.summary,
        NEW.category,
        COALESCE(json_extract(NEW.metadata_json, '$.tags'), ''),
        COALESCE(NEW.zone_id, ''),
        COALESCE(NEW.matched_entities_json, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_camera_events_ad AFTER DELETE ON camera_events
BEGIN
    DELETE FROM camera_events_fts WHERE event_id = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_camera_events_au AFTER UPDATE ON camera_events
BEGIN
    DELETE FROM camera_events_fts WHERE event_id = OLD.id;
    INSERT INTO camera_events_fts(event_id, summary, category, tags, zone_id, matched_entities)
    VALUES (
        NEW.id,
        NEW.summary,
        NEW.category,
        COALESCE(json_extract(NEW.metadata_json, '$.tags'), ''),
        COALESCE(NEW.zone_id, ''),
        COALESCE(NEW.matched_entities_json, '')
    );
END;
"""


def _backfill_native_identity(cursor: sqlite3.Cursor) -> None:
    """Backfill canonical native identity from existing metadata without touching history."""
    cursor.execute(
        "SELECT native_provider, native_event_id FROM camera_events "
        "WHERE native_provider IS NOT NULL AND native_event_id IS NOT NULL;"
    )
    seen: set[tuple[str, str]] = {(str(row[0]), str(row[1])) for row in cursor.fetchall()}
    cursor.execute(
        "SELECT rowid, metadata_json FROM camera_events WHERE native_event_id IS NULL "
        "AND metadata_json LIKE '%\"event_id\"%' ORDER BY rowid;"
    )
    for rowid, raw_metadata in cursor.fetchall():
        try:
            metadata = json.loads(raw_metadata or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        provider: object = None
        nested = metadata.get("metadata")
        if isinstance(nested, dict):
            provider = nested.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            provider = metadata.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            provider = metadata.get("native_provider")
        if not isinstance(provider, str) or not provider.strip():
            continue
        native_provider = provider.strip().lower()

        native_event_id: object = metadata.get("event_id")
        if not isinstance(native_event_id, str) or not native_event_id:
            native_event_id = metadata.get("native_event_id")
        if not isinstance(native_event_id, str) or not native_event_id:
            continue
        key = (native_provider, native_event_id)
        if key in seen:
            continue
        seen.add(key)
        cursor.execute(
            "UPDATE camera_events SET native_provider = ?, native_event_id = ? WHERE rowid = ?;",
            (native_provider, native_event_id, rowid),
        )


def initialize_database(
    connection: sqlite3.Connection,
    wal_mode: bool = True,
    busy_timeout_ms: int = 5000,
) -> None:
    """Apply PRAGMA configurations and create database tables and triggers idempotently."""
    cursor = connection.cursor()
    if wal_mode:
        cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute(f"PRAGMA busy_timeout={busy_timeout_ms};")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.executescript(SCHEMA_DDL)

    # Migrate any existing tables with missing columns
    for col_ddl in [
        "ALTER TABLE camera_events ADD COLUMN zone_id TEXT;",
        "ALTER TABLE camera_events ADD COLUMN vehicle_id TEXT;",
        "ALTER TABLE camera_events ADD COLUMN matched_entities_json TEXT NOT NULL DEFAULT '[]';",
        "ALTER TABLE camera_events ADD COLUMN bookmarked INTEGER NOT NULL DEFAULT 0;",
        "ALTER TABLE camera_events ADD COLUMN native_provider TEXT;",
        "ALTER TABLE camera_events ADD COLUMN native_event_id TEXT;",
        "ALTER TABLE household_members ADD COLUMN attributes_json TEXT NOT NULL DEFAULT '{}';",
        "ALTER TABLE household_members ADD COLUMN enrolled_photos_json TEXT NOT NULL DEFAULT '[]';",
        "CREATE INDEX IF NOT EXISTS idx_camera_events_bookmarked ON camera_events(bookmarked);",
    ]:
        with contextlib.suppress(sqlite3.OperationalError):
            cursor.execute(col_ddl)

    # One-time canonical photo backfill: preserve every pre-#286 face reference.
    with contextlib.suppress(sqlite3.OperationalError):
        cursor.execute(
            "UPDATE household_members SET enrolled_photos_json = enrolled_faces_json "
            "WHERE enrolled_photos_json = '[]' AND enrolled_faces_json != '[]';"
        )

    _backfill_native_identity(cursor)
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_camera_events_native_identity "
        "ON camera_events(native_provider, native_event_id) "
        "WHERE native_event_id IS NOT NULL;"
    )

    connection.commit()
