"""Pure aggregation and redaction helpers for per-camera diagnostics.

The route layer resolves each live source (recorder status, runtime-health
snapshot, stream health, RTSP listener state, audio capability, notification
runtime) and hands the already-resolved values to
:func:`build_camera_diagnostics`. Nothing here imports FastAPI, so the response
shape stays independently testable and every source is best-effort: a missing or
raising probe yields ``available: False`` with ``null`` fields instead of an
invented healthy value.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.native_stream_manager import redact_error
from lookout.domain.audio import explain_audio_unavailable

__all__ = ["build_camera_diagnostics", "redact_diagnostic_text"]

STATES = ("ok", "failing", "unhealthy", "degraded", "unsupported", "unknown")

_STATE_LABELS = {
    "ok": "Ok",
    "failing": "Failing",
    "unhealthy": "Unhealthy",
    "degraded": "Degraded",
    "unsupported": "Unsupported",
    "unknown": "Unknown",
}

# scheme://... free text (stream URLs and anything else URL-shaped). The
# whole token is replaced so userinfo, query values, and host cannot survive.
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
# user:pass@host fragments that are not part of a full URL.
_USERINFO_RE = re.compile(r"(?<![\w/])([^\s/@:]+):([^\s/@]+)@(?=[\w\[]|\*)")
_SENSITIVE_KV_RE = re.compile(
    r"\b(token|access_token|refresh_token|api_key|password|passwd|secret|sig|uid|enr)"
    r"\s*[=:]\s*([^\s,&\"']+)",
    re.IGNORECASE,
)

_MAX_TEXT = 500


def redact_diagnostic_text(value: Any) -> str:
    """Return free diagnostic text with credentials, URLs, and tokens removed."""
    if value is None:
        return ""
    text = redact_error(value)
    text = _URL_RE.sub("[redacted-url]", text)
    text = _USERINFO_RE.sub("[redacted]@", text)
    text = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}=[redacted]", text)
    return text[:_MAX_TEXT]


def _as_utc(value: Any) -> datetime | None:
    """Normalize a datetime or ISO-8601 string to timezone-aware UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: Any) -> str | None:
    moment = _as_utc(value)
    return moment.isoformat() if moment is not None else None


def _age_seconds(value: Any, now: datetime) -> float | None:
    moment = _as_utc(value)
    if moment is None:
        return None
    return max(0.0, (now - moment).total_seconds())


def _basename(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).replace("\\", "/")
    name = Path(text).name
    return name or None


def _mapping(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) and value else None


def _redacted_optional(value: Any) -> str | None:
    text = redact_diagnostic_text(value)
    return text or None


