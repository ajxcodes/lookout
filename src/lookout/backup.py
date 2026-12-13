"""Versioned backup/restore for Lookout's config and SQLite database.

The module is a top-level composition helper (like :mod:`lookout.media_inventory`)
so it adds no tracked sibling-adapter edge. It never imports web adapters.

Archive layout (exact allowlist)::

    lookout-backup-<UTC>.zip
    ├── manifest.json
    ├── config.yaml
    └── database/lookout.db

Secrets are redacted by default. Including them requires an explicit opt-in on
export and an explicit confirmation token on restore. Restore validates the whole
archive, writes a pre-restore backup, and rolls the two-file swap back on failure.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from pydantic import ValidationError

from lookout import __version__
from lookout.config.schema import SENSITIVE_KEYS, LookoutConfig
from lookout.media_paths import resolve_entity_reference, resolve_relative_media_path
from lookout.storage_paths import resolve_data_root, resolve_lookout_storage

ARCHIVE_FORMAT_VERSION = 1
MANIFEST_MEMBER = "manifest.json"
CONFIG_MEMBER = "config.yaml"
DATABASE_MEMBER = "database/lookout.db"
ARCHIVE_MEMBERS = (MANIFEST_MEMBER, CONFIG_MEMBER, DATABASE_MEMBER)
REDACTED_VALUE = "***REDACTED***"
INCLUDE_SECRETS_TOKEN = "INCLUDE-SECRETS"
BACKUP_ROOT = "backups"
BACKUP_PREFIX = "lookout-backup-"
PRE_RESTORE_PREFIX = "pre-restore-"
MAX_ARCHIVE_BYTES = 4 * 1024**3
MAX_MEMBER_BYTES = 2 * 1024**3
MAX_MEDIA_REFERENCE_PATHS = 1000

_SECRET_SUFFIXES = ("_token", "_secret", "_api_key", "_password")
_EXTRA_SECRET_KEYS = {"session_id", "email"}
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_TABLE_COUNT_NAMES = (
    "camera_events",
    "household_members",
    "media_assets",
    "story_corrections",
    "saved_event_searches",
    "ptz_presets",
    "audit_log",
)

# Mirrors ``lookout.adapters.sqlite.schema.SCHEMA_DDL``. Keeping our own copy lets
# this top-level helper stay free of adapter imports while a test compares the two.
REQUIRED_SCHEMA: dict[str, tuple[str, ...]] = {
    "camera_events": (
        "id",
        "camera_id",
        "timestamp",
        "category",
        "threat_level",
        "summary",
        "metrics_json",
        "provenance_json",
        "resident_id",
        "pet_id",
        "media_uri",
        "snapshot_uri",
        "metadata_json",
        "zone_id",
        "vehicle_id",
        "matched_entities_json",
        "created_at",
        "bookmarked",
        "native_provider",
        "native_event_id",
    ),
    "media_assets": (
        "id",
        "event_id",
        "asset_type",
        "file_path",
        "file_size_bytes",
        "created_at",
        "expires_at",
    ),
    "story_corrections": (
        "id",
        "event_id",
        "camera_id",
        "kind",
        "action",
        "at",
        "track_id",
        "entity",
        "action_index",
        "expected_action",
        "note",
        "reviewer",
        "created_at",
    ),
    "saved_event_searches": (
        "id",
        "name",
        "name_key",
        "filters_json",
        "created_at",
        "updated_at",
    ),
    "household_members": (
        "id",
        "member_type",
        "name",
        "species",
        "enrolled_faces_json",
        "enrolled_photos_json",
        "notification_targets_json",
        "attributes_json",
        "created_at",
        "updated_at",
    ),
    "ptz_presets": ("camera_id", "name", "pan", "tilt", "zoom", "created_at"),
    "audit_log": ("id", "timestamp", "action", "entity_type", "entity_id", "details_json"),
    "camera_events_fts": (
        "event_id",
        "summary",
        "category",
        "tags",
        "zone_id",
        "matched_entities",
    ),
}


class BackupError(RuntimeError):
    """Raised when an archive cannot be read or an export cannot be produced."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ValidationIssue:
    """One named reason a restore cannot proceed."""

    code: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "detail": self.detail}

    def format(self) -> str:
        return f"{self.code}: {self.message}"


@dataclass
class ArchiveReport:
    """Read-only description of one archive; the single reporting source."""

    path: Path
    size: int
    archive_version: int | None = None
    app_version: str | None = None
    created_at: str | None = None
    include_secrets: bool = False
    redacted_paths: list[str] = field(default_factory=list)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    entities: dict[str, Any] = field(default_factory=dict)
    database: dict[str, Any] = field(default_factory=dict)
    media_references: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)
    contents: dict[str, int] = field(default_factory=dict)
    config_document: dict[str, Any] | None = None
    config_bytes: bytes = field(default=b"", repr=False)
    database_bytes: bytes = field(default=b"", repr=False)
    database_validated: bool = False

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def valid(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "size": self.size,
            "archive_version": self.archive_version,
            "app_version": self.app_version,
            "created_at": self.created_at,
            "include_secrets": self.include_secrets,
            "redacted_paths": list(self.redacted_paths),
            "files": self.files,
            "config": self.config,
            "entities": self.entities,
            "database": self.database,
            "media_references": self.media_references,
            "warnings": list(self.warnings),
            "issues": [issue.to_dict() for issue in self.issues],
            "issue_codes": [issue.code for issue in self.issues],
            "contents": dict(self.contents),
            "valid": self.valid,
        }


@dataclass
class RestoreReport:
    """Outcome of a dry-run or real restore."""

    archive: str
    size: int
    dry_run: bool = False
    archive_version: int | None = None
    app_version: str | None = None
    created_at: str | None = None
    include_secrets: bool = False
    redacted_paths: list[str] = field(default_factory=list)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    entities: dict[str, Any] = field(default_factory=dict)
    database: dict[str, Any] = field(default_factory=dict)
    media_references: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)
    contents: dict[str, int] = field(default_factory=dict)
    restored_config_path: Path | None = None
    restored_database_path: Path | None = None
    pre_restore_backup_path: Path | None = None

    @property
    def valid(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive": self.archive,
            "size": self.size,
            "dry_run": self.dry_run,
            "archive_version": self.archive_version,
            "app_version": self.app_version,
            "created_at": self.created_at,
            "include_secrets": self.include_secrets,
            "redacted_paths": list(self.redacted_paths),
            "files": self.files,
            "config": self.config,
            "entities": self.entities,
            "database": self.database,
            "media_references": self.media_references,
            "warnings": list(self.warnings),
            "issues": [issue.to_dict() for issue in self.issues],
            "issue_codes": [issue.code for issue in self.issues],
            "contents": dict(self.contents),
            "valid": self.valid,
            "restored_config_path": (
                str(self.restored_config_path) if self.restored_config_path else None
            ),
            "restored_database_path": (
                str(self.restored_database_path) if self.restored_database_path else None
            ),
            "pre_restore_backup": (
                str(self.pre_restore_backup_path) if self.pre_restore_backup_path else None
            ),
        }


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(UTC)


def _timestamp(now: datetime | None = None) -> str:
    return _now(now).strftime("%Y%m%dT%H%M%SZ")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _chmod(path: Path, mode: int) -> None:
    with suppress(OSError):
        os.chmod(path, mode)


