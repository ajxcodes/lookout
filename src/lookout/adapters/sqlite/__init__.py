"""SQLite persistence, FTS5 search engine, and retention adapters."""

from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.sqlite.connection import SqliteConnectionManager
from lookout.adapters.sqlite.members import HouseholdMember, HouseholdMembersRepository
from lookout.adapters.sqlite.migration import ImportResult, import_legacy_events
from lookout.adapters.sqlite.ptz_presets import PtzPreset, PtzPresetRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.sqlite.retention import MediaRetentionWorker, RetentionResult
from lookout.adapters.sqlite.saved_searches import SqliteSavedSearchRepository
from lookout.adapters.sqlite.schema import initialize_database

__all__ = [
    "AuditLogger",
    "HouseholdMember",
    "HouseholdMembersRepository",
    "ImportResult",
    "MediaRetentionWorker",
    "RetentionResult",
    "SqliteConnectionManager",
    "PtzPreset",
    "PtzPresetRepository",
    "SqliteEventRepository",
    "SqliteSavedSearchRepository",
    "import_legacy_events",
    "initialize_database",
]
