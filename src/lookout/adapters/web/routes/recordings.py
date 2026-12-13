"""REST API endpoints for continuous recordings browsing, export, and attachment."""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path
from typing import Annotated, Any, cast

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from lookout.adapters.recording_export import ExportError, RecordingExporter
from lookout.adapters.recordings_index import InvalidRecordingQuery, collect_segments
from lookout.adapters.web.helpers import continuous_recording_support
from lookout.domain.recordings import (
    SAFE_CAMERA_ID_RE,
    SEGMENT_DATE_RE,
    SegmentSpan,
    clock_skew_seconds,
    coverage_window,
    gaps_between,
    intersect_windows,
    merge_intervals,
    select_covering_spans,
    union_window,
)
from lookout.media_deletion import (
    DeletePlan,
    InvalidDeleteRequest,
    build_delete_plan,
    execute_delete_plan,
)
from lookout.media_inventory import (
    iter_export_records,
    read_export_manifest,
    write_export_manifest,
)
from lookout.media_paths import resolve_relative_media_path, unlink_contained

router = APIRouter(tags=["recordings"])

_EXPORT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _config(request: Request) -> Any:
    return getattr(request.app.state, "config", None)


def _base_path(request: Request) -> Path:
    cfg = _config(request)
    if cfg is not None and getattr(cfg, "storage", None) is not None:
        return Path(cfg.storage.base_path)
    return Path("./data")


def _allowed_roots(request: Request, base: Path) -> list[Path]:
    roots = [base]
    cfg = _config(request)
    if cfg is not None and getattr(cfg, "storage", None) is not None:
        ap = getattr(cfg.storage, "archive_path", None)
        if ap:
            roots.append(Path(ap))
    return roots