def _recorder_section(entry: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    if entry is None:
        return {
            "available": False,
            "state": None,
            "running": None,
            "healthy": None,
            "supported": None,
            "unsupported_reason": None,
            "enabled": None,
            "last_error": None,
            "failure_reason": None,
            "last_segment": None,
            "last_segment_at": None,
            "last_segment_age_seconds": None,
            "segments_written": None,
            "bytes_written": None,
            "restart_count": None,
            "backoff_seconds": None,
        }
    last_segment_at = entry.get("last_segment_at")
    return {
        "available": True,
        "state": entry.get("state"),
        "running": entry.get("running"),
        "healthy": entry.get("healthy"),
        "supported": entry.get("supported"),
        "unsupported_reason": _redacted_optional(entry.get("unsupported_reason")),
        "enabled": entry.get("enabled"),
        "last_error": _redacted_optional(entry.get("last_error")),
        "failure_reason": _redacted_optional(entry.get("failure_reason")),
        "last_segment": _basename(entry.get("last_segment")),
        "last_segment_at": _iso(last_segment_at),
        "last_segment_age_seconds": _age_seconds(last_segment_at, now),
        "segments_written": entry.get("segments_written"),
        "bytes_written": entry.get("bytes_written"),
        "restart_count": entry.get("restart_count"),
        "backoff_seconds": entry.get("backoff_seconds"),
    }


def _buffer_section(buffer: dict[str, Any] | None) -> dict[str, Any]:
    if buffer is None:
        return {
            "available": False,
            "frames": None,
            "seconds": None,
            "bytes": None,
            "max_seconds": None,
            "max_bytes": None,
            "capacity_used_percent": None,
            "pressure": None,
            "latest_age_seconds": None,
            "dropped_age": None,
            "dropped_pressure": None,
        }
    return {
        "available": True,
        "frames": buffer.get("frames"),
        "seconds": buffer.get("seconds"),
        "bytes": buffer.get("bytes"),
        "max_seconds": buffer.get("max_seconds"),
        "max_bytes": buffer.get("max_bytes"),
        "capacity_used_percent": buffer.get("capacity_used_percent"),
        "pressure": buffer.get("pressure"),
        "latest_age_seconds": buffer.get("latest_age_seconds"),
        "dropped_age": buffer.get("dropped_age"),
        "dropped_pressure": buffer.get("dropped_pressure"),
    }


def _sampling_section(local: dict[str, Any] | None) -> dict[str, Any]:
    if local is None:
        return {
            "available": False,
            "status": None,
            "detail": None,
            "errors": None,
            "consecutive_failures": None,
            "interval_seconds": None,
            "last_error": None,
            "last_error_at": None,
            "last_successful_sample_at": None,
            "recovered_at": None,
        }
    return {
        "available": True,
        "status": local.get("sampling_status"),
        "detail": _redacted_optional(local.get("sampling_status_detail")),
        "errors": local.get("sampling_errors"),
        "consecutive_failures": local.get("consecutive_sampling_failures"),
        "interval_seconds": local.get("sampling_interval_seconds"),
        "last_error": _redacted_optional(local.get("last_sampling_error")),
        "last_error_at": _iso(local.get("last_sampling_error_at")),
        "last_successful_sample_at": _iso(local.get("last_successful_sample_at")),
        "recovered_at": _iso(local.get("last_sampling_recovered_at")),
    }


def _detection_section(local: dict[str, Any] | None) -> dict[str, Any]:
    if local is None:
        return {
            "available": False,
            "enabled": None,
            "mode": None,
            "running": None,
            "candidates": None,
            "deduped": None,
            "dropped_busy": None,
            "ai_runs": None,
            "ai_classified": None,
            "recorded": None,
            "threshold": None,
            "min_frames": None,
            "cooldown_seconds": None,
            "last_motion_at": None,
            "last_ai_at": None,
            "last_recorded_at": None,
        }
    return {
        "available": True,
        "enabled": local.get("enabled"),
        "mode": local.get("mode"),
        "running": local.get("running"),
        "candidates": local.get("candidates"),
        "deduped": local.get("deduped"),
        "dropped_busy": local.get("dropped_busy"),
        "ai_runs": local.get("ai_runs"),
        "ai_classified": local.get("ai_classified"),
        "recorded": local.get("recorded"),
        "threshold": local.get("threshold"),
        "min_frames": local.get("min_frames"),
        "cooldown_seconds": local.get("cooldown_seconds"),
        "last_motion_at": _iso(local.get("last_motion_at")),
        "last_ai_at": _iso(local.get("last_ai_at")),
        "last_recorded_at": _iso(local.get("last_recorded_at")),
    }


def _rtsp_section(rtsp: dict[str, Any] | None) -> dict[str, Any]:
    if rtsp is None:
        return {
            "available": False,
            "requested_rtsp_port": None,
            "rtsp_port": None,
            "rtsp_port_source": None,
            "rtsp_bound": None,
            "rtsp_port_conflict": None,
            "rtsp_port_recovery_attempts": 0,
            "rtsp_port_rebinds": 0,
            "last_bind_error": None,
            "rtsp_url": None,
        }
    return {
        "available": True,
        "requested_rtsp_port": rtsp.get("requested_rtsp_port"),
        "rtsp_port": rtsp.get("rtsp_port"),
        "rtsp_port_source": rtsp.get("rtsp_port_source"),
        "rtsp_bound": rtsp.get("rtsp_bound"),
        "rtsp_port_conflict": rtsp.get("rtsp_port_conflict"),
        "rtsp_port_recovery_attempts": rtsp.get("rtsp_port_recovery_attempts", 0),
        "rtsp_port_rebinds": rtsp.get("rtsp_port_rebinds", 0),
        "last_bind_error": _redacted_optional(rtsp.get("last_bind_error")),
        "rtsp_url": rtsp.get("rtsp_url"),
    }


def _stream_section(stream: dict[str, Any] | None, health: dict[str, Any] | None) -> dict[str, Any]:
    if stream is None:
        return {
            "available": False,
            "status": None,
            "classification": None,
            "error": None,
            "consecutive_failures": None,
            "retry_after_seconds": None,
            "backoff_active": None,
            "source_scheme": None,
        }
    return {
        "available": True,
        "status": stream.get("status"),
        "classification": stream.get("classification"),
        "error": _redacted_optional(stream.get("error")),
        "consecutive_failures": stream.get("consecutive_failures"),
        "retry_after_seconds": stream.get("retry_after_seconds"),
        "backoff_active": bool(
            (health or {}).get("backoff_active", stream.get("backoff_active", False))
        ),
        "source_scheme": stream.get("source_scheme"),
    }


def _audio_capability_section(capability: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(capability, dict):
        return {
            "available": False,
            "has_audio": None,
            "codec": None,
            "sample_rate": None,
            "last_checked": None,
            "reason": None,
            "source": None,
            "explanation": None,
        }
    has_audio = capability.get("has_audio")
    raw_rate = capability.get("sample_rate")
    sample_rate = raw_rate if isinstance(raw_rate, int) and not isinstance(raw_rate, bool) else None
    return {
        "available": bool(capability.get("available", False)),
        "has_audio": has_audio if isinstance(has_audio, bool) else None,
        "codec": _redacted_optional(capability.get("codec")),
        "sample_rate": sample_rate,
        "last_checked": _iso(capability.get("last_checked")),
        "reason": _redacted_optional(capability.get("reason")),
        "source": _redacted_optional(capability.get("source")),
        "explanation": _redacted_optional(capability.get("explanation")),
    }


def _audio_explanation(
    *,
    capability: dict[str, Any],
    classifier_reason: str | None,
    audio_enabled: bool | None,
    record_audio: bool | None,
) -> str | None:
    if capability.get("reason"):
        return capability.get("explanation") or explain_audio_unavailable(capability["reason"])
    if classifier_reason:
        return explain_audio_unavailable(classifier_reason)
    if audio_enabled is False:
        return explain_audio_unavailable("audio_disabled")
    if record_audio is False:
        return explain_audio_unavailable("record_audio_disabled")
    return None


def _audio_section(
    status: dict[str, Any] | None,
    record_audio: bool | None,
    audio_enabled: bool | None = None,
    audio_capability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    capability = _audio_capability_section(audio_capability)
    if status is None:
        section: dict[str, Any] = {
            "available": False,
            "enabled": None,
            "record_audio": record_audio,
            "reason": None,
            "model_path": None,
            "class_map_path": None,
            "capability": capability,
        }
        if audio_enabled is not None:
            section["enabled"] = audio_enabled
    else:
        section = {
            "available": bool(status.get("available", False)),
            "enabled": status.get("enabled") if audio_enabled is None else audio_enabled,
            "record_audio": record_audio,
            "reason": _redacted_optional(status.get("reason")),
            "model_path": _redacted_optional(status.get("model_path")),
            "class_map_path": _redacted_optional(status.get("class_map_path")),
            "capability": capability,
        }
        if audio_enabled is not None:
            section["classifier_enabled"] = bool(status.get("enabled", True))
            if audio_enabled is False:
                section["status"] = "audio_disabled"
    section["explanation"] = _audio_explanation(
        capability=capability,
        classifier_reason=section.get("reason"),
        audio_enabled=audio_enabled,
        record_audio=record_audio,
    )
    return section


def _events_section(health: dict[str, Any] | None) -> dict[str, Any]:
    if health is None:
        return {
            "available": False,
            "last_event_at": None,
            "last_event_age_seconds": None,
            "silent": None,
            "silence_age_seconds": None,
            "threshold_seconds": None,
        }
    return {
        "available": True,
        "last_event_at": _iso(health.get("last_event_at")),
        "last_event_age_seconds": health.get("last_event_age_seconds"),
        "silent": health.get("silent"),
        "silence_age_seconds": health.get("silence_age_seconds"),
        "threshold_seconds": health.get("threshold_seconds"),
    }


def _notification_targets(status: dict[str, Any]) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    raw_targets = status.get("targets")
    if not isinstance(raw_targets, list):
        return targets
    for raw in raw_targets:
        if not isinstance(raw, dict):
            continue
        destination = raw.get("destination")
        if isinstance(destination, str) and "<redacted>" not in destination:
            destination = redact_diagnostic_text(destination)
        targets.append(
            {
                "name": _redacted_optional(raw.get("name")),
                "target_type": _redacted_optional(raw.get("target_type")),
                "enabled": raw.get("enabled"),
                "destination": destination,
                "last_success_at": _iso(raw.get("last_success_at")),
                "last_failure_at": _iso(raw.get("last_failure_at")),
                "last_error": _redacted_optional(raw.get("last_error")),
            }
        )
    return targets


def _notifications_section(status: dict[str, Any] | None) -> dict[str, Any]:
    if status is None:
        return {
            "available": False,
            "configured": None,
            "ok": None,
            "reasons": [],
            "targets": [],
        }
    reasons = status.get("reasons")
    return {
        "available": True,
        "configured": status.get("configured"),
        "ok": status.get("ok"),
        "reasons": [redact_diagnostic_text(item) for item in reasons]
        if isinstance(reasons, list)
        else [],
        "targets": _notification_targets(status),
    }


def _summary(
    *,
    enabled: bool,
    recorder: dict[str, Any],
    buffer: dict[str, Any],
    sampling: dict[str, Any],
    detection: dict[str, Any],
    rtsp: dict[str, Any],
    stream: dict[str, Any],
    audio: dict[str, Any],
    events: dict[str, Any],
) -> dict[str, Any]:
    state = "ok"
    if recorder["available"] and (
        recorder["supported"] is False or recorder["state"] == "unsupported"
    ):
        state = "unsupported"
    elif sampling["available"] and sampling["status"] == "failing":
        state = "failing"
    elif recorder["available"] and recorder["state"] in {"unhealthy", "failed"}:
        state = "unhealthy"
    elif (
        (stream["available"] and stream["status"] not in (None, "ok"))
        or (rtsp["available"] and rtsp["rtsp_bound"] is False)
        or (buffer["available"] and buffer["pressure"] is True)
        or (events["available"] and (events["silent"] is True or stream["backoff_active"] is True))
        or (
            recorder["available"]
            and recorder["supported"] is not False
            and recorder["enabled"] is not False
            and recorder["state"] in {"stopped", "starting"}
        )
    ):
        state = "degraded"
    else:
        disabled = enabled is False or (recorder["available"] and recorder["state"] == "disabled")
        every_unavailable = not any(
            section["available"]
            for section in (recorder, buffer, sampling, detection, rtsp, stream, audio, events)
        )
        if disabled or every_unavailable:
            state = "unknown"

    detail = None
    if state == "failing":
        detail = sampling["detail"]
    elif recorder["available"]:
        detail = recorder["failure_reason"] or recorder["last_error"]

    return {"state": state, "label": _STATE_LABELS[state], "detail": detail}


def build_camera_diagnostics(
    *,
    camera_id: str,
    camera_name: str | None,
    provider: str | None,
    enabled: bool,
    recorder_entry: dict[str, Any] | None,
    health_entry: dict[str, Any] | None,
    stream_health: dict[str, Any] | None,
    rtsp: dict[str, Any] | None,
    audio_status: dict[str, Any] | None,
    record_audio: bool | None,
    notification_status: dict[str, Any] | None,
    logs_url: str,
    now: datetime | None = None,
    audio_enabled: bool | None = None,
    audio_capability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the per-camera diagnostics payload from already-resolved sources."""
    moment = now or datetime.now(UTC)
    recorder_source = _mapping(recorder_entry)
    health_source = _mapping(health_entry)
    stream_source = _mapping(stream_health)
    rtsp_source = _mapping(rtsp)
    audio_source = dict(audio_status) if isinstance(audio_status, dict) else None
    notification_source = (
        dict(notification_status) if isinstance(notification_status, dict) else None
    )
    local = recorder_source.get("local_detection") if recorder_source else None
    local_mapping = local if isinstance(local, dict) and local else None
    buffer_mapping = (
        recorder_source.get("buffer")
        if recorder_source and isinstance(recorder_source.get("buffer"), dict)
        else None
    )

    recorder = _recorder_section(recorder_source, moment)
    buffer = _buffer_section(buffer_mapping)
    sampling = _sampling_section(local_mapping)
    detection = _detection_section(local_mapping)
    rtsp_section = _rtsp_section(rtsp_source)
    stream = _stream_section(stream_source, health_source)
    audio = _audio_section(audio_source, record_audio, audio_enabled, audio_capability)
    events = _events_section(health_source)
    notifications = _notifications_section(notification_source)

    summary = _summary(
        enabled=enabled,
        recorder=recorder,
        buffer=buffer,
        sampling=sampling,
        detection=detection,
        rtsp=rtsp_section,
        stream=stream,
        audio=audio,
        events=events,
    )

    since_candidates = [
        moment_value
        for moment_value in (_as_utc(sampling["last_error_at"]), _as_utc(sampling["recovered_at"]))
        if moment_value is not None
    ]
    since = min(since_candidates).isoformat() if since_candidates else None

    return {
        "camera": {
            "id": camera_id,
            "name": camera_name,
            "provider": provider,
            "enabled": enabled,
        },
        "generated_at": moment.isoformat(),
        "summary": summary,
        "recorder": recorder,
        "buffer": buffer,
        "sampling": sampling,
        "detection": detection,
        "rtsp": rtsp_section,
        "stream": stream,
        "audio": audio,
        "events": events,
        "notifications": notifications,
        "logs": {"url": logs_url, "since": since},
    }
