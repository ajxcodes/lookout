"""Serialization helpers for domain entities in web API responses."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request

from lookout.adapters.web.entity_catalog import build_reference_index, references_for_event
from lookout.adapters.web.media_bounds import DurationProbe, resolve_story_media_bounds
from lookout.domain.audio import explain_audio_unavailable
from lookout.domain.copy import describe_event, matched_entity_types
from lookout.domain.match_explanation import public_payload
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
)
from lookout.domain.story_bounds import clamp_story_to_media
from lookout.domain.story_corrections import StoryCorrectionRecord, apply_story_corrections
from lookout.media_paths import reference_media_url


def serialize_bounding_box(box: BoundingBox) -> dict[str, Any]:
    """Serialize BoundingBox dataclass to dictionary."""
    return {
        "label": box.label,
        "confidence": box.confidence,
        "x_min": box.x_min,
        "y_min": box.y_min,
        "x_max": box.x_max,
        "y_max": box.y_max,
        "entity_id": box.entity_id,
        "entity_name": box.entity_name,
    }


def serialize_metrics(metrics: DetectionMetrics) -> dict[str, Any]:
    """Serialize DetectionMetrics dataclass to dictionary."""
    return {
        "confidence": metrics.confidence,
        "bounding_boxes": [serialize_bounding_box(b) for b in metrics.bounding_boxes],
        "audio_decibels": metrics.audio_decibels,
        "duration_seconds": metrics.duration_seconds,
        "total_latency_ms": metrics.total_latency_ms,
        "tracked_entities": metrics.tracked_entities,
        "posture_telemetry": metrics.posture_telemetry,
        "zone_id": metrics.zone_id,
    }


def serialize_provenance(prov: InferenceProvenance) -> dict[str, Any]:
    """Serialize InferenceProvenance dataclass to dictionary."""
    return {
        "provider": prov.provider,
        "model_name": prov.model_name,
        "latency_ms": prov.latency_ms,
        "confidence": prov.confidence,
        "tokens_used": prov.tokens_used,
        "raw_output": prov.raw_output,
        "summary": prov.summary,
        "timestamp": prov.timestamp.isoformat(),
    }


def serialize_event(event: CameraEvent) -> dict[str, Any]:
    """Serialize CameraEvent aggregate root to JSON-compatible dictionary."""
    media_uri = event.media_uri
    snapshot_uri = event.snapshot_uri or None
    raw_metadata = event.metadata if isinstance(event.metadata, dict) else {}
    # The explanation is the only identity-decision surface; the raw stored key
    # never leaks into the serialized metadata.
    metadata = (
        {key: value for key, value in raw_metadata.items() if key != "identity_match"}
        if "identity_match" in raw_metadata
        else raw_metadata
    )
    gif_meta = metadata.get("gif_uri")
    gif_url = event.gif_url or (gif_meta if isinstance(gif_meta, str) and gif_meta else None)

    return {
        "id": event.id,
        "camera_id": event.camera_id,
        "timestamp": event.timestamp.isoformat(),
        "category": event.category.value,
        "threat_level": int(event.threat_level),
        "summary": describe_event(event),
        "metrics": serialize_metrics(event.metrics),
        "provenance": [serialize_provenance(p) for p in event.provenance],
        "resident_id": event.resident_id,
        "pet_id": event.pet_id,
        "media_uri": media_uri,
        "clip_url": media_uri,
        "snapshot_uri": snapshot_uri,
        "snapshot_url": snapshot_uri,
        "gif_url": gif_url,
        "metadata": metadata,
        "match_explanation": public_payload(raw_metadata.get("identity_match")),
        "audio": event.metadata.get("audio_classification"),
        "audio_state": event.metadata.get("audio_state"),
        "audio_reason": raw_metadata.get("audio_reason"),
        "audio_explanation": explain_audio_unavailable(raw_metadata.get("audio_reason")),
        "pet_vocalization": bool(
            (event.metadata.get("audio_classification") or {}).get("pet_vocalization")
        ),
        "notification_delivery": list(event.metadata.get("notification_delivery") or []),
        "duration": float(event.metrics.duration_seconds or 0.0),
        "is_manual_capture": bool(
            event.category == EventCategory.MANUAL_CAPTURE
            or (isinstance(event.metadata, dict) and event.metadata.get("kind") == "manual_capture")
        ),
        "zone_id": event.zone_id,
        "vehicle_id": event.vehicle_id,
        "matched_entities": event.matched_entities,
        "matched_entity_types": matched_entity_types(event),
        "is_threat": event.is_threat(),
        "has_resident": event.has_resident(),
        "has_pet": event.has_pet(),
        "has_vehicle": event.has_vehicle(),
        "is_pet_elimination": event.is_pet_elimination(),
        "bookmarked": bool(event.bookmarked or event.metadata.get("bookmarked", False)),
        "storage_tier": event.metadata.get("storage_tier", "local"),
        "story": event.metadata.get("story"),
        "pass2": event.metadata.get("pass2"),
        "scene_id": event.metadata.get("scene_id"),
        "corrected": bool(event.metadata.get("corrected", False)),
    }


def _enrich_match_explanation(
    explanation: Any,
    *,
    media_dir: str | Path | None,
    reference_index: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Verify each matched reference against the media root for a read payload.

    The stored explanation is already allowlisted; this only upgrades an
    acceptable ``/media/`` hint to a servable URL after confirming the file
    exists inside the media root, and otherwise falls back to the catalog
    index's first servable photo. Rejected boxes always get ``None``.
    """
    if not isinstance(explanation, dict):
        return None
    by_id: dict[str, Any] = (reference_index or {}).get("by_id") or {}
    payload = dict(explanation)
    boxes: list[dict[str, Any]] = []
    for raw in payload.get("boxes") or []:
        if not isinstance(raw, dict):
            continue
        box = dict(raw)
        entity_id = box.get("entity_id")
        if box.get("status") == "matched" and isinstance(entity_id, str) and entity_id:
            reference: str | None = None
            hint = box.get("reference")
            if media_dir is not None and isinstance(hint, str):
                reference = reference_media_url(media_dir, entity_id, hint)
            record = by_id.get(entity_id) or {}
            if reference is None:
                reference = record.get("photo")
            box["reference"] = reference
            box["catalog_url"] = f"api/entities/{quote(entity_id, safe='')}"
        else:
            box["reference"] = None
        boxes.append(box)
    payload["boxes"] = boxes
    return payload