def _is_within_allowed(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    for root in roots:
        try:
            root_resolved = root.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return True
    return False


def _recorder(request: Request) -> Any:
    return getattr(request.app.state, "continuous_recorder", None)


def _camera(request: Request, camera_id: str | None) -> Any:
    cfg = _config(request)
    if cfg is None or not camera_id:
        return None
    for cam in getattr(cfg, "cameras", []) or []:
        if getattr(cam, "id", None) == camera_id:
            return cam
    return None


def _continuous_config(request: Request) -> Any:
    cfg = _config(request)
    return getattr(cfg, "continuous_recording", None) if cfg is not None else None


def _local_midnight(day: datetime) -> datetime:
    local = day.astimezone()
    return datetime.combine(local.date(), datetime_time.min).astimezone()


def _day_bounds(day: str | None) -> tuple[str | None, datetime, datetime]:
    if day is None:
        base = _local_midnight(datetime.now().astimezone())
        return None, base, base + timedelta(days=1)
    parsed = datetime.strptime(day, "%Y-%m-%d").astimezone()
    start = _local_midnight(parsed)
    return day, start, start + timedelta(days=1)


def _recording_info(
    request: Request, camera_id: str | None, spans: list[SegmentSpan]
) -> dict[str, Any]:
    cam = _camera(request, camera_id)
    continuous = _continuous_config(request)
    supported = True
    reason: str | None = None
    if cam is not None:
        supported, reason = continuous_recording_support(cam)
    if cam is not None and getattr(cam, "continuous_recording", None) is not None:
        enabled = bool(cam.continuous_recording)
    else:
        enabled = bool(getattr(continuous, "enabled", False))

    if not supported:
        state = "unsupported"
    elif any(span.in_progress for span in spans):
        state = "recording"
    elif spans:
        state = "idle"
    elif enabled:
        state = "empty"
    else:
        state = "disabled"
    return {
        "supported": supported,
        "enabled": enabled,
        "state": state,
        "reason": reason,
    }


def _envelope(request: Request, camera_id: str | None, day: str | None) -> dict[str, Any]:
    base = _base_path(request)
    continuous = _continuous_config(request)
    segment_seconds = int(getattr(continuous, "segment_seconds", 60) or 60)
    try:
        spans = collect_segments(
            base,
            camera_id=camera_id,
            day=day,
            segment_seconds=segment_seconds,
        )
    except InvalidRecordingQuery as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    _, day_start, day_end = _day_bounds(day)
    return {
        "segments": [span.as_dict() for span in spans],
        "count": len(spans),
        "camera_id": camera_id,
        "date": day,
        "day_start": day_start.isoformat(),
        "day_end": day_end.isoformat(),
        "recording": _recording_info(request, camera_id, spans),
        "coverage": {
            "start": day_start.isoformat(),
            "end": day_end.isoformat(),
            "intervals": merge_intervals(spans),
            "gaps": gaps_between(spans),
            "in_progress": any(span.in_progress for span in spans),
        },
        "export": {
            "max_range_seconds": int(
                getattr(continuous, "export_max_range_seconds", 21600) or 21600
            ),
            "max_bytes": int(getattr(continuous, "export_max_bytes", 4 * 1024**3)),
        },
    }


class AttachRequest(BaseModel):
    segment_path: str | None = None
    segment: str | None = None
    file_path: str | None = None
    path: str | None = None
    event_id: str | None = None
    event: str | None = None
    camera_id: str | None = None


class ExportRequest(BaseModel):
    camera_id: str
    start: datetime
    end: datetime


@dataclass
class ExportJob:
    export_id: str
    camera_id: str
    start: datetime
    end: datetime
    state: str = "running"
    path: Path | None = None
    error: str | None = None
    updated_at: float = field(default_factory=time.time)


class DeleteRequest(BaseModel):
    camera_id: str
    start: datetime
    end: datetime
    mode: str = "delete"
    include_exports: bool = True
    confirm: bool = False
    expected_digest: str | None = None


@dataclass
class DeleteJob:
    delete_id: str
    camera_id: str
    start: datetime
    end: datetime
    mode: str = "delete"
    state: str = "running"
    processed: int = 0
    total: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    updated_at: float = field(default_factory=time.time)

    def payload(self) -> dict[str, Any]:
        return {
            "delete_id": self.delete_id,
            "state": self.state,
            "processed": self.processed,
            "total": self.total,
            "result": self.result,
            "error": self.error,
        }


def _segment_value(body: AttachRequest) -> str | None:
    return body.segment_path or body.segment or body.file_path or body.path


def _event_value(body: AttachRequest) -> str | None:
    return body.event_id or body.event


async def _recorder_status(request: Request) -> Any:
    rec = _recorder(request)
    if rec is None:
        return {}
    status = rec.status()
    if inspect.isawaitable(status):
        status = await status
    storage = getattr(request.app.state, "storage_service", None)
    collector = getattr(storage, "get_camera_usages", None)
    if callable(collector) and isinstance(status, dict):
        try:
            usages = collector()
            if inspect.isawaitable(usages):
                usages = await usages
            for usage in usages or []:
                entry = status.get(usage.camera_id)
                if not isinstance(entry, dict):
                    continue
                usage_dict = usage.to_dict()
                entry["over_quota"] = bool(usage_dict.get("over_quota"))
                entry["storage"] = {
                    "used_bytes": usage_dict.get("total_bytes"),
                    "quota_bytes": ((usage_dict.get("forecast") or {}).get("quota_bytes")),
                    "over_quota": usage_dict.get("over_quota"),
                    "over_quota_classes": usage_dict.get("over_quota_classes"),
                    "forecast_state": ((usage_dict.get("forecast") or {}).get("state")),
                    "retention_days": (
                        (usage_dict.get("limits") or {}).get("continuous_retention_days")
                    ),
                }
        except Exception:  # noqa: BLE001 - usage telemetry is best effort
            pass
    return status


@router.get("/recordings/status")
@router.get("/recorder/status")
@router.get("/continuous/status")
@router.get("/continuous-recording/status")
@router.get("/recordings/recorder/status")
async def recorder_status(request: Request) -> Any:
    return await _recorder_status(request)


@router.get("/recordings/segments")
@router.get("/recordings")
@router.get("/continuous/segments")
@router.get("/continuous/recordings")
async def list_segments(
    request: Request,
    camera_id: str | None = None,
    camera: str | None = None,
    date: str | None = None,
) -> dict[str, Any]:
    return _envelope(request, camera_id or camera, date)


@router.get("/recordings/segments/{camera_id}")
async def list_segments_by_camera(
    request: Request, camera_id: str, date: str | None = None
) -> dict[str, Any]:
    return _envelope(request, camera_id, date)


def _window_payload(window: tuple[datetime, datetime] | None) -> dict[str, str] | None:
    if window is None:
        return None
    return {"start": window[0].isoformat(), "end": window[1].isoformat()}


async def _sync_event_clips(
    request: Request,
    camera_ids: list[str],
    day_start: datetime,
    day_end: datetime,
) -> dict[str, list[dict[str, Any]]]:
    """Return the day's event clips per camera as best-effort playback context."""
    repository = getattr(request.app.state, "repository", None)
    finder = getattr(repository, "find", None)
    if not callable(finder):
        return {}
    try:
        found = finder(
            camera_ids=list(camera_ids),
            start_time=day_start,
            end_time=day_end,
            limit=500,
        )
        if inspect.isawaitable(found):
            found = await found
    except Exception:  # noqa: BLE001 - event clips are best-effort context only
        return {}
    wanted = set(camera_ids)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in found or []:
        camera_id = getattr(event, "camera_id", None)
        if camera_id not in wanted:
            continue
        media_uri = getattr(event, "media_uri", None)
        metrics = getattr(event, "metrics", None)
        try:
            duration = float(getattr(metrics, "duration_seconds", 0.0) or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        metadata = getattr(event, "metadata", None)
        if not media_uri or duration <= 0:
            continue
        if isinstance(metadata, dict) and metadata.get("media_purged"):
            continue
        timestamp = getattr(event, "timestamp", None)
        timestamp_value = timestamp.isoformat() if isinstance(timestamp, datetime) else None
        grouped.setdefault(str(camera_id), []).append(
            {
                "id": str(getattr(event, "id", "")),
                "timestamp": timestamp_value,
                "duration_seconds": duration,
                "media_uri": media_uri,
            }
        )
    for rows in grouped.values():
        rows.sort(key=lambda row: (row["timestamp"] or "", row["id"]))
    return grouped


@router.get("/recordings/sync")
async def synchronized_recordings(
    request: Request,
    camera_id: Annotated[list[str] | None, Query(description="Repeated camera IDs")] = None,
    date: str | None = None,
) -> dict[str, Any]:
    """Return one day's shared windows plus each selected camera's coverage.

    One index scan serves every camera; the response never exposes a host path.
    """
    requested: list[str] = []
    for value in camera_id or []:
        text = str(value or "")
        if text not in requested:
            requested.append(text)
    if not requested:
        raise HTTPException(status_code=400, detail="Select at least one camera")
    if len(requested) > 4:
        raise HTTPException(
            status_code=400,
            detail=f"Select at most 4 cameras; got {len(requested)}",
        )
    cfg = _config(request)
    known = {str(getattr(cam, "id", "")) for cam in getattr(cfg, "cameras", []) or []}
    for camera in requested:
        if not SAFE_CAMERA_ID_RE.match(camera):
            raise HTTPException(
                status_code=400,
                detail=f"camera_id '{camera}' contains an unsafe path segment",
            )
        if camera not in known:
            raise HTTPException(status_code=400, detail=f"Camera '{camera}' not found")
    if date is None or not SEGMENT_DATE_RE.match(date):
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    base = _base_path(request)
    continuous = _continuous_config(request)
    segment_seconds = int(getattr(continuous, "segment_seconds", 60) or 60)
    try:
        spans = collect_segments(
            base,
            camera_id=None,
            day=date,
            segment_seconds=segment_seconds,
        )
    except InvalidRecordingQuery as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    grouped: dict[str, list[SegmentSpan]] = {camera: [] for camera in requested}
    for span in spans:
        if span.camera_id in grouped:
            grouped[span.camera_id].append(span)

    _, day_start, day_end = _day_bounds(date)
    clips = await _sync_event_clips(request, requested, day_start, day_end)

    cameras: list[dict[str, Any]] = []
    windows: list[tuple[datetime, datetime] | None] = []
    for camera in requested:
        camera_spans = grouped[camera]
        window = coverage_window(camera_spans)
        windows.append(window)
        skew = clock_skew_seconds(camera_spans)
        cam = _camera(request, camera)
        name = str(getattr(cam, "name", camera) or camera)
        camera_clips = clips.get(camera, [])
        gaps = gaps_between(camera_spans)
        cameras.append(
            {
                "camera_id": camera,
                "name": name,
                "segments": [span.as_dict() for span in camera_spans],
                "events": camera_clips,
                **_recording_info(request, camera, camera_spans),
                "coverage": {
                    "start": window[0].isoformat() if window is not None else None,
                    "end": window[1].isoformat() if window is not None else None,
                    "intervals": merge_intervals(camera_spans),
                    "gaps": gaps,
                    "gap_count": len(gaps),
                },
                "summary": {
                    "segments": len(camera_spans),
                    "recorded_seconds": round(sum(span.duration for span in camera_spans), 3),
                    "event_clips": len(camera_clips),
                },
                "clock": {
                    "skew_seconds": skew if skew is not None else 0.0,
                    "skew_source": "measured" if skew is not None else "unmeasured",
                },
            }
        )

    range_window = union_window(windows)
    media_windows = [window for window in windows if window is not None]
    overlap = intersect_windows(media_windows) if len(media_windows) >= 2 else None
    initial = overlap or range_window or (day_start, day_end)
    return {
        "date": date,
        "day_start": day_start.isoformat(),
        "day_end": day_end.isoformat(),
        "range": _window_payload(range_window),
        "overlap": _window_payload(overlap),
        "initial_position": initial[0].isoformat(),
        "cameras": cameras,
    }


def _exports_dir(request: Request) -> Path:
    return _base_path(request) / "exports"


def _job_registry(request: Request) -> dict[str, ExportJob]:
    registry = getattr(request.app.state, "recording_exports", None)
    if registry is None:
        registry = {}
        request.app.state.recording_exports = registry
    return registry


def _task_registry(request: Request) -> set[asyncio.Task[Any]]:
    tasks = getattr(request.app.state, "recording_export_tasks", None)
    if tasks is None:
        tasks = set()
        request.app.state.recording_export_tasks = tasks
    return tasks


def _exporter(request: Request) -> RecordingExporter:
    override = getattr(request.app.state, "recording_exporter", None)
    if override is not None:
        return cast(RecordingExporter, override)
    cfg = _config(request)
    continuous = _continuous_config(request)
    transcode = getattr(cfg, "transcode", None) if cfg is not None else None
    base = _base_path(request)
    return RecordingExporter(
        base_path=base,
        exports_dir=base / "exports",
        ffmpeg_path=str(getattr(transcode, "ffmpeg_path", "ffmpeg") or "ffmpeg"),
        ffprobe_path=str(getattr(transcode, "ffprobe_path", "ffprobe") or "ffprobe"),
        max_range_seconds=int(getattr(continuous, "export_max_range_seconds", 21600) or 21600),
        max_bytes=int(getattr(continuous, "export_max_bytes", 4 * 1024**3)),
        max_threads=int(getattr(transcode, "max_threads", 2) or 2),
        temp_dir=getattr(transcode, "temp_dir", None),
    )


def _normalise_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.astimezone()
    return value


def _export_filename(camera_id: str, start: datetime) -> str:
    safe_camera = _SAFE_FILENAME_RE.sub("_", camera_id) or "camera"
    return f"{safe_camera}_{start.strftime('%Y%m%d_%H%M%S')}.mp4"


def _job_payload(request: Request, job: ExportJob) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "export_id": job.export_id,
        "state": job.state,
        "camera_id": job.camera_id,
        "start": job.start.isoformat(),
        "end": job.end.isoformat(),
        "status_url": f"/api/recordings/exports/{job.export_id}",
        "download_url": None,
        "media_uri": None,
    }
    if job.state == "ready":
        if job.path is None or not job.path.is_file():
            job.state = "expired"
            payload["state"] = "expired"
            payload["detail"] = "Export not found or expired"
            return payload
        payload.update(
            {
                "media_uri": f"/media/exports/{job.export_id}.mp4",
                "download_url": f"/api/recordings/exports/{job.export_id}/download",
                "filename": _export_filename(job.camera_id, job.start),
                "size": job.path.stat().st_size,
                "range_seconds": (job.end - job.start).total_seconds(),
            }
        )
    elif job.state == "failed":
        payload["detail"] = job.error or "Export failed"
    return payload


async def _run_export(
    request: Request,
    job: ExportJob,
    spans: list[SegmentSpan],
    exporter: RecordingExporter,
) -> None:
    try:
        result = await exporter.export(job.camera_id, spans, job.start, job.end)
        exports_dir = _exports_dir(request)
        path = result.path
        same_dir = False
        try:
            same_dir = path.parent.resolve() == exports_dir.resolve()
        except (OSError, RuntimeError, ValueError):
            same_dir = False
        if same_dir and path.stem != job.export_id and path.suffix == ".mp4":
            target = exports_dir / f"{job.export_id}.mp4"
            try:
                os.replace(path, target)
                path = target
            except OSError:
                pass
        job.path = path
        job.state = "ready"
        try:
            size = path.stat().st_size
        except OSError:
            size = int(getattr(result, "size", 0) or 0)
        write_export_manifest(
            exports_dir,
            job.export_id,
            job.camera_id,
            job.start,
            job.end,
            size,
        )
    except ExportError as exc:
        job.error = exc.detail
        job.state = "failed"
    except asyncio.CancelledError:
        job.error = "Export cancelled"
        job.state = "failed"
        raise
    except Exception as exc:  # noqa: BLE001 - background failure is surfaced to the UI
        job.error = f"Export failed: {exc}"
        job.state = "failed"
    finally:
        job.updated_at = time.time()


@router.post("/recordings/exports", status_code=202)
async def create_export(request: Request, body: ExportRequest) -> dict[str, Any]:
    camera_id = body.camera_id
    cam = _camera(request, camera_id)
    cfg = _config(request)
    if cfg is None or cam is None:
        raise HTTPException(status_code=404, detail=f"Camera '{camera_id}' not found")
    supported, reason = continuous_recording_support(cam)
    if not supported:
        raise HTTPException(status_code=400, detail=reason or "Unsupported camera")

    start = _normalise_datetime(body.start)
    end = _normalise_datetime(body.end)
    if end <= start:
        raise HTTPException(status_code=400, detail="Export end must be after start")

    continuous = _continuous_config(request)
    max_range = int(getattr(continuous, "export_max_range_seconds", 21600) or 21600)
    max_bytes = int(getattr(continuous, "export_max_bytes", 4 * 1024**3))
    range_seconds = (end - start).total_seconds()
    if range_seconds > max_range:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Export range is {range_seconds / 3600.0:.1f} h; "
                f"the configured cap is {max_range} s"
            ),
        )

    base = _base_path(request)
    segment_seconds = int(getattr(continuous, "segment_seconds", 60) or 60)
    try:
        all_spans = collect_segments(base, camera_id=camera_id, segment_seconds=segment_seconds)
    except InvalidRecordingQuery as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    covering = select_covering_spans(all_spans, start, end)
    if not covering:
        raise HTTPException(status_code=409, detail="Export range has no continuous recording")

    estimated_bytes = sum(span.size for span in covering)
    if estimated_bytes > max_bytes:
        needed_mb = estimated_bytes / (1024 * 1024)
        budget_mb = max_bytes / (1024 * 1024)
        raise HTTPException(
            status_code=400,
            detail=(
                f"Export needs {estimated_bytes} bytes ({needed_mb:.1f} MB) of "
                f"source segments; the configured budget is {max_bytes} bytes "
                f"({budget_mb:.1f} MB)"
            ),
        )

    exporter = _exporter(request)
    if not exporter.available:
        raise HTTPException(status_code=503, detail="ffmpeg is not available")

    storage = getattr(request.app.state, "storage_service", None)
    if storage is not None:
        try:
            storage_status = storage.get_storage_status()
            if (
                storage_status.media_total_bytes + estimated_bytes
                > storage_status.max_storage_bytes
            ):
                raise HTTPException(
                    status_code=507,
                    detail="Export would exceed the configured storage quota",
                )
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 - quota telemetry is best effort
            pass

    export_id = uuid.uuid4().hex
    job = ExportJob(export_id=export_id, camera_id=camera_id, start=start, end=end)
    _job_registry(request)[export_id] = job
    task = asyncio.create_task(_run_export(request, job, covering, exporter))
    _task_registry(request).add(task)
    task.add_done_callback(_task_registry(request).discard)
    return _job_payload(request, job)


