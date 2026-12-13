"""SQLite persistence for installation-scoped named event searches."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.connection import SqliteConnectionManager
from lookout.domain.saved_searches import (
    DuplicateSavedSearchNameError,
    SavedEventSearch,
    SavedSearchFilters,
    saved_search_name_key,
)

logger = logging.getLogger(__name__)


class SqliteSavedSearchRepository:
    """Persist saved searches in their own table, independent of event rows."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        connection_manager: SqliteConnectionManager | None = None,
    ) -> None:
        self._manager = connection_manager or SqliteConnectionManager(db_path=db_path)

    @property
    def manager(self) -> SqliteConnectionManager:
        """Expose the shared connection manager for composition/tests."""
        return self._manager

    def _row_to_search(self, row: sqlite3.Row) -> SavedEventSearch | None:
        """Rebuild a record, or skip a corrupt row so the viewer still starts."""
        try:
            payload: Any = json.loads(row["filters_json"])
            filters = SavedSearchFilters.from_dict(payload)
            return SavedEventSearch(
                id=str(row["id"]),
                name=str(row["name"]),
                filters=filters,
                created_at=_parse_stored_datetime(row["created_at"]),
                updated_at=_parse_stored_datetime(row["updated_at"]),
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not break the list
            logger.warning("Skipping corrupt saved search row %s: %s", row["id"], exc)
            return None

    async def list_saved_searches(self) -> list[SavedEventSearch]:
        """Return every readable search ordered by casefolded name then ID."""

        def _read(conn: sqlite3.Connection) -> list[SavedEventSearch]:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM saved_event_searches ORDER BY name_key ASC, id ASC;")
            searches: list[SavedEventSearch] = []
            for row in cursor.fetchall():
                search = self._row_to_search(row)
                if search is not None:
                    searches.append(search)
            return searches

        return await self._manager.execute_read(_read)

    async def get_saved_search(self, search_id: str) -> SavedEventSearch | None:
        """Retrieve one search by ID."""

        def _read(conn: sqlite3.Connection) -> SavedEventSearch | None:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM saved_event_searches WHERE id = ?;", (search_id,))
            row = cursor.fetchone()
            return None if row is None else self._row_to_search(row)

        return await self._manager.execute_read(_read)

    async def create_saved_search(self, search: SavedEventSearch) -> SavedEventSearch:
        """Insert a new search, mapping the unique name index to a typed error."""

        def _write(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """
                    INSERT INTO saved_event_searches
                        (id, name, name_key, filters_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        search.id,
                        search.name,
                        saved_search_name_key(search.name),
                        json.dumps(search.filters.to_dict()),
                        search.created_at.isoformat(),
                        search.updated_at.isoformat(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateSavedSearchNameError(
                    f"A saved search named {search.name!r} already exists"
                ) from exc

        await self._manager.execute_write(_write)
        return search

    async def update_saved_search(self, search: SavedEventSearch) -> SavedEventSearch | None:
        """Replace one search; ``None`` when the ID is unknown."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    """
                    UPDATE saved_event_searches
                    SET name = ?, name_key = ?, filters_json = ?, updated_at = ?
                    WHERE id = ?;
                    """,
                    (
                        search.name,
                        saved_search_name_key(search.name),
                        json.dumps(search.filters.to_dict()),
                        search.updated_at.isoformat(),
                        search.id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateSavedSearchNameError(
                    f"A saved search named {search.name!r} already exists"
                ) from exc
            return cursor.rowcount > 0

        updated = await self._manager.execute_write(_write)
        return search if updated else None

    async def delete_saved_search(self, search_id: str) -> bool:
        """Delete one search by ID."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM saved_event_searches WHERE id = ?;", (search_id,))
            return cursor.rowcount > 0

        return await self._manager.execute_write(_write)


def _parse_stored_datetime(value: Any) -> datetime:
    """Parse a stored timestamp, tolerating a naive value as UTC."""
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
