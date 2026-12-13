"""Operator correction endpoints over rule-derived story actions.

Corrections are an overlay: every response carries the corrected story and the
audit records, and no handler ever writes ``event.metadata["story"]``. The
stored story stays immutable so the model output can always be re-audited.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, cast

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from lookout.adapters.web.media_bounds import resolve_story_media_bounds
from lookout.adapters.web.routes.cameras import _require_optional_api_key
from lookout.adapters.web.serialization import serialize_request_event
from lookout.domain.story_corrections import (
    StoryCorrectionConflict,
    StoryCorrectionError,
    StoryCorrectionKind,
    StoryCorrectionRecord,
    build_false_record,
    build_missed_record,
    ensure_unique_false,
)
from lookout.ports.egress import EventRepositoryPort, StoryCorrectionPort

router = APIRouter(tags=["story-corrections"])


class _CorrectionRepository(EventRepositoryPort, StoryCorrectionPort, Protocol):
    """The composed repository surface the correction routes require."""


class StoryCorrectionRequest(BaseModel):
    """One operator disposition over a story action."""

    kind: str = Field(..., description="false or missed")
    action: str | None = Field(None, description="Stored action being marked false")
    at: datetime | None = Field(None, description="Action instant (or missed instant)")
    track_id: str = Field("", description="Stored track ID for a false mark")
    entity: str = Field("", description="Entity label for a missed action")
    action_index: int | None = Field(None, description="Stored timeline index")
    expected_action: str | None = Field(None, description="Expected action for a missed report")
    note: str = Field("", description="Optional operator note")
    reviewer: str = Field("local", description="Operator-supplied reviewer label")


def _repository(request: Request) -> _CorrectionRepository:
    return cast(_CorrectionRepository, request.app.state.repository)


async def _effective_span(
    request: Request, event: Any, story: dict[str, Any]
) -> tuple[datetime, datetime] | None:
    """Return the media-bound span the story is projected onto, if known."""
    bounds = await resolve_story_media_bounds(
        event,
        getattr(request.app.state, "media_dir", None),
        getattr(request.app.state, "media_duration_probe", None),
        stored_window=story.get("window") or event.metadata.get("window"),
    )
    if bounds is None:
        return None
    return bounds.start, bounds.end


async def _overlay_response(request: Request, event: Any) -> dict[str, Any]:
    """Serialize the event with its corrections and return the overlay payload."""
    payload = await serialize_request_event(request, event)
    return {
        "story": payload.get("story"),
        "story_corrections": payload.get("story_corrections") or [],
    }


@router.post("/events/{event_id}/story-corrections")
async def create_story_correction(
    event_id: str, request: Request, body: StoryCorrectionRequest
) -> dict[str, Any]:
    """Record a false or missed disposition and return the corrected overlay."""
    _require_optional_api_key(request)
    repo = _repository(request)
    event = await repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")

    story = event.metadata.get("story")
    if not isinstance(story, dict):
        raise HTTPException(status_code=400, detail="Event has no stored story to correct")

    try:
        kind = StoryCorrectionKind(str(body.kind).strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Unknown correction kind: {body.kind}"
        ) from exc

    try:
        if kind is StoryCorrectionKind.FALSE:
            if not body.action:
                raise StoryCorrectionError("A false correction needs the action to mark")
            record = build_false_record(
                event_id=event.id,
                camera_id=event.camera_id,
                story=story,
                action=body.action,
                at=body.at,
                track_id=body.track_id,
                entity=body.entity,
                action_index=body.action_index,
                note=body.note,
                reviewer=body.reviewer,
            )
            existing = await repo.list_story_corrections(event_id=event.id, limit=None)
            ensure_unique_false(existing, record)
        else:
            if body.expected_action is None:
                raise StoryCorrectionError("A missed correction needs expected_action")
            if body.at is None:
                raise StoryCorrectionError("A missed correction needs a timestamp")
            record = build_missed_record(
                event_id=event.id,
                camera_id=event.camera_id,
                story=story,
                expected_action=body.expected_action,
                at=body.at,
                entity=body.entity,
                note=body.note,
                reviewer=body.reviewer,
                bounds=await _effective_span(request, event, story),
            )
        await repo.save_story_correction(record)
    except StoryCorrectionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except StoryCorrectionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    response = await _overlay_response(request, event)
    return {"correction": record.to_dict(), **response}


@router.get("/events/{event_id}/story-corrections")
async def list_event_story_corrections(event_id: str, request: Request) -> dict[str, Any]:
    """Return every correction recorded for one event."""
    _require_optional_api_key(request)
    repo = _repository(request)
    event = await repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
    records = await repo.list_story_corrections(event_id=event_id, limit=None)
    return {
        "event_id": event_id,
        "corrections": [record.to_dict() for record in records],
        "total": len(records),
    }


@router.get("/story-corrections")
async def list_story_corrections(
    request: Request,
    event_id: str | None = Query(None, description="Filter by event ID"),
    camera_id: str | None = Query(None, description="Filter by camera ID"),
    action: str | None = Query(None, description="Filter by action"),
    kind: str | None = Query(None, description="Filter by disposition"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """Return the audit list, narrowed by event/camera/action/disposition."""
    _require_optional_api_key(request)
    repo = _repository(request)
    records = await repo.list_story_corrections(
        event_id=event_id,
        camera_id=camera_id,
        action=action,
        kind=kind,
        limit=limit,
        offset=offset,
    )
    total = await repo.count_story_corrections(
        event_id=event_id, camera_id=camera_id, action=action, kind=kind
    )
    return {
        "corrections": [record.to_dict() for record in records],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/story-corrections/summary")
async def story_correction_summary(
    request: Request,
    camera_id: str | None = Query(None, description="Filter by camera ID"),
    action: str | None = Query(None, description="Filter by action"),
) -> dict[str, Any]:
    """Return read-only false/missed counts per camera/action."""
    _require_optional_api_key(request)
    repo = _repository(request)
    counts = await repo.story_correction_counts(camera_id=camera_id, action=action)
    return {"counts": [count.to_dict() for count in counts]}


@router.delete("/story-corrections/{correction_id}")
async def delete_story_correction(correction_id: str, request: Request) -> dict[str, Any]:
    """Undo a correction and return the refreshed overlay for the same event."""
    _require_optional_api_key(request)
    repo = _repository(request)
    record: StoryCorrectionRecord | None = await repo.get_story_correction(correction_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Correction '{correction_id}' not found")
    deleted = await repo.delete_story_correction(correction_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Correction '{correction_id}' not found")

    event = await repo.get_by_id(record.event_id)
    if event is None:
        return {
            "deleted": True,
            "correction_id": correction_id,
            "event_id": record.event_id,
            "story": None,
            "story_corrections": [],
        }
    response = await _overlay_response(request, event)
    return {
        "deleted": True,
        "correction_id": correction_id,
        "event_id": record.event_id,
        **response,
    }


__all__ = [
    "StoryCorrectionRequest",
    "router",
]