@router.get("/recordings/exports/{export_id}")
async def export_status(request: Request, export_id: str) -> Any:
    if not _EXPORT_ID_RE.match(export_id):
        return JSONResponse(
            status_code=404,
            content={"state": "expired", "detail": "Export not found or expired"},
        )
    job = _job_registry(request).get(export_id)
    if job is None:
        candidate = _exports_dir(request) / f"{export_id}.mp4"
        if candidate.is_file():
            record = read_export_manifest(_exports_dir(request), export_id)
            return {
                "export_id": export_id,
                "state": "ready",
                "camera_id": record.camera_id if record is not None else None,
                "start": record.start.isoformat() if record is not None else None,
                "end": record.end.isoformat() if record is not None else None,
                "status_url": f"/api/recordings/exports/{export_id}",
                "download_url": f"/api/recordings/exports/{export_id}/download",
                "media_uri": f"/media/exports/{export_id}.mp4",
                "filename": f"{export_id}.mp4",
                "size": candidate.stat().st_size,
                "range_seconds": (
                    (record.end - record.start).total_seconds() if record is not None else None
                ),
            }
        return JSONResponse(
            status_code=404,
            content={"state": "expired", "detail": "Export not found or expired"},
        )
    return _job_payload(request, job)


@router.get("/recordings/exports/{export_id}/download")
async def export_download(request: Request, export_id: str) -> Any:
    if not _EXPORT_ID_RE.match(export_id):
        return JSONResponse(
            status_code=404,
            content={"state": "expired", "detail": "Export not found or expired"},
        )
    job = _job_registry(request).get(export_id)
    path = job.path if job is not None and job.path is not None else None
    if path is None or not path.is_file():
        path = _exports_dir(request) / f"{export_id}.mp4"
    if not path.is_file():
        return JSONResponse(
            status_code=404,
            content={"state": "expired", "detail": "Export not found or expired"},
        )
    camera_id = job.camera_id if job is not None else "camera"
    start = job.start if job is not None else datetime.now().astimezone()
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=_export_filename(camera_id, start),
    )


