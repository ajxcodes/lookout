"""REST endpoints for installation-scoped named event searches.

The routes are pure CRUD over a separate repository and never read or write an
event row. Applying a saved search happens entirely in the viewer through the
unchanged ``api/events`` parameters, so filter equivalence is structural.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from lookout.domain.saved_searches import (
    DuplicateSavedSearchNameError,
    SavedEventSearch,
    SavedSearchError,
    SavedSearchFilters,
    duplicated_saved_search,
    new_saved_search,
    normalize_saved_search_name,
    renamed_saved_search,
    saved_search_name_key,
)
from lookout.ports.egress import SavedSearchRepositoryPort

router = APIRouter(tags=["saved-searches"])

_DUPLICATE_SUFFIX_LIMIT = 100


class _StrictModel(BaseModel):
    """Base request model that rejects unknown fields."""

    model_config = ConfigDict(extra="forbid")


class CreateSavedSearchRequest(_StrictModel):
    """Create one named search from canonical filter JSON."""

    name: str
    filters: dict[str, Any]


class UpdateSavedSearchRequest(_StrictModel):
    """Rename and/or replace the filters of an existing search."""

    name: str | None = None
    filters: dict[str, Any] | None = Field(default=None)


class DuplicateSavedSearchRequest(_StrictModel):
    """Optionally name the duplicate; otherwise a ``(copy)`` suffix is used."""

    name: str | None = None


def _repository(request: Request) -> SavedSearchRepositoryPort:
    repository = getattr(request.app.state, "saved_searches", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Saved searches are unavailable")
    return cast(SavedSearchRepositoryPort, repository)


def _parse_filters(payload: dict[str, Any]) -> SavedSearchFilters:
    try:
        return SavedSearchFilters.from_dict(payload)
    except SavedSearchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _parse_name(value: str) -> str:
    try:
        return normalize_saved_search_name(value)
    except SavedSearchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _get_or_404(repository: SavedSearchRepositoryPort, search_id: str) -> SavedEventSearch:
    search = await repository.get_saved_search(search_id)
    if search is None:
        raise HTTPException(status_code=404, detail=f"Saved search '{search_id}' not found")
    return search


def _duplicate_candidate(base: str, suffix: str) -> str:
    """Append a suffix while keeping the 80-character cap."""
    if not suffix:
        return base
    room = max(1, 80 - len(suffix))
    return f"{base[:room]}{suffix}"


async def _next_duplicate_name(
    repository: SavedSearchRepositoryPort,
    search: SavedEventSearch,
    requested: str | None,
) -> str:
    if requested is not None:
        return _parse_name(requested)

    existing = {saved_search_name_key(item.name) for item in await repository.list_saved_searches()}
    candidate = _duplicate_candidate(search.name, " (copy)")
    if saved_search_name_key(candidate) not in existing:
        return candidate
    for index in range(2, _DUPLICATE_SUFFIX_LIMIT + 1):
        candidate = _duplicate_candidate(search.name, f" (copy {index})")
        if saved_search_name_key(candidate) not in existing:
            return candidate
    raise HTTPException(status_code=409, detail="Too many copies of this saved search")


@router.get("/saved-searches")
async def list_saved_searches(request: Request) -> dict[str, Any]:
    """Return every saved search in case-insensitive name order."""
    repository = _repository(request)
    searches = await repository.list_saved_searches()
    return {"searches": [search.to_dict() for search in searches]}


@router.post("/saved-searches")
async def create_saved_search(request: Request, body: CreateSavedSearchRequest) -> dict[str, Any]:
    """Create a named search from canonical filter JSON."""
    repository = _repository(request)
    filters = _parse_filters(body.filters)
    name = _parse_name(body.name)
    try:
        search = await repository.create_saved_search(new_saved_search(name, filters))
    except DuplicateSavedSearchNameError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return search.to_dict()


@router.put("/saved-searches/{search_id}")
async def update_saved_search(
    search_id: str, request: Request, body: UpdateSavedSearchRequest
) -> dict[str, Any]:
    """Rename and/or replace the filters of an existing search."""
    if body.name is None and body.filters is None:
        raise HTTPException(status_code=422, detail="Supply a name or filters to update")
    repository = _repository(request)
    search = await _get_or_404(repository, search_id)
    if body.filters is not None:
        search = SavedEventSearch(
            id=search.id,
            name=search.name,
            filters=_parse_filters(body.filters),
            created_at=search.created_at,
            updated_at=datetime.now(UTC),
        )
    if body.name is not None:
        try:
            search = renamed_saved_search(search, body.name)
        except SavedSearchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        updated = await repository.update_saved_search(search)
    except DuplicateSavedSearchNameError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Saved search '{search_id}' not found")
    return updated.to_dict()


@router.post("/saved-searches/{search_id}/duplicate")
async def duplicate_saved_search(
    search_id: str, request: Request, body: DuplicateSavedSearchRequest | None = None
) -> dict[str, Any]:
    """Copy a search into a new ID; the source record is never mutated."""
    repository = _repository(request)
    search = await _get_or_404(repository, search_id)
    requested = body.name if body is not None else None
    name = await _next_duplicate_name(repository, search, requested)
    try:
        duplicate = await repository.create_saved_search(duplicated_saved_search(search, name))
    except DuplicateSavedSearchNameError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return duplicate.to_dict()


@router.delete("/saved-searches/{search_id}")
async def delete_saved_search(search_id: str, request: Request) -> dict[str, Any]:
    """Delete one saved search."""
    repository = _repository(request)
    if not await repository.delete_saved_search(search_id):
        raise HTTPException(status_code=404, detail=f"Saved search '{search_id}' not found")
    return {"deleted": True}


@router.get("/saved-searches/{search_id}/share")
async def share_saved_search(search_id: str, request: Request) -> dict[str, Any]:
    """Return the canonical self-contained query and unknown-camera warnings."""
    repository = _repository(request)
    search = await _get_or_404(repository, search_id)
    query = search.filters.to_query_string()

    config = getattr(request.app.state, "config", None)
    warnings: list[dict[str, str]] = []
    if config is not None:
        known = {
            str(getattr(camera, "id", "") or "") for camera in getattr(config, "cameras", []) or []
        }
        known.discard("")
        for camera_id in search.filters.camera_ids:
            if camera_id not in known:
                warnings.append({"code": "unknown_camera", "camera_id": camera_id})

    return {"query": query, "path": f"?{query}", "warnings": warnings}


__all__ = [
    "CreateSavedSearchRequest",
    "DuplicateSavedSearchRequest",
    "UpdateSavedSearchRequest",
    "router",
]
