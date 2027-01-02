"""REST endpoints for operator event feedback ("Teach from Event" / false positive)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from lookout.adapters.web.event_assignment import (
    EntityAssignmentSaveError,
    assign_event_entity,
    mark_event_false_positive,
)
from lookout.adapters.web.routes.cameras import _require_optional_api_key
from lookout.adapters.web.serialization import serialize_request_event
from lookout.domain.entity_assignment import (
    AssignmentEntityNotFound,
    EntityAssignmentError,
)
from lookout.ports.egress import EventRepositoryPort

router = APIRouter(tags=["event-feedback"])


class BBoxPayload(BaseModel):
    """Normalized bounding-box coordinates supplied by the operator."""

    x_min: float
    y_min: float
    x_max: float
    y_max: float


class AssignEntityRequest(BaseModel):
    """One operator event-to-entity assignment request."""

    entity_id: str = Field(..., min_length=1, max_length=80)
    entity_type: Literal["resident", "pet", "vehicle"] | None = None
    bbox_index: int | None = Field(default=None, ge=0)
    bbox: BBoxPayload | None = None
    kind: str | None = None
    reviewer: str = Field(default="local", max_length=80)
    note: str = Field(default="", max_length=500)


class FalsePositiveRequest(BaseModel):
    """One operator false-positive mark request."""

    reason: str = Field(default="operator_marked_false_positive", max_length=200)
    note: str = Field(default="", max_length=500)
    reviewer: str = Field(default="local", max_length=80)


@router.post("/events/{event_id}/assign-entity")
async def assign_entity(
    event_id: str, request: Request, body: AssignEntityRequest
) -> dict[str, Any]:
    """Enroll a cropped detection reference for an entity and update the event."""
    _require_optional_api_key(request)
    repo: EventRepositoryPort = request.app.state.repository
    event = await repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
    try:
        bbox_payload = body.bbox.model_dump() if body.bbox is not None else None
        result = await assign_event_entity(
            request.app,
            event,
            entity_id=body.entity_id,
            entity_type=body.entity_type,
            bbox_index=body.bbox_index,
            bbox=bbox_payload,
            kind=body.kind,
            reviewer=body.reviewer,
            note=body.note,
        )
    except AssignmentEntityNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EntityAssignmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EntityAssignmentSaveError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "status": "ok",
        "event": await serialize_request_event(request, event),
        "assignment": result["assignment"],
        "audit_id": result["audit_id"],
    }


@router.post("/events/{event_id}/mark-false-positive")
async def mark_false_positive(
    event_id: str, request: Request, body: FalsePositiveRequest
) -> dict[str, Any]:
    """Mark an event false positive and persist an audit entry."""
    _require_optional_api_key(request)
    repo: EventRepositoryPort = request.app.state.repository
    event = await repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
    try:
        result = await mark_event_false_positive(
            request.app,
            event,
            reason=body.reason,
            note=body.note,
            reviewer=body.reviewer,
        )
    except EntityAssignmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EntityAssignmentSaveError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "status": "ok",
        "event": await serialize_request_event(request, event),
        "false_positive": result["false_positive"],
        "audit_id": result["audit_id"],
    }


__all__ = [
    "AssignEntityRequest",
    "BBoxPayload",
    "FalsePositiveRequest",
    "router",
]