@router.delete("/recordings/exports/{export_id}")
async def delete_export(request: Request, export_id: str) -> Any:
    if not _EXPORT_ID_RE.match(export_id):
        return JSONResponse(
            status_code=404,
            content={"state": "expired", "detail": "Export not found or expired"},
        )
    _job_registry(request).pop(export_id, None)
    base = _base_path(request)
    unlink_contained(base, f"exports/{export_id}.mp4")
    unlink_contained(base, f"exports/{export_id}.json")
    storage = getattr(request.app.state, "storage_service", None)
    invalidate = getattr(storage, "invalidate_camera_usage", None)
    if callable(invalidate):
        invalidate()
    return {"state": "deleted"}


def _delete_jobs(request: Request) -> dict[str, DeleteJob]:
    registry = getattr(request.app.state, "recording_delete_jobs", None)
    if registry is None:
        registry = {}
        request.app.state.recording_delete_jobs = registry
    return registry


def _delete_tasks(request: Request) -> set[asyncio.Task[Any]]:
    tasks = getattr(request.app.state, "recording_delete_tasks", None)
    if tasks is None:
        tasks = set()
        request.app.state.recording_delete_tasks = tasks
    return tasks


async def _camera_media_references(request: Request, camera_id: str) -> list[Any]:
    repository = getattr(request.app.state, "repository", None)
    lister = getattr(repository, "list_camera_media_references", None)
    if not callable(lister):
        return []
    try:
        result = lister(camera_id)
        if inspect.isawaitable(result):
            result = await result
    except Exception:  # noqa: BLE001 - event media is best-effort context only
        return []
    return list(result or [])


