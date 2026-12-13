"""In-memory saved-search repository for tests and in-memory installs."""

from __future__ import annotations

from copy import deepcopy

from lookout.domain.saved_searches import (
    DuplicateSavedSearchNameError,
    SavedEventSearch,
    saved_search_name_key,
)


class InMemorySavedSearchRepository:
    """Mirror SQLite ordering, uniqueness and deep-copy semantics in memory."""

    def __init__(self) -> None:
        self._searches: dict[str, SavedEventSearch] = {}

    def _ordered(self) -> list[SavedEventSearch]:
        return [
            deepcopy(search)
            for search in sorted(
                self._searches.values(),
                key=lambda item: (saved_search_name_key(item.name), item.id),
            )
        ]

    def _has_name(self, name: str, *, exclude_id: str | None = None) -> bool:
        key = saved_search_name_key(name)
        return any(
            saved_search_name_key(search.name) == key and search.id != exclude_id
            for search in self._searches.values()
        )

    async def list_saved_searches(self) -> list[SavedEventSearch]:
        """Return every search in casefolded name order."""
        return self._ordered()

    async def get_saved_search(self, search_id: str) -> SavedEventSearch | None:
        """Retrieve one search by ID."""
        search = self._searches.get(search_id)
        return deepcopy(search) if search is not None else None

    async def create_saved_search(self, search: SavedEventSearch) -> SavedEventSearch:
        """Insert a new search; a case-insensitive duplicate name is refused."""
        if search.id in self._searches or self._has_name(search.name):
            raise DuplicateSavedSearchNameError(
                f"A saved search named {search.name!r} already exists"
            )
        self._searches[search.id] = deepcopy(search)
        return deepcopy(search)

    async def update_saved_search(self, search: SavedEventSearch) -> SavedEventSearch | None:
        """Replace one search; ``None`` when the ID is unknown."""
        if search.id not in self._searches:
            return None
        if self._has_name(search.name, exclude_id=search.id):
            raise DuplicateSavedSearchNameError(
                f"A saved search named {search.name!r} already exists"
            )
        self._searches[search.id] = deepcopy(search)
        return deepcopy(search)

    async def delete_saved_search(self, search_id: str) -> bool:
        """Delete one search by ID."""
        return self._searches.pop(search_id, None) is not None
