"""Orchestration for operator "Teach from Event" assignment and false positives.

Cropping, JPEG encoding, and reference persistence run on demand for one
crop-sized request. The event frame is decoded off the event loop in a single
``asyncio.to_thread`` call and the reference is written through the shared
entity catalog path (:func:`add_reference`) so config, members, the live
matcher, and the face gallery stay in sync.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import os
import re
import tempfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from lookout.adapters.photo_recognition import infer_reference_kind
from lookout.adapters.web.entity_catalog import (
    MAX_ENTITY_PHOTO_BYTES,
    add_reference,
    canonical_entity_ref,
    catalog_record,
    entity_photos_dir,
    remove_references_by_filename,
    sanitize_entity_id,
)
from lookout.domain.entity_assignment import (
    ASSIGNMENT_ENTITY_TYPES,
    AUDIT_ACTION_ASSIGN_ENTITY,
    AUDIT_ACTION_FALSE_POSITIVE,
    AssignmentEntityNotFound,
    EntityAssignmentError,
    apply_event_assignment,
    apply_false_positive_mark,
    bbox_payload,
    normalize_assignment_kind,
    normalize_false_positive_reason,
    normalize_note,
    normalize_reviewer,
    validate_bbox,
)
from lookout.domain.models import BoundingBox, CameraEvent
from lookout.media_paths import is_within_root, media_path_candidates

FRAME_IMAGE_SUFFIXES: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"})
MAX_FRAME_PIXELS = 24_000_000
MIN_CROP_SIDE = 16
JPEG_QUALITY = 90
_BBOX_MATCH_TOLERANCE = 1e-6


class EntityAssignmentSaveError(RuntimeError):
    """The event could not be persisted after the assignment mutation."""


def resolve_event_frame_path(event: CameraEvent, media_dir: str | Path) -> Path:
    """Return the readable snapshot/gif frame file for ``event`` inside ``media_dir``."""
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    candidates_uris: list[Any] = [event.snapshot_uri, event.gif_url, metadata.get("gif_uri")]
    for uri in candidates_uris:
        if not isinstance(uri, str) or not uri.strip():
            continue
        for candidate in media_path_candidates(uri, media_dir):
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
            except OSError:
                continue
            if candidate.suffix.lower() not in FRAME_IMAGE_SUFFIXES:
                continue
            if not is_within_root(candidate, media_dir):
                continue
            return candidate
    raise EntityAssignmentError(f"Event '{event.id}' has no readable snapshot frame to crop from")


def _crop_and_encode_frame(
    frame_path: Path,
    bbox: tuple[float, float, float, float] | None,
    event_id: str,
) -> tuple[bytes, str]:
    """Decode the frame, crop the box, infer kind, and encode bounded JPEG bytes."""
    try:
        data = frame_path.read_bytes()
    except OSError as exc:
        raise EntityAssignmentError(f"Event '{event_id}' frame is not a readable image") from exc
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_FRAME_PIXELS:
                raise EntityAssignmentError(
                    f"Event '{event_id}' frame exceeds the 24 megapixel crop limit"
                )
            image.load()
            frame = image.convert("RGB")
    except EntityAssignmentError:
        raise
    except Exception as exc:  # noqa: BLE001 - unreadable bytes are a request error
        raise EntityAssignmentError(f"Event '{event_id}' frame is not a readable image") from exc

    width, height = frame.size
    if width <= 0 or height <= 0:
        raise EntityAssignmentError(f"Event '{event_id}' frame is not a readable image")
    if bbox is None:
        left, top, right, bottom = 0, 0, width, height
    else:
        x_min, y_min, x_max, y_max = bbox
        left = max(0, min(width - 1, math.floor(x_min * width)))
        top = max(0, min(height - 1, math.floor(y_min * height)))
        right = max(left, min(width, int(round(x_max * width))))
        bottom = max(top, min(height, int(round(y_max * height))))
    crop_width = right - left
    crop_height = bottom - top
    if crop_width < MIN_CROP_SIDE or crop_height < MIN_CROP_SIDE:
        raise EntityAssignmentError(f"Bounding box crop is too small ({crop_width}x{crop_height})")
    crop = frame.crop((left, top, right, bottom))
    inferred_kind = infer_reference_kind(crop)
    buffer = BytesIO()
    crop.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    encoded = buffer.getvalue()
    if len(encoded) > MAX_ENTITY_PHOTO_BYTES:
        raise EntityAssignmentError("Cropped reference image exceeds the 15MB limit")
    return encoded, inferred_kind


def _slug_event_id(event_id: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(event_id or "")).strip("-._")
    return (slug or "event")[:60]


def _reference_filename(
    event_id: str,
    kind: str,
    bbox: tuple[float, float, float, float] | None,
) -> str:
    signature = "frame" if bbox is None else ",".join(f"{value:.6f}" for value in bbox)
    digest = hashlib.sha256(f"{event_id}:{signature}".encode()).hexdigest()[:12]
    return f"event-{_slug_event_id(event_id)}-{kind}-{digest}.jpg"


def _write_reference_file(directory: Path, filename: str, data: bytes) -> Path:
    target = directory / filename
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=str(directory), prefix=f".{filename}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    except OSError as exc:
        raise EntityAssignmentError(f"Could not write reference image '{filename}': {exc}") from exc
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _clear_photo_cache(app: Any) -> None:
    state = getattr(app, "state", None)
    service = getattr(state, "event_service", None) if state is not None else None
    matcher = getattr(service, "entity_matcher", None) if service is not None else None
    candidates = [
        getattr(matcher, "photo_matcher", None) if matcher is not None else None,
        getattr(state, "photo_matcher", None) if state is not None else None,
    ]
    seen: set[int] = set()
    for candidate in candidates:
        if candidate is None or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        clear = getattr(candidate, "clear_cache", None)
        if callable(clear):
            clear()


def _match_existing_box(
    boxes: list[BoundingBox], bbox: tuple[float, float, float, float]
) -> int | None:
    x_min, y_min, x_max, y_max = bbox
    for index, box in enumerate(boxes):
        if (
            abs(box.x_min - x_min) <= _BBOX_MATCH_TOLERANCE
            and abs(box.y_min - y_min) <= _BBOX_MATCH_TOLERANCE
            and abs(box.x_max - x_max) <= _BBOX_MATCH_TOLERANCE
            and abs(box.y_max - y_max) <= _BBOX_MATCH_TOLERANCE
        ):
            return index
    return None


def _resolve_bbox_selection(
    event: CameraEvent,
    bbox_index: int | None,
    bbox: dict[str, Any] | tuple[float, float, float, float] | None,
) -> tuple[int | None, tuple[float, float, float, float] | None]:
    if bbox_index is not None and bbox is not None:
        raise EntityAssignmentError("Specify either bbox_index or bbox, not both")
    boxes = list(event.metrics.bounding_boxes or []) if event.metrics is not None else []
    if bbox_index is not None:
        if bbox_index < 0 or bbox_index >= len(boxes):
            raise EntityAssignmentError(
                f"bbox_index {bbox_index} is out of range for event '{event.id}' "
                f"with {len(boxes)} detection(s)"
            )
        selected = boxes[bbox_index]
        validated = validate_bbox(selected)
        return bbox_index, validated
    if bbox is not None:
        validated = validate_bbox(bbox)
        return _match_existing_box(boxes, validated), validated
    return None, None


async def assign_event_entity(
    app: Any,
    event: CameraEvent,
    *,
    entity_id: str,
    entity_type: str | None = None,
    bbox_index: int | None = None,
    bbox: dict[str, Any] | tuple[float, float, float, float] | None = None,
    kind: str | None = None,
    reviewer: str = "local",
    note: str = "",
) -> dict[str, Any]:
    """Assign an enrolled entity to ``event`` and persist the reference + audit."""
    explicit_kind = normalize_assignment_kind(kind)
    reviewer_norm = normalize_reviewer(reviewer)
    note_norm = normalize_note(note)

    try:
        safe_id = sanitize_entity_id(entity_id)
    except ValueError as exc:
        raise EntityAssignmentError(str(exc)) from exc
    record = await catalog_record(app, safe_id)
    if record is None:
        raise AssignmentEntityNotFound(f"Entity '{safe_id}' is not enrolled")
    actual_type = str(record.get("entity_type") or "")
    if actual_type not in ASSIGNMENT_ENTITY_TYPES:
        raise EntityAssignmentError(
            f"Entity '{safe_id}' of type '{actual_type or 'unknown'}' has no reference catalog"
        )
    if entity_type is not None and entity_type != actual_type:
        raise EntityAssignmentError(f"Entity '{safe_id}' is a {actual_type}, not a {entity_type}")
    entity_name = str(record.get("name") or safe_id)

    selected_box_index, crop_bbox = _resolve_bbox_selection(event, bbox_index, bbox)

    state = getattr(app, "state", None)
    media_dir = getattr(state, "media_dir", None)
    if media_dir is None:
        config = getattr(state, "config", None) if state is not None else None
        storage = getattr(config, "storage", None) if config is not None else None
        media_dir = getattr(storage, "base_path", None) or "./data"
    frame_path = resolve_event_frame_path(event, media_dir)

    encoded, inferred_kind = await asyncio.to_thread(
        _crop_and_encode_frame, frame_path, crop_bbox, event.id
    )
    resolved_kind = explicit_kind or inferred_kind

    filename = _reference_filename(event.id, resolved_kind, crop_bbox)
    config = getattr(state, "config", None) if state is not None else None
    target_dir = entity_photos_dir(config, safe_id)
    written_path = _write_reference_file(target_dir, filename, encoded)
    reference: dict[str, Any] = {
        "path": canonical_entity_ref(safe_id, filename),
        "camera_id": event.camera_id,
        "kind": resolved_kind,
    }
    try:
        await add_reference(
            app,
            safe_id,
            reference,
            name=entity_name,
            entity_type=actual_type,
        )
    except Exception:
        with contextlib.suppress(OSError):
            written_path.unlink(missing_ok=True)
        raise
    _clear_photo_cache(app)

    assigned_at = datetime.now(UTC).isoformat()
    metadata_assignment = apply_event_assignment(
        event,
        entity_id=safe_id,
        entity_name=entity_name,
        entity_type=actual_type,
        camera_id=event.camera_id,
        kind=resolved_kind,
        reference=reference,
        box_index=selected_box_index,
        bbox=crop_bbox,
        reviewer=reviewer_norm,
        note=note_norm,
        assigned_at=assigned_at,
    )

    repository = getattr(state, "repository", None)
    if repository is None:
        with contextlib.suppress(Exception):
            await remove_references_by_filename(app, safe_id, filename)
        with contextlib.suppress(OSError):
            written_path.unlink(missing_ok=True)
        raise EntityAssignmentSaveError("Event repository is unavailable")
    try:
        await repository.save(event)
    except Exception as exc:
        with contextlib.suppress(Exception):
            await remove_references_by_filename(app, safe_id, filename)
        with contextlib.suppress(OSError):
            written_path.unlink(missing_ok=True)
        raise EntityAssignmentSaveError(
            f"Could not save event '{event.id}' after assignment"
        ) from exc

    audit_details = {
        "event_id": event.id,
        "camera_id": event.camera_id,
        "entity_id": safe_id,
        "entity_name": entity_name,
        "entity_type": actual_type,
        "kind": resolved_kind,
        "reference": reference,
        "bbox_index": selected_box_index,
        "bbox": bbox_payload(crop_bbox) if crop_bbox is not None else None,
        "reviewer": reviewer_norm,
        "note": note_norm,
        "assigned_at": assigned_at,
        "who": reviewer_norm,
    }
    audit_logger = getattr(state, "audit_logger", None)
    if audit_logger is None:
        raise EntityAssignmentSaveError("Audit logger is unavailable")
    audit_id = await audit_logger.log(
        action=AUDIT_ACTION_ASSIGN_ENTITY,
        entity_type="event",
        entity_id=event.id,
        details=audit_details,
    )
    return {
        "assignment": dict(metadata_assignment),
        "audit_id": audit_id,
    }


async def mark_event_false_positive(
    app: Any,
    event: CameraEvent,
    *,
    reason: str = "operator_marked_false_positive",
    note: str = "",
    reviewer: str = "local",
) -> dict[str, Any]:
    """Mark ``event`` false positive, persist it, and append one audit row."""
    state = getattr(app, "state", None)
    reason_norm = normalize_false_positive_reason(reason)
    reviewer_norm = normalize_reviewer(reviewer)
    note_norm = normalize_note(note)
    previous_category = (
        event.category.value if hasattr(event.category, "value") else str(event.category)
    )
    marked_at = datetime.now(UTC).isoformat()
    payload = apply_false_positive_mark(
        event,
        reason=reason_norm,
        reviewer=reviewer_norm,
        note=note_norm,
        marked_at=marked_at,
    )
    repository = getattr(state, "repository", None)
    if repository is None:
        raise EntityAssignmentSaveError("Event repository is unavailable")
    try:
        await repository.save(event)
    except Exception as exc:
        raise EntityAssignmentSaveError(
            f"Could not save event '{event.id}' after false-positive mark"
        ) from exc

    audit_logger = getattr(state, "audit_logger", None)
    if audit_logger is None:
        raise EntityAssignmentSaveError("Audit logger is unavailable")
    audit_id = await audit_logger.log(
        action=AUDIT_ACTION_FALSE_POSITIVE,
        entity_type="event",
        entity_id=event.id,
        details={
            "event_id": event.id,
            "camera_id": event.camera_id,
            "reason": reason_norm,
            "note": note_norm,
            "reviewer": reviewer_norm,
            "who": reviewer_norm,
            "previous_category": previous_category,
            "marked_at": marked_at,
        },
    )
    return {"false_positive": payload, "audit_id": audit_id}


__all__ = [
    "EntityAssignmentSaveError",
    "FRAME_IMAGE_SUFFIXES",
    "MAX_FRAME_PIXELS",
    "MIN_CROP_SIDE",
    "assign_event_entity",
    "mark_event_false_positive",
    "resolve_event_frame_path",
]