async def _build_plan(
    request: Request,
    camera_id: str,
    start: datetime,
    end: datetime,
    include_exports: bool,
) -> DeletePlan:
    if not SAFE_CAMERA_ID_RE.match(str(camera_id or "")):
        raise HTTPException(status_code=400, detail="camera_id contains an unsafe path segment")
    base = _base_path(request)
    continuous = _continuous_config(request)
    segment_seconds = int(getattr(continuous, "segment_seconds", 60) or 60)
    try:
        spans = collect_segments(base, camera_id=camera_id, segment_seconds=segment_seconds)
    except InvalidRecordingQuery as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    records = iter_export_records(base / "exports")
    references = await _camera_media_references(request, camera_id)
    try:
        return build_delete_plan(
            base,
            camera_id,
            _normalise_datetime(start),
            _normalise_datetime(end),
            spans,
            records,
            event_references=references,
            include_exports=include_exports,
            segment_seconds=segment_seconds,
        )
    except InvalidDeleteRequest as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/recordings/delete/preview")
async def preview_delete(
    request: Request,
    camera_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    include_exports: bool = True,
) -> dict[str, Any]:
    if not SAFE_CAMERA_ID_RE.match(str(camera_id or "")):
        raise HTTPException(status_code=400, detail="camera_id contains an unsafe path segment")
    if start is None or end is None:
        raise HTTPException(status_code=400, detail="start and end are required")
    plan = await _build_plan(request, camera_id, start, end, include_exports)
    return plan.as_dict()


