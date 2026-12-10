"""REST API endpoints for event queries, single event lookup, deletion, and SSE streaming."""

import asyncio
import base64
import contextlib
import logging
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from lookout.adapters.web.broadcast import SSEBroadcastHub
from lookout.adapters.web.serialization import serialize_event
from lookout.domain.event_filters import (
    EventFilterError,
    EventFilterSpec,
    counts_by_chip,
    resolve_event_filter,
)
from lookout.ports.egress import EventRepositoryPort

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])


def _resolve_filter_or_400(
    filter_key: str | None,
    category: str | None,
    min_threat: int | None,
) -> EventFilterSpec:
    """Resolve the request filter vocabulary, mapping domain errors to HTTP 400."""
    try:
        return resolve_event_filter(filter_key, category, min_threat)
    except EventFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _parse_start_time(start_time: str | None) -> datetime | None:
    dt_start: datetime | None = None
    if start_time:
        with contextlib.suppress(ValueError):
            dt_start = datetime.fromisoformat(start_time)
    return dt_start


def _parse_end_time(end_time: str | None) -> datetime | None:
    dt_end: datetime | None = None
    if end_time:
        with contextlib.suppress(ValueError):
            dt_end = datetime.fromisoformat(end_time)
    return dt_end


@router.get("/events")
async def list_events(
    request: Request,
    camera_id: str | None = Query(None, description="Filter by camera ID"),
    camera_ids: Annotated[
        list[str] | None, Query(description="Filter by repeated camera IDs")
    ] = None,
    category: str | None = Query(None, description="Filter by event category or chip alias"),
    filter_key: str | None = Query(None, alias="filter", description="Viewer filter chip token"),
    min_threat: int | None = Query(None, description="Minimum threat level (0-4)"),
    start_time: str | None = Query(None, description="ISO format start datetime"),
    end_time: str | None = Query(None, description="ISO format end datetime"),
    query: str | None = Query(None, description="Full text search query"),
    zone_id: str | None = Query(None, description="Spatial zone identifier"),
    entity: str | None = Query(None, description="Entity name or identifier"),
    limit: int = Query(50, ge=1, le=500, description="Page size limit"),
    offset: int = Query(0, ge=0, description="Offset for pagination"),
) -> dict[str, Any]:
    """Retrieve filtered, paginated camera events."""
    repo: EventRepositoryPort = request.app.state.repository
    spec = _resolve_filter_or_400(filter_key, category, min_threat)

    dt_start = _parse_start_time(start_time)
    dt_end = _parse_end_time(end_time)

    categories = list(spec.categories) if spec.categories is not None else None
    exclude_categories = list(spec.exclude_categories) or None
    metadata_kinds = list(spec.metadata_kinds) or None

    events = await repo.find(
        camera_id=camera_id,
        camera_ids=camera_ids or None,
        categories=categories,
        exclude_categories=exclude_categories,
        metadata_kinds=metadata_kinds,
        min_threat=spec.min_threat,
        start_time=dt_start,
        end_time=dt_end,
        query=query,
        limit=limit,
        offset=offset,
        zone_id=zone_id,
        entity=entity,
    )
    total = await repo.count(
        camera_id=camera_id,
        camera_ids=camera_ids or None,
        categories=categories,
        exclude_categories=exclude_categories,
        metadata_kinds=metadata_kinds,
        min_threat=spec.min_threat,
        start_time=dt_start,
        end_time=dt_end,
        query=query,
        zone_id=zone_id,
        entity=entity,
    )
    return {
        "events": [serialize_event(e) for e in events],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/events/counts")
async def count_events(
    request: Request,
    camera_id: str | None = Query(None, description="Filter by camera ID"),
    camera_ids: Annotated[
        list[str] | None, Query(description="Filter by repeated camera IDs")
    ] = None,
    start_time: str | None = Query(None, description="ISO format start datetime"),
    end_time: str | None = Query(None, description="ISO format end datetime"),
    query: str | None = Query(None, description="Full text search query"),
    zone_id: str | None = Query(None, description="Spatial zone identifier"),
    entity: str | None = Query(None, description="Entity name or identifier"),
) -> dict[str, Any]:
    """Return per-chip membership counts for the current scope.

    Counts ignore the active chip by contract: the caller is not asked to send
    one. Rows overlap (``doorbell``/``threat``), so ``all`` is not the sum of
    the remaining chips; ``scope_total`` is the unfiltered scope total.
    """
    repo: EventRepositoryPort = request.app.state.repository
    summary = await repo.count_summary(
        camera_id=camera_id,
        camera_ids=camera_ids or None,
        start_time=_parse_start_time(start_time),
        end_time=_parse_end_time(end_time),
        query=query,
        zone_id=zone_id,
        entity=entity,
    )
    return {"counts": counts_by_chip(summary), "scope_total": summary.total}


@router.get("/events/stream")
async def stream_events(
    request: Request,
    category: str | None = Query(None, description="Filter by event category or chip alias"),
    filter_key: str | None = Query(None, alias="filter", description="Viewer filter chip token"),
    min_threat: int | None = Query(None, description="Minimum threat level (0-4)"),
) -> StreamingResponse:
    """Server-Sent Events endpoint streaming real-time live events to web clients."""
    hub: SSEBroadcastHub = request.app.state.broadcast_hub
    spec = _resolve_filter_or_400(filter_key, category, min_threat)
    queue = await hub.subscribe(lambda payload: spec.matches_payload(payload))

    async def sse_generator() -> AsyncGenerator[str, None]:
        try:
            yield ": connected\n\n"
            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield message
                except TimeoutError:
                    yield ": ping\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            pass
        finally:
            await hub.unsubscribe(queue)

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/events/{event_id}")
async def get_event(event_id: str, request: Request) -> dict[str, Any]:
    """Retrieve full details of a single event by ID."""
    repo: EventRepositoryPort = request.app.state.repository
    event = await repo.get_by_id(event_id)
    if event is None:
        clean_id = event_id.rsplit(".", 1)[0] if "." in event_id else event_id
        recent = await repo.find(limit=250)
        for cand in recent:
            if (
                cand.id == clean_id
                or (cand.snapshot_uri and clean_id in cand.snapshot_uri)
                or (cand.media_uri and clean_id in cand.media_uri)
            ):
                event = cand
                break
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
    return serialize_event(event)


@router.delete("/events/{event_id}")
async def delete_event(event_id: str, request: Request) -> dict[str, Any]:
    """Delete an event by ID."""
    repo: EventRepositoryPort = request.app.state.repository
    deleted = await repo.delete(event_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")
    return {"deleted": True, "event_id": event_id}


@router.post("/events/{event_id}/enrich")
async def enrich_event(event_id: str, request: Request) -> dict[str, Any]:
    """Trigger background or immediate multi-frame video clip enrichment for an event."""
    repo: EventRepositoryPort = request.app.state.repository
    service = getattr(request.app.state, "event_service", None)
    if service is None:
        from lookout.domain.service import EventProcessingService

        service = EventProcessingService(repository=repo)

    frames: list[bytes] = []
    try:
        body = await request.json()
        raw_frames: list[Any] = []
        if isinstance(body, list):
            raw_frames = body
        elif isinstance(body, dict):
            raw_frames = body.get("frames") or body.get("frame_samples") or []

        for item in raw_frames:
            if isinstance(item, bytes):
                frames.append(item)
            elif isinstance(item, str):
                if item.startswith("data:"):
                    try:
                        _, encoded = item.split(",", 1)
                        frames.append(base64.b64decode(encoded))
                        continue
                    except Exception:
                        pass
                if " " in item or "\n" in item:
                    frames.append(item.encode("utf-8"))
                else:
                    try:
                        frames.append(base64.b64decode(item, validate=True))
                    except Exception:
                        frames.append(item.encode("utf-8"))
    except Exception:
        # Request body may be empty or not JSON
        pass

    updated = await service.enrich_event_from_media(event_id, frames)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")

    return serialize_event(updated)


@router.post("/events/{event_id}/bookmark")
async def bookmark_event(event_id: str, request: Request) -> dict[str, Any]:
    """Toggle or set bookmark status on a camera event to protect it from eviction."""
    repo: EventRepositoryPort = request.app.state.repository
    bookmarked = True
    try:
        body = await request.json()
        if isinstance(body, dict) and "bookmarked" in body:
            bookmarked = bool(body["bookmarked"])
    except Exception:
        pass

    event = await repo.get_by_id(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event '{event_id}' not found")

    if hasattr(repo, "bookmark_event"):
        await repo.bookmark_event(event_id, bookmarked=bookmarked)
    else:
        event.bookmarked = bookmarked
        event.metadata["bookmarked"] = bookmarked
        await repo.save(event)

    return {"status": "ok", "event_id": event_id, "bookmarked": bookmarked}