def _verified_reference_hints(explanation: dict[str, Any] | None) -> dict[str, str]:
    """Collect the verified reference each matched entity actually used."""
    hints: dict[str, str] = {}
    if not isinstance(explanation, dict):
        return hints
    for box in explanation.get("boxes") or []:
        if not isinstance(box, dict) or box.get("status") != "matched":
            continue
        entity_id = box.get("entity_id")
        reference = box.get("reference")
        if isinstance(entity_id, str) and entity_id and isinstance(reference, str) and reference:
            hints.setdefault(entity_id, reference)
    return hints


async def serialize_event_for_read(
    event: CameraEvent,
    *,
    media_dir: str | Path | None,
    duration_probe: DurationProbe | None = None,
    reference_index: dict[str, Any] | None = None,
    corrections: Sequence[StoryCorrectionRecord] = (),
) -> dict[str, Any]:
    """Serialize an event, projecting a stored story onto its real media bounds.

    The stored row is never mutated: the story is deep-copied by the correction
    overlay and by :func:`clamp_story_to_media`, and the response metadata is a
    shallow copy whose ``story`` points at that projection. With no corrections
    the existing clamp-only path is unchanged; the read payload always carries
    ``story_corrections`` (empty for an uncorrected event).
    """
    payload = serialize_event(event)
    explanation = _enrich_match_explanation(
        payload.get("match_explanation"),
        media_dir=media_dir,
        reference_index=reference_index,
    )
    payload["match_explanation"] = explanation
    payload["matched_references"] = references_for_event(
        event,
        reference_index or {},
        photo_hints=_verified_reference_hints(explanation),
    )
    payload["story_corrections"] = [record.to_dict() for record in corrections]
    story = payload.get("story")
    if not isinstance(story, dict):
        return payload

    overlaid = apply_story_corrections(story, corrections) if corrections else None
    bounds = await resolve_story_media_bounds(
        event,
        media_dir,
        duration_probe,
        stored_window=story.get("window") or event.metadata.get("window"),
    )
    if bounds is None:
        if overlaid is not None:
            _apply_story_projection(payload, overlaid)
        return payload

    projected = clamp_story_to_media(overlaid if overlaid is not None else story, bounds)
    if overlaid is None and projected == story:
        return payload

    _apply_story_projection(payload, projected)
    return payload