async def _run_delete(request: Request, job: DeleteJob, plan: DeletePlan) -> None:
    def _progress(processed: int, total: int) -> None:
        job.processed = processed
        job.total = total

    try:
        report = await asyncio.to_thread(
            execute_delete_plan,
            _base_path(request),
            plan,
            mode=cast(Any, job.mode),
            progress=_progress,
        )
        job.result = report.as_dict()
        job.state = "completed"
    except asyncio.CancelledError:
        job.error = "Delete cancelled"
        job.state = "failed"
        raise
    except Exception as exc:  # noqa: BLE001 - background failure is surfaced to the UI
        job.error = f"Delete failed: {exc}"
        job.state = "failed"
    finally:
        job.updated_at = time.time()
        job.processed = job.total or job.processed
        storage = getattr(request.app.state, "storage_service", None)
        invalidate = getattr(storage, "invalidate_camera_usage", None)
        if callable(invalidate):
            invalidate()


@router.post("/recordings/delete", status_code=202)
async def create_delete(request: Request, body: DeleteRequest) -> dict[str, Any]:
    if not body.confirm:
        raise HTTPException(status_code=400, detail="Delete must be confirmed")
    if body.mode not in ("delete", "archive"):
        raise HTTPException(status_code=400, detail="mode must be 'delete' or 'archive'")
    plan = await _build_plan(request, body.camera_id, body.start, body.end, body.include_exports)
    if not body.expected_digest or body.expected_digest != plan.digest:
        raise HTTPException(status_code=409, detail="recordings changed; preview again")
    job = DeleteJob(
        delete_id=uuid.uuid4().hex,
        camera_id=body.camera_id,
        start=_normalise_datetime(body.start),
        end=_normalise_datetime(body.end),
        mode=body.mode,
        total=len(plan.candidates),
    )
    _delete_jobs(request)[job.delete_id] = job
    task = asyncio.create_task(_run_delete(request, job, plan))
    _delete_tasks(request).add(task)
    task.add_done_callback(_delete_tasks(request).discard)
    return {
        "delete_id": job.delete_id,
        "state": job.state,
        "total": job.total,
        "status_url": f"/api/recordings/delete/{job.delete_id}",
    }


