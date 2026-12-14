"""Household members management for residents and pets."""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.connection import SqliteConnectionManager


@dataclass(init=False)
class HouseholdMember:
    """Enrolled household resident, pet, vehicle, or thing entity.

    ``enrolled_photos`` is the canonical reference list for every entity type.
    ``enrolled_faces`` is a compatibility alias kept for pre-#286 callers and
    the legacy ``enrolled_faces_json`` column.
    """

    id: str
    name: str
    member_type: str = "resident"  # "resident", "pet", "vehicle", "thing"
    species: str | None = None
    enrolled_photos: list[str | dict[str, Any]] = field(default_factory=list)
    notification_targets: list[str] = field(default_factory=list)
    attributes: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __init__(
        self,
        id: str,
        name: str,
        member_type: str = "resident",
        species: str | None = None,
        enrolled_photos: list[str | dict[str, Any]] | None = None,
        notification_targets: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        *,
        enrolled_faces: list[str | dict[str, Any]] | None = None,
    ) -> None:
        self.id = id
        self.name = name
        self.member_type = member_type
        self.species = species
        if enrolled_photos is None:
            enrolled_photos = enrolled_faces
        self.enrolled_photos = list(enrolled_photos or [])
        self.notification_targets = list(notification_targets or [])
        self.attributes = dict(attributes or {})
        self.created_at = created_at or datetime.now(UTC)
        self.updated_at = updated_at or datetime.now(UTC)

    @property
    def enrolled_faces(self) -> list[str | dict[str, Any]]:
        """Legacy alias for :attr:`enrolled_photos`."""
        return self.enrolled_photos

    @enrolled_faces.setter
    def enrolled_faces(self, value: list[str | dict[str, Any]]) -> None:
        self.enrolled_photos = list(value or [])


def _reference_list(dict_row: dict[str, Any]) -> list[str | dict[str, Any]]:
    """Prefer the canonical photo column, falling back to the legacy face column."""
    raw = dict_row.get("enrolled_photos_json")
    if raw is None:
        raw = dict_row.get("enrolled_faces_json") or "[]"
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    refs: list[str | dict[str, Any]] = []
    for item in parsed:
        if isinstance(item, str):
            stripped = item.strip()
            if stripped:
                refs.append(stripped)
        elif isinstance(item, dict):
            path = item.get("path")
            if isinstance(path, str) and path.strip():
                refs.append(dict(item))
    return refs


def _row_to_member(row: sqlite3.Row) -> HouseholdMember:
    """Convert database row to HouseholdMember entity."""
    created = datetime.fromisoformat(row["created_at"])
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    updated = datetime.fromisoformat(row["updated_at"])
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)

    row_dict = dict(row)
    attributes: dict[str, Any] = {}
    if "attributes_json" in row_dict and row_dict["attributes_json"]:
        try:
            attributes = json.loads(row_dict["attributes_json"])
        except Exception:
            attributes = {}

    return HouseholdMember(
        id=row["id"],
        name=row["name"],
        member_type=row["member_type"],
        species=row["species"],
        enrolled_photos=_reference_list(row_dict),
        notification_targets=json.loads(row["notification_targets_json"]),
        attributes=attributes,
        created_at=created,
        updated_at=updated,
    )


class HouseholdMembersRepository:
    """Repository for household members (residents, pets, vehicles, things) persistence."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        connection_manager: SqliteConnectionManager | None = None,
    ) -> None:
        self._manager = connection_manager or SqliteConnectionManager(db_path=db_path)

    async def save(self, member: HouseholdMember) -> None:
        """Persist or update household member."""

        def _write(conn: sqlite3.Connection) -> None:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO household_members (
                    id, member_type, name, species, enrolled_faces_json,
                    enrolled_photos_json, notification_targets_json, attributes_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    member_type = excluded.member_type,
                    name = excluded.name,
                    species = excluded.species,
                    enrolled_faces_json = excluded.enrolled_faces_json,
                    enrolled_photos_json = excluded.enrolled_photos_json,
                    notification_targets_json = excluded.notification_targets_json,
                    attributes_json = excluded.attributes_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    member.id,
                    member.member_type,
                    member.name,
                    member.species,
                    json.dumps(member.enrolled_photos),
                    json.dumps(member.enrolled_photos),
                    json.dumps(member.notification_targets),
                    json.dumps(member.attributes),
                    member.created_at.isoformat(),
                    member.updated_at.isoformat(),
                ),
            )

        await self._manager.execute_write(_write)

    async def add_member(self, member: HouseholdMember) -> None:
        """Alias for save."""
        await self.save(member)

    async def get_by_id(self, member_id: str) -> HouseholdMember | None:
        """Retrieve household member by ID."""

        def _read(conn: sqlite3.Connection) -> HouseholdMember | None:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM household_members WHERE id = ?;", (member_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            return _row_to_member(row)

        return await self._manager.execute_read(_read)

    async def get_member(self, member_id: str) -> HouseholdMember | None:
        """Alias for get_by_id."""
        return await self.get_by_id(member_id)

    async def list_members(self, member_type: str | None = None) -> list[HouseholdMember]:
        """List household members, optionally filtered by member_type ('resident' or 'pet')."""

        def _read(conn: sqlite3.Connection) -> list[HouseholdMember]:
            cursor = conn.cursor()
            if member_type is not None:
                cursor.execute(
                    "SELECT * FROM household_members WHERE member_type = ? ORDER BY name ASC;",
                    (member_type,),
                )
            else:
                cursor.execute("SELECT * FROM household_members ORDER BY name ASC;")
            return [_row_to_member(row) for row in cursor.fetchall()]

        return await self._manager.execute_read(_read)

    async def delete(self, member_id: str) -> bool:
        """Delete household member by ID."""

        def _write(conn: sqlite3.Connection) -> bool:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM household_members WHERE id = ?;", (member_id,))
            return cursor.rowcount > 0

        return await self._manager.execute_write(_write)

    async def delete_member(self, member_id: str) -> bool:
        """Alias for delete."""
        return await self.delete(member_id)