def _apply_story_projection(payload: dict[str, Any], story: dict[str, Any]) -> None:
    """Point both the top-level and metadata story at the read projection."""
    payload["story"] = story
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        payload["metadata"] = {**metadata, "story": story}


async def corrections_by_event(
    repository: Any,
    event_ids: Sequence[str],
) -> dict[str, list[StoryCorrectionRecord]]:
    """Batch-load corrections for a response, grouped by event ID."""
    unique_ids = list(dict.fromkeys(str(event_id) for event_id in event_ids))
    if repository is None or not unique_ids:
        return {}
    if not hasattr(repository, "list_story_corrections"):
        return {}
    records = await repository.list_story_corrections(event_ids=unique_ids, limit=None)
    grouped: dict[str, list[StoryCorrectionRecord]] = {}
    for record in records:
        grouped.setdefault(record.event_id, []).append(record)
    return grouped


async def serialize_events_for_read(
    events: Iterable[CameraEvent],
    *,
    media_dir: str | Path | None,
    duration_probe: DurationProbe | None = None,
    concurrency: int = 4,
    reference_index: dict[str, Any] | None = None,
    corrections_by_event_id: Mapping[str, Sequence[StoryCorrectionRecord]] | None = None,
) -> list[dict[str, Any]]:
    """Serialize many events, bounding parallel probe work on list responses."""
    semaphore = asyncio.Semaphore(max(1, concurrency))
    corrections = corrections_by_event_id or {}

    async def _one(event: CameraEvent) -> dict[str, Any]:
        async with semaphore:
            return await serialize_event_for_read(
                event,
                media_dir=media_dir,
                duration_probe=duration_probe,
                reference_index=reference_index,
                corrections=corrections.get(event.id, ()),
            )

    return list(await asyncio.gather(*(_one(event) for event in events)))


async def serialize_request_event(request: Request, event: CameraEvent) -> dict[str, Any]:
    """Serialize one event for a route, reading the probe from app state."""
    reference_index = await build_reference_index(request.app)
    grouped = await corrections_by_event(getattr(request.app.state, "repository", None), [event.id])
    return await serialize_event_for_read(
        event,
        media_dir=getattr(request.app.state, "media_dir", None),
        duration_probe=getattr(request.app.state, "media_duration_probe", None),
        reference_index=reference_index,
        corrections=grouped.get(event.id, ()),
    )


async def serialize_request_events(
    request: Request, events: Iterable[CameraEvent]
) -> list[dict[str, Any]]:
    """Serialize many events for a route, building the reference index once."""
    event_list = list(events)
    reference_index = await build_reference_index(request.app)
    grouped = await corrections_by_event(
        getattr(request.app.state, "repository", None),
        [event.id for event in event_list],
    )
    return await serialize_events_for_read(
        event_list,
        media_dir=getattr(request.app.state, "media_dir", None),
        duration_probe=getattr(request.app.state, "media_duration_probe", None),
        reference_index=reference_index,
        corrections_by_event_id=grouped,
    )