def _write_secure(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    _chmod(path, mode)


def _fsync_dir(path: Path) -> None:
    with suppress(OSError):
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _lexists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _pointer_escape(part: str) -> str:
    return part.replace("~", "~0").replace("/", "~1")


def _pointer_join(parts: Iterable[str]) -> str:
    return "".join(f"/{_pointer_escape(part)}" for part in parts)


def _pointer_get(document: Any, pointer: str) -> Any:
    current: Any = document
    if not pointer:
        return current
    for raw in pointer.lstrip("/").split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        else:
            return None
    return current


def _pointer_set(document: Any, pointer: str, value: Any) -> bool:
    parts = pointer.lstrip("/").split("/") if pointer else []
    if not parts:
        return False
    current: Any = document
    for raw in parts[:-1]:
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return False
        elif isinstance(current, dict):
            if part not in current:
                return False
            current = current[part]
        else:
            return False
    last = parts[-1].replace("~1", "/").replace("~0", "~")
    if isinstance(current, list):
        try:
            current[int(last)] = value
        except (ValueError, IndexError):
            return False
        return True
    if isinstance(current, dict):
        current[last] = value
        return True
    return False


def _current_version() -> str:
    return str(__version__)


def _version_series(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.fullmatch(version.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _version_issue(app_version: str | None) -> ValidationIssue | None:
    if not isinstance(app_version, str) or not app_version.strip():
        return ValidationIssue("version_invalid", "Archive does not name a valid app version")
    archive_series = _version_series(app_version)
    if archive_series is None:
        return ValidationIssue(
            "version_invalid",
            f"Archive app version {app_version!r} is not a MAJOR.MINOR.PATCH version",
        )
    current = _version_series(_current_version())
    if current is None:
        return ValidationIssue(
            "version_invalid",
            f"Running build version {_current_version()!r} is not a MAJOR.MINOR.PATCH version",
        )
    if archive_series[:2] != current[:2]:
        return ValidationIssue(
            "version_unsupported",
            (
                f"Archive version {app_version} is outside the supported version window "
                f"({current[0]}.{current[1]}.x)"
            ),
            detail=f"archive={app_version} current={_current_version()}",
        )
    return None


def _is_secret_key(key: str) -> bool:
    lowered = key.strip().lower()
    return (
        lowered in SENSITIVE_KEYS
        or lowered in _EXTRA_SECRET_KEYS
        or lowered.endswith(_SECRET_SUFFIXES)
    )


def _is_secret_query_key(key: str) -> bool:
    lowered = key.strip().lower()
    return (
        lowered in SENSITIVE_KEYS
        or lowered in _EXTRA_SECRET_KEYS
        or lowered.endswith(_SECRET_SUFFIXES)
        or "token" in lowered
        or "secret" in lowered
        or "password" in lowered
        or "key" in lowered
    )


def _mask_url(value: str) -> str | None:
    """Mask URL userinfo and secret-looking query values; return None when clean."""
    if "://" not in value:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        # ``urlsplit`` rejects malformed URLs (for example an unclosed IPv6 host
        # such as ``http://[bad``). Redaction runs over every string in the
        # config, so treat an unparseable value as "nothing to mask" instead of
        # letting a free-text field break the whole export.
        return None
    if not parts.scheme or not parts.netloc:
        return None
    changed = False
    userinfo, at, host = parts.netloc.rpartition("@")
    if at:
        del userinfo
        netloc = f"{REDACTED_VALUE}@{host}"
        changed = True
    else:
        netloc = parts.netloc

    query_pairs: list[str] = []
    for pair in parts.query.split("&"):
        if not pair:
            continue
        raw_key, separator, _raw_value = pair.partition("=")
        if separator and _is_secret_query_key(raw_key):
            query_pairs.append(f"{raw_key}={REDACTED_VALUE}")
            changed = True
        else:
            query_pairs.append(pair)
    query = "&".join(query_pairs)
    if not changed:
        return None
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _redact_document(document: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return a deep-redacted copy plus the JSON pointers that were redacted."""
    redacted_paths: list[str] = []

    def _walk(value: Any, path: tuple[str, ...]) -> Any:
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, item in value.items():
                child_path = (*path, str(key))
                pointer = _pointer_join(child_path)
                if (
                    key == "destination"
                    and len(child_path) >= 3
                    and (child_path[-3] == "notification_targets")
                ):
                    result[key] = REDACTED_VALUE
                    redacted_paths.append(pointer)
                    continue
                if _is_secret_key(str(key)):
                    if item is None:
                        result[key] = None
                    elif isinstance(item, str) and not item:
                        result[key] = item
                    else:
                        result[key] = None
                        redacted_paths.append(pointer)
                    continue
                if isinstance(item, str):
                    masked = _mask_url(item)
                    if masked is not None:
                        result[key] = masked
                        redacted_paths.append(pointer)
                        continue
                result[key] = _walk(item, child_path)
            return result
        if isinstance(value, list):
            return [_walk(item, (*path, str(index))) for index, item in enumerate(value)]
        return value

    return _walk(document, ()), redacted_paths


def _redaction_issue(
    document: Mapping[str, Any],
    redacted_paths: Iterable[str],
    include_secrets: bool,
) -> ValidationIssue | None:
    pointers = list(redacted_paths)
    if include_secrets:
        if pointers:
            return ValidationIssue(
                "manifest_invalid",
                "An include-secrets archive must not list redacted paths",
            )
        return None
    for pointer in pointers:
        value = _pointer_get(document, pointer)
        if value is None:
            continue
        if isinstance(value, str) and (value == REDACTED_VALUE or "***" in value):
            continue
        return ValidationIssue(
            "manifest_invalid",
            f"Redacted pointer {pointer} still contains a raw secret",
        )
    return None


def _load_config_document(
    config_path: str | Path | None, config: LookoutConfig | None
) -> tuple[dict[str, Any], LookoutConfig]:
    path = Path(config_path).expanduser() if config_path is not None else None
    if path is not None and path.is_file():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise BackupError("config_invalid", f"Could not read config: {exc}") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise BackupError("config_invalid", "Config root must be a mapping")
        try:
            validated = LookoutConfig.model_validate(raw)
        except ValidationError as exc:
            raise BackupError("config_invalid", _format_validation_error(exc)) from exc
        return validated.model_dump(mode="json"), validated
    if config is not None:
        try:
            validated = LookoutConfig.model_validate(config.model_dump(mode="json"))
        except ValidationError as exc:
            raise BackupError("config_invalid", _format_validation_error(exc)) from exc
        return validated.model_dump(mode="json"), validated
    raise BackupError("config_invalid", "No config file or config object was provided")


def _format_validation_error(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return str(exc)
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    reason = first.get("msg", "invalid value")
    return f"{location or 'config'}: {reason}" if location else str(reason)


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _integrity_issues(connection: sqlite3.Connection) -> list[ValidationIssue]:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    if not rows or any(str(row[0]) != "ok" for row in rows):
        return [
            ValidationIssue(
                "db_integrity_failed",
                "SQLite integrity check failed",
                detail="; ".join(str(row[0]) for row in rows),
            )
        ]
    foreign = connection.execute("PRAGMA foreign_key_check").fetchall()
    if foreign:
        return [
            ValidationIssue(
                "db_integrity_failed",
                "SQLite foreign-key check failed",
                detail=json.dumps([list(row) for row in foreign]),
            )
        ]
    return []


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(row[1]) for row in rows}


def _schema_issues(connection: sqlite3.Connection) -> list[ValidationIssue]:
    tables = _table_names(connection)
    missing: list[str] = []
    for table, columns in REQUIRED_SCHEMA.items():
        if table not in tables:
            missing.append(f"table {table}")
            continue
        present = _table_columns(connection, table)
        for column in columns:
            if column not in present:
                missing.append(f"column {table}.{column}")
    if not missing:
        return []
    return [
        ValidationIssue(
            "db_schema_mismatch",
            "Database schema is incompatible with this build",
            detail="; ".join(missing),
        )
    ]


def _schema_fingerprint(connection: sqlite3.Connection) -> str:
    parts: list[str] = []
    for table in sorted(_table_names(connection)):
        if table.startswith("sqlite_"):
            continue
        columns = sorted(_table_columns(connection, table))
        parts.append(f"{table}:{','.join(columns)}")
    return _sha256("|".join(parts).encode("utf-8"))


def _database_validation(path: Path) -> list[ValidationIssue]:
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error as exc:
        return [
            ValidationIssue(
                "db_integrity_failed",
                "Archive database could not be opened",
                detail=str(exc),
            )
        ]
    try:
        issues = _integrity_issues(connection)
        if issues:
            return issues
        return _schema_issues(connection)
    except sqlite3.Error as exc:
        return [
            ValidationIssue(
                "db_integrity_failed",
                "Archive database could not be read",
                detail=str(exc),
            )
        ]
    finally:
        connection.close()


def _sqlite_snapshot(source: Path, destination: Path) -> None:
    """Capture a consistent copy through SQLite's online backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    _chmod(destination.parent, 0o700)
    source_connection = _connect_readonly(source)
    try:
        destination_connection = sqlite3.connect(str(destination))
        try:
            source_connection.backup(destination_connection)
            destination_connection.commit()
            row = destination_connection.execute("PRAGMA integrity_check").fetchone()
            if not row or str(row[0]) != "ok":
                raise BackupError(
                    "db_integrity_failed",
                    f"SQLite integrity check failed for the snapshot: {row!r}",
                )
        finally:
            destination_connection.close()
    finally:
        source_connection.close()
    _chmod(destination, 0o600)


def _snapshot_database(source: Path, destination: Path) -> None:
    source = Path(source).expanduser()
    if str(source) == ":memory:" or not source.is_file():
        raise BackupError(
            "database_unavailable",
            f"Database is not a readable file: {source}",
        )
    try:
        _sqlite_snapshot(source, destination)
    except BackupError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise BackupError("db_integrity_failed", f"Could not snapshot database: {exc}") from exc
    issues = _database_validation(destination)
    if issues:
        first = issues[0]
        raise BackupError(first.code, f"{first.message}: {first.detail}".strip(": "))


def _table_count(connection: sqlite3.Connection, table: str) -> int:
    try:
        row = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def _entity_records(connection: sqlite3.Connection) -> list[dict[str, str]]:
    try:
        rows = connection.execute(
            "SELECT id, member_type, name FROM household_members ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        return []
    return [{"id": str(row[0]), "type": str(row[1]), "name": str(row[2])} for row in rows]


def _decode_json_list(raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _reference_bucket() -> dict[str, Any]:
    return {
        "total": 0,
        "present": 0,
        "missing": 0,
        "unsafe": 0,
        "paths": [],
        "truncated": False,
    }


def _record_reference(
    bucket: dict[str, Any],
    *,
    relative: str | None,
    present: bool,
    unsafe: bool,
    seen: set[str],
) -> None:
    if unsafe or relative is None:
        bucket["unsafe"] += 1
        return
    if relative in seen:
        return
    seen.add(relative)
    bucket["total"] += 1
    if present:
        bucket["present"] += 1
    else:
        bucket["missing"] += 1
    paths = bucket["paths"]
    if isinstance(paths, list):
        if len(paths) < MAX_MEDIA_REFERENCE_PATHS:
            paths.append(relative)
        else:
            bucket["truncated"] = True


def _event_reference(raw: str, data_dir: Path) -> tuple[str | None, bool, bool]:
    text = raw[7:] if raw.startswith("file://") else raw
    text = text.strip()
    if not text:
        return None, False, False
    if text.startswith("/media/"):
        text = text[len("/media/") :]
    elif text.startswith("media/"):
        text = text[len("media/") :]
    elif Path(text).is_absolute():
        return None, False, True
    if ".." in Path(text).parts or not text:
        return None, False, True
    resolved = resolve_relative_media_path(data_dir, text)
    if resolved is None:
        return None, False, True
    relative = Path(text).as_posix()
    return relative, resolved.is_file(), False


def _entity_photo_reference(
    entity_id: str, raw: str, data_dir: Path
) -> tuple[str | None, bool, bool]:
    text = raw.strip()
    if not text:
        return None, False, False
    candidate = Path(text)
    if candidate.is_absolute():
        return None, False, True
    if ".." in candidate.parts:
        return None, False, True
    resolved = resolve_entity_reference(data_dir, entity_id, text)
    if resolved is None:
        return None, False, True
    root = data_dir.resolve()
    try:
        relative = resolved.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return None, False, True
    return relative, resolved.is_file(), False


def _media_references(connection: sqlite3.Connection, data_dir: Path) -> dict[str, Any]:
    event_bucket = _reference_bucket()
    seen_event: set[str] = set()
    try:
        rows = connection.execute("SELECT media_uri, snapshot_uri FROM camera_events").fetchall()
        asset_rows = connection.execute("SELECT file_path FROM media_assets").fetchall()
    except sqlite3.Error:
        rows = []
        asset_rows = []
    for row in rows:
        for raw in row:
            if isinstance(raw, str) and raw.strip():
                relative, present, unsafe = _event_reference(raw, data_dir)
                _record_reference(
                    event_bucket,
                    relative=relative,
                    present=present,
                    unsafe=unsafe,
                    seen=seen_event,
                )
    for row in asset_rows:
        raw = row[0] if row else None
        if isinstance(raw, str) and raw.strip():
            relative, present, unsafe = _event_reference(raw, data_dir)
            _record_reference(
                event_bucket,
                relative=relative,
                present=present,
                unsafe=unsafe,
                seen=seen_event,
            )

    entity_bucket = _reference_bucket()
    seen_entity: set[str] = set()
    try:
        member_rows = connection.execute(
            "SELECT id, enrolled_faces_json, enrolled_photos_json FROM household_members"
        ).fetchall()
    except sqlite3.Error:
        member_rows = []
    for row in member_rows:
        entity_id = str(row[0])
        references = [
            *_decode_json_list(row[1]),
            *_decode_json_list(row[2]),
        ]
        for raw in references:
            relative, present, unsafe = _entity_photo_reference(entity_id, raw, data_dir)
            _record_reference(
                entity_bucket,
                relative=relative,
                present=present,
                unsafe=unsafe,
                seen=seen_entity,
            )

    return {"event_media": event_bucket, "entity_photos": entity_bucket}


def _database_summary(
    path: Path, data_dir: Path, db_bytes: bytes
) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error:
        connection = None
    counts: dict[str, int] = {}
    media: dict[str, Any] = {}
    fingerprint = ""
    if connection is not None:
        try:
            for table in _TABLE_COUNT_NAMES:
                counts[table] = _table_count(connection, table)
            media = _media_references(connection, data_dir)
            fingerprint = _schema_fingerprint(connection)
        finally:
            connection.close()
    return {
        "filename": "lookout.db",
        "size": len(db_bytes),
        "sha256": _sha256(db_bytes),
        "integrity": "ok",
        "schema_fingerprint": fingerprint,
        "counts": counts,
    }, media


def _config_summary(document: Mapping[str, Any]) -> dict[str, int]:
    def _count(key: str) -> int:
        value = document.get(key)
        return len(value) if isinstance(value, list) else 0

    return {
        "cameras": _count("cameras"),
        "residents": _count("residents"),
        "pets": _count("pets"),
        "vehicles": _count("vehicles"),
        "zones": _count("zones"),
        "notification_targets": _count("notification_targets"),
    }


def _config_entities(document: Mapping[str, Any]) -> dict[str, Any]:
    def _entity_list(key: str, entity_type: str) -> list[dict[str, str]]:
        value = document.get(key)
        if not isinstance(value, list):
            return []
        result: list[dict[str, str]] = []
        for item in value:
            if not isinstance(item, Mapping):
                continue
            entry: dict[str, str] = {"type": entity_type}
            for field_name in ("id", "name"):
                if isinstance(item.get(field_name), str):
                    entry[field_name] = str(item[field_name])
            result.append(entry)
        return result

    return {
        "config": {
            "cameras": _entity_list("cameras", "camera"),
            "residents": _entity_list("residents", "resident"),
            "pets": _entity_list("pets", "pet"),
            "vehicles": _entity_list("vehicles", "vehicle"),
            "zones": _entity_list("zones", "zone"),
        }
    }


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _default_output(data_dir: Path, now: datetime | None) -> Path:
    stamp = _timestamp(now)
    candidate = data_dir / BACKUP_ROOT / f"{BACKUP_PREFIX}{stamp}.zip"
    suffix = 1
    while candidate.exists():
        candidate = data_dir / BACKUP_ROOT / f"{BACKUP_PREFIX}{stamp}-{suffix}.zip"
        suffix += 1
    return candidate


def _build_manifest(
    *,
    config_document: Mapping[str, Any],
    config_bytes: bytes,
    db_bytes: bytes,
    redacted_paths: list[str],
    include_secrets: bool,
    config_summary: Mapping[str, Any],
    entities: Mapping[str, Any],
    database: Mapping[str, Any],
    media_references: Mapping[str, Any],
    warnings: list[str],
    now: datetime | None,
) -> dict[str, Any]:
    return {
        "archive_version": ARCHIVE_FORMAT_VERSION,
        "app_version": _current_version(),
        "created_at": _now(now).isoformat(),
        "include_secrets": bool(include_secrets),
        "redacted_paths": list(redacted_paths),
        "files": {
            CONFIG_MEMBER: {"size": len(config_bytes), "sha256": _sha256(config_bytes)},
            DATABASE_MEMBER: {"size": len(db_bytes), "sha256": _sha256(db_bytes)},
        },
        "config": dict(config_summary),
        "entities": dict(entities),
        "database": dict(database),
        "media_references": dict(media_references),
        "warnings": list(warnings),
    }


def _write_archive(
    output_path: Path,
    manifest: Mapping[str, Any],
    config_bytes: bytes,
    db_bytes: bytes,
) -> Path:
    output = Path(output_path).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST_MEMBER, json.dumps(manifest, sort_keys=True))
            archive.writestr(CONFIG_MEMBER, config_bytes)
            archive.writestr(DATABASE_MEMBER, db_bytes)
        with open(temporary, "rb") as handle:
            os.fsync(handle.fileno())
        _chmod(temporary, 0o600)
        os.replace(temporary, output)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _fsync_dir(output.parent)
    return output


def export_archive(
    *,
    config_path: str | Path | None,
    config: LookoutConfig | None,
    database_path: str | Path,
    data_dir: str | Path,
    output_path: str | Path | None = None,
    include_secrets: bool = False,
    now: datetime | None = None,
) -> Path:
    """Produce a versioned archive and return its path."""
    data = Path(data_dir).expanduser()
    database = Path(database_path).expanduser()
    if str(database_path).strip() == ":memory:":
        raise BackupError("database_unavailable", "Cannot export an in-memory database")
    if not database.is_file():
        raise BackupError("database_unavailable", f"Database file not found: {database}")

    document, _validated = _load_config_document(config_path, config)
    if include_secrets:
        redacted_document = dict(document)
        redacted_paths: list[str] = []
    else:
        redacted_document, redacted_paths = _redact_document(document)
    config_bytes = yaml.safe_dump(redacted_document, sort_keys=True).encode("utf-8")

    output = _default_output(data, now) if output_path is None else Path(output_path).expanduser()
    conflict_paths = {(data / "config.yaml").resolve(), database.resolve()}
    if config_path is not None:
        conflict_paths.add(Path(config_path).expanduser().resolve())
    for suffix in ("-wal", "-shm"):
        conflict_paths.add(database.with_name(database.name + suffix).resolve())
    if output.resolve() in conflict_paths:
        raise BackupError("path_conflict", "Archive output would overwrite live state")
    if output_path is None:
        backup_root = output.parent
        backup_root.mkdir(parents=True, exist_ok=True)
        _chmod(backup_root, 0o700)

    entities = _config_entities(document)
    with tempfile.TemporaryDirectory(prefix="lookout-backup-snapshot-") as temporary_dir:
        snapshot = Path(temporary_dir) / "lookout.db"
        _snapshot_database(database, snapshot)
        db_bytes = snapshot.read_bytes()
        database_summary, media_references = _database_summary(snapshot, data, db_bytes)
        snapshot_connection = sqlite3.connect(str(snapshot))
        try:
            entities["household_members"] = _entity_records(snapshot_connection)
        finally:
            snapshot_connection.close()

    manifest = _build_manifest(
        config_document=document,
        config_bytes=config_bytes,
        db_bytes=db_bytes,
        redacted_paths=redacted_paths,
        include_secrets=include_secrets,
        config_summary=_config_summary(document),
        entities=entities,
        database=database_summary,
        media_references=media_references,
        warnings=[],
        now=now,
    )
    return _write_archive(output, manifest, config_bytes, db_bytes)


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


def _zip_is_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _unsafe_member_reason(name: str) -> str | None:
    if not name:
        return "empty member name"
    if name.startswith("/") or name.startswith("\\"):
        return f"absolute member path {name!r}"
    if re.match(r"^[A-Za-z]:", name):
        return f"drive-qualified member path {name!r}"
    parts = name.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        return f"traversing member path {name!r}"
    return None


def _read_member(archive: zipfile.ZipFile, name: str) -> bytes:
    return archive.read(name)


# Every way a member extraction can fail: encrypted entries (RuntimeError),
# corrupt deflate streams (zlib.error), truncated streams (EOFError), and
# unsupported compression methods (NotImplementedError).
_MEMBER_READ_ERRORS = (
    OSError,
    KeyError,
    zipfile.BadZipFile,
    RuntimeError,
    EOFError,
    NotImplementedError,
    zlib.error,
)


def _extract_member(archive: zipfile.ZipFile, name: str) -> bytes:
    """Extract a member, normalizing any extraction failure to one named reason."""
    try:
        return _read_member(archive, name)
    except _MEMBER_READ_ERRORS as exc:
        raise BackupError(
            "archive_unreadable",
            f"Archive member {name!r} could not be extracted",
        ) from exc


def inspect_archive(path: str | Path) -> ArchiveReport:
    """Read an archive and return its full validation report.

    Missing, oversized, or unreadable archives raise :class:`BackupError`; every
    other finding is collected in ``report.issues``.
    """
    archive_path = Path(path).expanduser()
    if not archive_path.is_file():
        raise BackupError("archive_missing", f"Archive not found: {archive_path}")
    try:
        size = archive_path.stat().st_size
    except OSError as exc:
        raise BackupError("archive_unreadable", f"Could not stat archive: {exc}") from exc
    if size > MAX_ARCHIVE_BYTES:
        raise BackupError("archive_unreadable", "Archive exceeds the size cap")
    report = ArchiveReport(path=archive_path, size=size)
    try:
        archive = zipfile.ZipFile(archive_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise BackupError("archive_unreadable", f"Not a readable zip archive: {exc}") from exc

    with archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        report.contents = {
            info.filename: int(info.file_size) for info in infos if info.filename in ARCHIVE_MEMBERS
        }
        if len(names) != len(set(names)):
            report.issues.append(
                ValidationIssue("duplicate_archive_path", "Archive contains duplicate members")
            )
        payload_untrusted = False
        for info in infos:
            reason = _unsafe_member_reason(info.filename)
            if reason is not None:
                payload_untrusted = True
                report.issues.append(
                    ValidationIssue("unsafe_archive_path", reason, detail=info.filename)
                )
            elif _zip_is_symlink(info):
                payload_untrusted = True
                report.issues.append(
                    ValidationIssue(
                        "unsafe_archive_path",
                        f"Archive member {info.filename!r} is a symlink",
                        detail=info.filename,
                    )
                )
            elif info.flag_bits & 0x1:
                payload_untrusted = True
                report.issues.append(
                    ValidationIssue(
                        "unsafe_archive_path",
                        f"Archive member {info.filename!r} is encrypted",
                        detail=info.filename,
                    )
                )
            if info.file_size > MAX_MEMBER_BYTES:
                payload_untrusted = True
                report.issues.append(
                    ValidationIssue(
                        "archive_unreadable",
                        f"Archive member {info.filename!r} exceeds the size cap",
                        detail=info.filename,
                    )
                )
        unexpected = sorted(set(names) - set(ARCHIVE_MEMBERS))
        for name in unexpected:
            report.issues.append(
                ValidationIssue(
                    "unsafe_archive_path",
                    f"Unexpected archive member {name!r}",
                    detail=name,
                )
            )
        missing = [name for name in ARCHIVE_MEMBERS if name not in set(names)]
        if MANIFEST_MEMBER in missing:
            report.issues.append(
                ValidationIssue("manifest_missing", "Archive has no manifest.json")
            )
            return report
        if missing:
            for name in missing:
                report.issues.append(
                    ValidationIssue("manifest_missing", f"Archive is missing {name}")
                )

        manifest_bytes = _extract_member(archive, MANIFEST_MEMBER)
        try:
            manifest = json.loads(manifest_bytes)
        except ValueError:
            report.issues.append(ValidationIssue("manifest_invalid", "manifest.json is not JSON"))
            return report
        if not isinstance(manifest, dict):
            report.issues.append(
                ValidationIssue("manifest_invalid", "manifest.json must be an object")
            )
            return report

        raw_version = manifest.get("archive_version")
        report.archive_version = raw_version if isinstance(raw_version, int) else None
        raw_app_version = manifest.get("app_version")
        report.app_version = raw_app_version if isinstance(raw_app_version, str) else None
        raw_created = manifest.get("created_at")
        report.created_at = raw_created if isinstance(raw_created, str) else None
        report.include_secrets = bool(manifest.get("include_secrets", False))
        raw_paths = manifest.get("redacted_paths", [])
        report.redacted_paths = (
            [str(item) for item in raw_paths] if isinstance(raw_paths, list) else []
        )
        report.files = _as_dict(manifest.get("files"))
        report.config = _as_dict(manifest.get("config"))
        report.entities = _as_dict(manifest.get("entities"))
        report.database = _as_dict(manifest.get("database"))
        report.media_references = _as_dict(manifest.get("media_references"))
        warnings = manifest.get("warnings", [])
        report.warnings = [str(item) for item in warnings] if isinstance(warnings, list) else []

        required = (
            "archive_version",
            "app_version",
            "created_at",
            "include_secrets",
            "redacted_paths",
            "files",
            "config",
            "entities",
            "database",
            "media_references",
        )
        for key in required:
            if key not in manifest:
                report.issues.append(
                    ValidationIssue(
                        "manifest_invalid",
                        f"manifest.json is missing {key!r}",
                    )
                )

        if report.archive_version != ARCHIVE_FORMAT_VERSION:
            report.issues.append(
                ValidationIssue(
                    "unsupported_archive_version",
                    f"Archive format {report.archive_version!r} is not supported",
                    detail=f"supported={ARCHIVE_FORMAT_VERSION}",
                )
            )
        version_problem = _version_issue(report.app_version)
        if version_problem is not None:
            report.issues.append(version_problem)

        # Read the two payload members only after the allowlist checks above, and
        # only when no member already failed a safety check. Extracting a member
        # that is encrypted or over the size cap raises from zipfile, which would
        # replace the named issue already recorded with a secondary crash.
        config_bytes = b""
        database_bytes = b""
        if not payload_untrusted:
            if CONFIG_MEMBER in set(names):
                config_bytes = _extract_member(archive, CONFIG_MEMBER)
                report.config_bytes = config_bytes
            if DATABASE_MEMBER in set(names):
                database_bytes = _extract_member(archive, DATABASE_MEMBER)
                report.database_bytes = database_bytes

        if not payload_untrusted:
            for member, data, empty_code, empty_message in (
                (
                    CONFIG_MEMBER,
                    config_bytes,
                    "config_invalid",
                    "config.yaml is empty",
                ),
                (
                    DATABASE_MEMBER,
                    database_bytes,
                    "database_invalid",
                    "database/lookout.db is empty",
                ),
            ):
                entry = report.files.get(member)
                if not data:
                    if member in set(names):
                        report.issues.append(
                            ValidationIssue(empty_code, empty_message, detail=member)
                        )
                    continue
                if not isinstance(entry, Mapping):
                    report.issues.append(
                        ValidationIssue(
                            "manifest_invalid", f"manifest.json has no file entry for {member}"
                        )
                    )
                    continue
                try:
                    declared_size = int(entry.get("size", -1))
                except (ValueError, TypeError):
                    report.issues.append(
                        ValidationIssue(
                            "manifest_invalid",
                            f"manifest.json has an invalid size for {member}",
                            detail=f"size={entry.get('size')!r}",
                        )
                    )
                    declared_size = None
                if declared_size is not None and declared_size != len(data):
                    report.issues.append(
                        ValidationIssue(
                            "manifest_file_mismatch",
                            f"{member} size does not match the manifest",
                            detail=f"manifest={entry.get('size')} actual={len(data)}",
                        )
                    )
                if str(entry.get("sha256", "")) != _sha256(data):
                    report.issues.append(
                        ValidationIssue(
                            "manifest_file_mismatch",
                            f"{member} hash does not match the manifest",
                            detail=member,
                        )
                    )
            database_entry = report.files.get(DATABASE_MEMBER)
            if (
                isinstance(database_entry, Mapping)
                and database_bytes
                and str(report.database.get("sha256", "")) != _sha256(database_bytes)
            ):
                report.issues.append(
                    ValidationIssue(
                        "manifest_file_mismatch",
                        "Database summary hash does not match the member",
                    )
                )

        document: dict[str, Any] | None = None
        if config_bytes:
            try:
                raw_config = yaml.safe_load(config_bytes.decode("utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                report.issues.append(
                    ValidationIssue(
                        "config_invalid",
                        "config.yaml could not be parsed",
                        detail=str(exc),
                    )
                )
                raw_config = None
            if raw_config is not None:
                if not isinstance(raw_config, dict):
                    report.issues.append(
                        ValidationIssue(
                            "config_invalid",
                            "config.yaml root must be a mapping",
                        )
                    )
                else:
                    try:
                        LookoutConfig.model_validate(raw_config)
                    except ValidationError as exc:
                        report.issues.append(
                            ValidationIssue(
                                "config_invalid",
                                "Config schema validation failed",
                                detail=_format_validation_error(exc),
                            )
                        )
                    report.config_document = raw_config
                    document = raw_config

        if document is not None:
            redaction_problem = _redaction_issue(
                document,
                report.redacted_paths,
                report.include_secrets,
            )
            if redaction_problem is not None:
                report.issues.append(redaction_problem)

        if DATABASE_MEMBER in set(names) and not payload_untrusted:
            with tempfile.TemporaryDirectory(prefix="lookout-backup-check-") as temporary_dir:
                candidate = Path(temporary_dir) / "lookout.db"
                candidate.write_bytes(database_bytes)
                database_issues = _database_validation(candidate)
            report.issues.extend(database_issues)
            report.database_validated = bool(database_bytes) and not database_issues

    return report


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def _nearest_writable_parent(path: Path) -> bool:
    candidate = path.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate.is_dir() and os.access(candidate, os.W_OK)


def _target_issues(
    archive_path: Path,
    report: ArchiveReport,
    *,
    config_path: Path,
    database_path: Path,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    config = config_path.expanduser()
    database = database_path.expanduser()
    archive = archive_path.expanduser()

    if str(database_path).strip() == ":memory:":
        issues.append(
            ValidationIssue("path_conflict", "Restore target database cannot be :memory:")
        )
    if config.resolve() == database.resolve():
        issues.append(
            ValidationIssue("path_conflict", "Config and database targets are the same file")
        )
    if archive.resolve() in {config.resolve(), database.resolve()}:
        issues.append(
            ValidationIssue("path_conflict", "Archive path would be overwritten by restore")
        )
    for label, target in (("config", config), ("database", database)):
        if target.is_symlink():
            issues.append(ValidationIssue("path_conflict", f"Target {label} path is a symlink"))
        elif target.is_dir():
            issues.append(ValidationIssue("path_conflict", f"Target {label} path is a directory"))
        if not _nearest_writable_parent(target):
            issues.append(
                ValidationIssue("path_conflict", f"Target {label} parent is not writable")
            )
    storage = report.config_document.get("storage") if report.config_document else None
    if isinstance(storage, Mapping) and str(storage.get("database_path", "")) == ":memory:":
        issues.append(
            ValidationIssue(
                "path_conflict",
                "Archived config declares an in-memory database",
            )
        )
    return issues


def _load_current_document(config_path: Path) -> dict[str, Any] | None:
    if not config_path.is_file():
        return None
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        LookoutConfig.model_validate(raw)
    except (OSError, ValueError, ValidationError, yaml.YAMLError):
        return None
    return raw


def _prepare_final_config(
    *,
    report: ArchiveReport,
    config_path: Path,
    database_path: Path,
    data_dir: Path,
    current_document: Mapping[str, Any] | None,
) -> tuple[bytes, list[str], ValidationIssue | None]:
    document = report.config_document
    if document is None:
        return b"", [], ValidationIssue("config_invalid", "Archive has no valid config")
    final_document: dict[str, Any] = json.loads(json.dumps(document))
    warnings: list[str] = []

    storage = final_document.get("storage")
    archived_base = None
    archived_database = None
    if isinstance(storage, Mapping):
        archived_base = storage.get("base_path")
        archived_database = storage.get("database_path")
    if not isinstance(storage, dict):
        storage = {}
        final_document["storage"] = storage
    storage["base_path"] = str(data_dir)
    storage["database_path"] = str(database_path)
    if archived_base != str(data_dir) or archived_database != str(database_path):
        warnings.append(
            f"Storage paths rebased onto the target instance ({data_dir}, {database_path})"
        )

    if not report.include_secrets and report.redacted_paths:
        missing = 0
        for pointer in report.redacted_paths:
            value = _pointer_get(current_document, pointer) if current_document else None
            if value is not None and value != "" and _pointer_set(final_document, pointer, value):
                continue
            missing += 1
        if missing:
            warnings.append(
                "Credentials were redacted from this archive; re-enter them after restore"
            )

    try:
        LookoutConfig.model_validate(final_document)
    except ValidationError as exc:
        return (
            b"",
            warnings,
            ValidationIssue(
                "config_invalid",
                "Restored config is invalid",
                detail=_format_validation_error(exc),
            ),
        )
    return yaml.safe_dump(final_document, sort_keys=True).encode("utf-8"), warnings, None


def _pre_restore_backup_dir(data_dir: Path, now: datetime | None) -> Path:
    root = data_dir / BACKUP_ROOT
    root.mkdir(parents=True, exist_ok=True)
    _chmod(root, 0o700)
    stamp = _timestamp(now)
    candidate = root / f"{PRE_RESTORE_PREFIX}{stamp}"
    suffix = 1
    while candidate.exists():
        candidate = root / f"{PRE_RESTORE_PREFIX}{stamp}-{suffix}"
        suffix += 1
    candidate.mkdir(parents=True)
    _chmod(candidate, 0o700)
    return candidate


def _create_pre_restore_backup(
    *,
    data_dir: Path,
    archive_name: str,
    config_path: Path,
    database_path: Path,
    now: datetime | None,
) -> Path:
    backup_dir = _pre_restore_backup_dir(data_dir, now)
    files: dict[str, dict[str, Any]] = {}
    try:
        if config_path.is_file():
            config_bytes = config_path.read_bytes()
            _write_secure(backup_dir / "config.yaml", config_bytes)
            files["config.yaml"] = {
                "size": len(config_bytes),
                "sha256": _sha256(config_bytes),
            }
        if str(database_path).strip() != ":memory:" and database_path.is_file():
            destination = backup_dir / "lookout.db"
            _sqlite_snapshot(database_path, destination)
            db_bytes = destination.read_bytes()
            files["lookout.db"] = {
                "size": len(db_bytes),
                "sha256": _sha256(db_bytes),
            }
            for suffix in ("-wal", "-shm"):
                sidecar = database_path.with_name(database_path.name + suffix)
                if sidecar.is_file():
                    data = sidecar.read_bytes()
                    _write_secure(backup_dir / f"lookout.db{suffix}", data)
                    files[f"lookout.db{suffix}"] = {
                        "size": len(data),
                        "sha256": _sha256(data),
                    }
        manifest = {
            "archive": archive_name,
            "created_at": _now(now).isoformat(),
            "files": files,
        }
        _write_secure(
            backup_dir / "manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        backup_database = backup_dir / "lookout.db"
        if backup_database.is_file():
            issues = _database_validation(backup_database)
            if issues:
                raise BackupError(issues[0].code, issues[0].message)
    except Exception as exc:  # noqa: BLE001 - normalized into a named restore issue
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise BackupError("pre_restore_backup_failed", str(exc)) from exc
    return backup_dir


def _stage_file(directory: Path, name: str, data: bytes) -> Path:
    staged = directory / name
    _write_secure(staged, data)
    return staged


def _install_file(staged: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staged, target)


def _install_database(staged: Path, target: Path) -> None:
    _install_file(staged, target)


def _displace(
    targets: Iterable[Path],
    displacement_dir: Path,
    displaced: list[tuple[Path, Path]],
) -> None:
    """Move targets aside, recording each successful move in the caller's list.

    ``displaced`` is appended to as each move succeeds so a partial failure still
    lets the caller roll back everything that has been moved so far.
    """
    for target in targets:
        if not _lexists(target):
            continue
        destination = displacement_dir / target.name
        os.replace(target, destination)
        displaced.append((target, destination))


def _rollback(installed: Iterable[Path], displaced: Iterable[tuple[Path, Path]]) -> list[str]:
    """Remove installed files and move displaced originals back.

    Returns one description per failed restore step so the caller can surface a
    distinct named issue instead of silently losing the live files.
    """
    failures: list[str] = []
    for target in installed:
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            failures.append(f"remove {target}: {exc}")
    for original, backup in displaced:
        try:
            original.parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup, original)
        except OSError as exc:
            failures.append(f"restore {original}: {exc}")
    return failures


def _install_archive(
    *,
    config_bytes: bytes,
    database_bytes: bytes,
    config_path: Path,
    database_path: Path,
) -> None:
    config_parent = config_path.parent
    database_parent = database_path.parent
    config_parent.mkdir(parents=True, exist_ok=True)
    database_parent.mkdir(parents=True, exist_ok=True)

    staging_config = Path(tempfile.mkdtemp(prefix=".lookout-restore-config-", dir=config_parent))
    staging_database = Path(
        tempfile.mkdtemp(prefix=".lookout-restore-database-", dir=database_parent)
    )
    displacement_config = Path(
        tempfile.mkdtemp(prefix=".lookout-displaced-config-", dir=config_parent)
    )
    displacement_database = Path(
        tempfile.mkdtemp(prefix=".lookout-displaced-database-", dir=database_parent)
    )
    installed: list[Path] = []
    displaced: list[tuple[Path, Path]] = []
    try:
        staged_config = _stage_file(staging_config, config_path.name, config_bytes)
        staged_database = _stage_file(staging_database, database_path.name, database_bytes)
        sidecars = [
            database_path.with_name(database_path.name + suffix) for suffix in ("-wal", "-shm")
        ]
        _displace([config_path], displacement_config, displaced)
        _displace([database_path, *sidecars], displacement_database, displaced)

        _install_file(staged_config, config_path)
        installed.append(config_path)
        installed.append(database_path)
        _install_database(staged_database, database_path)
        _fsync_dir(config_parent)
        _fsync_dir(database_parent)
    except Exception as exc:  # noqa: BLE001 - rollback then report one named failure
        rollback_failures = _rollback(installed, displaced)
        shutil.rmtree(staging_config, ignore_errors=True)
        shutil.rmtree(staging_database, ignore_errors=True)
        if rollback_failures:
            # Keep the displacement directories intact: they may still hold the
            # only copy of the live files.
            raise BackupError(
                "restore_rollback_failed",
                f"{exc}; rollback incomplete: {'; '.join(rollback_failures)}",
            ) from exc
        shutil.rmtree(displacement_config, ignore_errors=True)
        shutil.rmtree(displacement_database, ignore_errors=True)
        raise BackupError("restore_install_failed", str(exc)) from exc

    shutil.rmtree(staging_config, ignore_errors=True)
    shutil.rmtree(staging_database, ignore_errors=True)
    shutil.rmtree(displacement_config, ignore_errors=True)
    shutil.rmtree(displacement_database, ignore_errors=True)


def _report_from_archive(
    report: ArchiveReport, *, dry_run: bool, issues: list[ValidationIssue]
) -> RestoreReport:
    return RestoreReport(
        archive=report.filename,
        size=report.size,
        dry_run=dry_run,
        archive_version=report.archive_version,
        app_version=report.app_version,
        created_at=report.created_at,
        include_secrets=report.include_secrets,
        redacted_paths=list(report.redacted_paths),
        files=report.files,
        config=report.config,
        entities=report.entities,
        database=report.database,
        media_references=report.media_references,
        warnings=list(report.warnings),
        issues=issues,
        contents=dict(report.contents),
    )


def restore_archive(
    archive_path: str | Path,
    *,
    config_path: str | Path,
    database_path: str | Path,
    data_dir: str | Path,
    dry_run: bool = False,
    confirm_secrets: str | None = None,
    current_document: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> RestoreReport:
    """Validate an archive and, unless dry-running, install it with rollback."""
    archive = Path(archive_path).expanduser()
    config = Path(config_path).expanduser()
    database = Path(database_path).expanduser()
    data = Path(data_dir).expanduser()
    report = inspect_archive(archive)
    issues = list(report.issues)
    issues.extend(
        _target_issues(
            archive,
            report,
            config_path=config,
            database_path=database,
        )
    )
    if report.include_secrets and confirm_secrets != INCLUDE_SECRETS_TOKEN:
        issues.append(
            ValidationIssue(
                "secrets_not_confirmed",
                f"Archive contains secrets; pass {INCLUDE_SECRETS_TOKEN} to restore it",
            )
        )

    restore_report = _report_from_archive(report, dry_run=dry_run, issues=issues)
    if dry_run or issues:
        return restore_report

    document = (
        dict(current_document) if current_document is not None else _load_current_document(config)
    )
    config_bytes, warnings, config_issue = _prepare_final_config(
        report=report,
        config_path=config,
        database_path=database,
        data_dir=data,
        current_document=document,
    )
    restore_report.warnings.extend(warnings)
    if config_issue is not None:
        restore_report.issues.append(config_issue)
        return restore_report

    # Defensive pre-install assertion: never install a database member that was
    # empty or failed integrity/schema validation, even if a future inspect change
    # stopped reporting it.
    if not report.database_bytes or not report.database_validated:
        restore_report.issues.append(
            ValidationIssue(
                "database_invalid",
                "Archive database member is empty or was not validated",
            )
        )
        return restore_report

    try:
        backup_dir = _create_pre_restore_backup(
            data_dir=data,
            archive_name=archive.name,
            config_path=config,
            database_path=database,
            now=now,
        )
    except BackupError as exc:
        restore_report.issues.append(ValidationIssue(exc.code, exc.message))
        return restore_report

    try:
        _install_archive(
            config_bytes=config_bytes,
            database_bytes=report.database_bytes,
            config_path=config,
            database_path=database,
        )
    except BackupError as exc:
        restore_report.issues.append(ValidationIssue(exc.code, exc.message))
        restore_report.pre_restore_backup_path = backup_dir
        return restore_report

    restore_report.restored_config_path = config
    restore_report.restored_database_path = database
    restore_report.pre_restore_backup_path = backup_dir
    return restore_report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli_targets(
    config_path: str | Path | None,
    database: str | Path | None,
    data_dir: str | Path | None,
) -> tuple[Path, Path, Path, dict[str, Any] | None]:
    config = Path(config_path).expanduser() if config_path else Path("config.yaml")
    if config.is_file():
        try:
            raw = yaml.safe_load(config.read_text(encoding="utf-8"))
            document = raw if isinstance(raw, dict) else None
        except (OSError, yaml.YAMLError):
            document = None
        try:
            loaded = resolve_lookout_storage(LookoutConfig.model_validate(document or {}))
        except ValidationError:
            loaded = None
        if loaded is not None:
            resolved_data = (
                Path(data_dir).expanduser()
                if data_dir is not None
                else Path(loaded.storage.base_path).expanduser()
            )
            resolved_database = (
                Path(database).expanduser()
                if database is not None
                else Path(loaded.storage.database_path).expanduser()
            )
            return config, resolved_database, resolved_data, document
    resolved_data = Path(data_dir).expanduser() if data_dir is not None else resolve_data_root()
    resolved_database = (
        Path(database).expanduser() if database is not None else resolved_data / "lookout.db"
    )
    return config, resolved_database, Path(resolved_data), None


def _print_report(report: ArchiveReport | RestoreReport, *, dry_run: bool = False) -> None:
    archive = report.filename if isinstance(report, ArchiveReport) else report.archive
    print(f"Archive: {archive} ({report.size} bytes)")
    if report.archive_version is not None:
        print(f"Archive format: {report.archive_version}")
    if report.app_version:
        print(f"Created by: Lookout {report.app_version}")
    if report.created_at:
        print(f"Created: {report.created_at}")
    if report.include_secrets:
        print(f"Secrets: included ({len(report.redacted_paths)} field(s))")
    else:
        print(f"Secrets: redacted ({len(report.redacted_paths)} field(s))")
    contents = report.contents
    if not contents:
        contents = {}
        for name, entry in report.files.items():
            if not isinstance(entry, Mapping):
                continue
            try:
                contents[name] = int(entry.get("size", 0))
            except (ValueError, TypeError):
                contents[name] = 0
    if contents:
        print("Contents:")
        for name in ARCHIVE_MEMBERS:
            if name in contents:
                print(f"  {name} ({contents[name]} bytes)")
    config = report.config
    if config:
        print("Config:")
        for key, value in config.items():
            print(f"  {key}: {value}")
    database = report.database
    if database:
        print(
            f"Database: {database.get('filename', 'lookout.db')} "
            f"({database.get('size', 0)} bytes, integrity {database.get('integrity', 'ok')})"
        )
        counts = database.get("counts")
        if isinstance(counts, Mapping):
            for key, value in counts.items():
                print(f"  {key}: {value}")
        print(f"Events: {counts.get('camera_events', 0) if isinstance(counts, Mapping) else 0}")
        print(
            "Household members: "
            f"{counts.get('household_members', 0) if isinstance(counts, Mapping) else 0}"
        )
    media = report.media_references
    if media:
        print("Media references:")
        for key, value in media.items():
            if isinstance(value, Mapping):
                print(
                    f"  {key}: present {value.get('present', 0)}, "
                    f"missing {value.get('missing', 0)}, unsafe {value.get('unsafe', 0)}"
                )
    if dry_run:
        print("Issues: none" if not report.issues else "Issues:")


def _print_issues(issues: Iterable[ValidationIssue]) -> None:
    for issue in issues:
        print(f"{issue.code}: {issue.message}", file=sys.stderr)
        if issue.detail:
            print(f"  detail: {issue.detail}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``lookout backup export|inspect|restore``."""
    parser = argparse.ArgumentParser(
        prog="lookout backup",
        description="Export, inspect, or restore a Lookout config/database archive.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    export_parser = subparsers.add_parser("export", help="Write a versioned backup archive")
    export_parser.add_argument("--config", default="config.yaml", help="Config YAML path")
    export_parser.add_argument("--database", default=None, help="SQLite database path")
    export_parser.add_argument("--data-dir", default=None, help="Storage/media root")
    export_parser.add_argument("--out", default=None, help="Archive output path")
    export_parser.add_argument(
        "--include-secrets",
        action="store_true",
        help="Store raw secrets instead of redacting them",
    )

    inspect_parser = subparsers.add_parser("inspect", help="List archive contents and issues")
    inspect_parser.add_argument("archive", help="Archive file")

    restore_parser = subparsers.add_parser("restore", help="Validate and restore an archive")
    restore_parser.add_argument("archive", help="Archive file")
    restore_parser.add_argument("--config", default="config.yaml", help="Target config path")
    restore_parser.add_argument("--database", default=None, help="Target database path")
    restore_parser.add_argument("--data-dir", default=None, help="Target storage root")
    restore_parser.add_argument(
        "--dry-run", action="store_true", help="Validate and list contents without writing"
    )
    restore_parser.add_argument(
        "--confirm-secrets",
        default=None,
        metavar=INCLUDE_SECRETS_TOKEN,
        help=f"Required to restore an archive containing secrets ({INCLUDE_SECRETS_TOKEN})",
    )

    args = parser.parse_args(argv)

    if args.action == "inspect":
        try:
            report = inspect_archive(args.archive)
        except BackupError as exc:
            _print_issues([ValidationIssue(exc.code, exc.message)])
            return 1
        _print_report(report)
        if report.issues:
            _print_issues(report.issues)
            return 1
        return 0

    if args.action == "export":
        config_path, database_path, data_dir, _document = _cli_targets(
            args.config, args.database, args.data_dir
        )
        try:
            output = export_archive(
                config_path=config_path,
                config=None,
                database_path=database_path,
                data_dir=data_dir,
                output_path=args.out,
                include_secrets=bool(args.include_secrets),
            )
        except BackupError as exc:
            _print_issues([ValidationIssue(exc.code, exc.message)])
            return 1
        try:
            export_report: ArchiveReport | None = inspect_archive(output)
        except BackupError:
            export_report = None
        print(f"Backup written: {output}")
        print(f"Archive format: {ARCHIVE_FORMAT_VERSION}")
        print(f"Created by: Lookout {_current_version()}")
        secret_count = len(export_report.redacted_paths) if export_report is not None else 0
        if args.include_secrets:
            print(f"Secrets: included ({secret_count} field(s))")
        else:
            print(f"Secrets: redacted ({secret_count} field(s))")
        return 0

    config_path, database_path, data_dir, document = _cli_targets(
        args.config, args.database, args.data_dir
    )
    try:
        restore_result = restore_archive(
            args.archive,
            config_path=config_path,
            database_path=database_path,
            data_dir=data_dir,
            dry_run=bool(args.dry_run),
            confirm_secrets=args.confirm_secrets,
            current_document=document,
        )
    except BackupError as exc:
        _print_issues([ValidationIssue(exc.code, exc.message)])
        return 1
    if args.dry_run:
        print(f"Dry run: validate {Path(args.archive).name} for {config_path} and {database_path}")
        _print_report(restore_result, dry_run=True)
        if restore_result.issues:
            _print_issues(restore_result.issues)
            return 1
        return 0
    if restore_result.issues:
        _print_issues(restore_result.issues)
        return 1
    if restore_result.restored_config_path is not None:
        print(f"Restored config: {restore_result.restored_config_path}")
    if restore_result.restored_database_path is not None:
        print(f"Restored database: {restore_result.restored_database_path}")
    if restore_result.pre_restore_backup_path is not None:
        print(f"Pre-restore backup: {restore_result.pre_restore_backup_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "ARCHIVE_FORMAT_VERSION",
    "ArchiveReport",
    "BackupError",
    "INCLUDE_SECRETS_TOKEN",
    "REQUIRED_SCHEMA",
    "RestoreReport",
    "ValidationIssue",
    "export_archive",
    "inspect_archive",
    "main",
    "restore_archive",
]
