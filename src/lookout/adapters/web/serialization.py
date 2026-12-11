"""Serialization helpers for domain entities in web API responses."""

from typing import Any

from lookout.domain.copy import describe_event, matched_entity_types
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
)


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
        "timestamp": prov.timestamp.isoformat(),
    }


def serialize_event(event: CameraEvent) -> dict[str, Any]:
    """Serialize CameraEvent aggregate root to JSON-compatible dictionary."""
    media_uri = event.media_uri
    snapshot_uri = event.snapshot_uri or f"/media/{event.camera_id}/{event.id}.jpg"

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
        "metadata": event.metadata,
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