@router.get("/recordings/delete/{delete_id}")
async def delete_status(request: Request, delete_id: str) -> Any:
    if not _EXPORT_ID_RE.match(delete_id):
        return JSONResponse(status_code=404, content={"detail": "Delete job not found"})
    job = _delete_jobs(request).get(delete_id)
    if job is None:
        return JSONResponse(status_code=404, content={"detail": "Delete job not found"})
    return job.payload()


async def _attach(request: Request, body: AttachRequest) -> Any:
    base = _base_path(request)
    seg_val = _segment_value(body)
    if not seg_val:
        raise HTTPException(status_code=400, detail="segment_path required")

    seg_path: Path | None = resolve_relative_media_path(base, seg_val)
    if seg_path is not None and not seg_path.is_file():
        seg_path = None
    if seg_path is None:
        seg_path = Path(seg_val)
        if not seg_path.is_absolute():
            candidates = [base / seg_val, Path(seg_val), base / seg_val.lstrip("/")]
            for candidate in candidates:
                if candidate.is_file():
                    seg_path = candidate
                    break
    if seg_path is None:
        cleaned = seg_val
        if cleaned.startswith("/media/"):
            cleaned = cleaned[len("/media/") :]
        candidate = base / cleaned
        if candidate.is_file():
            seg_path = candidate
    if seg_path is not None and not seg_path.is_file():
        seg_path = None
    if seg_path is None:
        raise HTTPException(status_code=404, detail="segment not found")

    # Prevent directory traversal: resolved path must stay within allowed roots.
    if not _is_within_allowed(seg_path, _allowed_roots(request, base)):
        raise HTTPException(status_code=400, detail="segment path outside allowed directory")
    repo = getattr(request.app.state, "repository", None)
    event_id = _event_value(body)
    event = None
    if repo is not None and event_id is not None:
        getter = getattr(repo, "get_by_id", None) or getattr(repo, "get", None)
        if callable(getter):
            try:
                event = getter(event_id)
                if inspect.isawaitable(event):
                    event = await event
            except Exception:
                event = None

    event_media_dir = base / "events"
    event_media_dir.mkdir(parents=True, exist_ok=True)
    dest_name = f"{seg_path.stem}_attached{seg_path.suffix}"
    index = 1
    dest = event_media_dir / dest_name
    while dest.exists():
        dest = event_media_dir / f"{seg_path.stem}_attached_{index}{seg_path.suffix}"
        index += 1
    shutil.copy2(seg_path, dest)

    media_uri = f"/media/events/{dest.name}"

    if event is not None:
        event.media_uri = media_uri
        saver = getattr(repo, "save", None)
        if callable(saver):
            try:
                res = saver(event)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass
        try:
            from lookout.adapters.web.serialization import serialize_request_event

            return {
                "status": "ok",
                "event": await serialize_request_event(request, event),
                "media_uri": media_uri,
            }
        except Exception:
            return {
                "status": "ok",
                "event": {"id": getattr(event, "id", None), "media_uri": media_uri},
                "media_uri": media_uri,
            }

    return {"status": "ok", "media_uri": media_uri}


@router.post("/recordings/attach")
@router.post("/recordings/attach-segment")
@router.post("/recordings/segments/attach")
@router.post("/recordings/attach_segment")
async def attach_segment(request: Request) -> Any:
    try:
        body_json = await request.json()
    except Exception:
        body_json = {}
    body = AttachRequest(**(body_json if isinstance(body_json, dict) else {}))
    return await _attach(request, body)


@router.post("/recordings/{camera_id}/attach")
async def attach_segment_camera(request: Request, camera_id: str) -> Any:
    try:
        body_json = await request.json()
    except Exception:
        body_json = {}
    data = body_json if isinstance(body_json, dict) else {}
    data.setdefault("camera_id", camera_id)
    body = AttachRequest(**data)
    return await _attach(request, body)
