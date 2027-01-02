"""Web adapter presentation helpers, icon inference, and metadata extractors."""

from __future__ import annotations

from typing import Any

from lookout.config.schema import (
    RING_CONTINUOUS_UNSUPPORTED_REASON,
    CameraConfig,
    resolve_record_audio,
)
from lookout.domain.frame_window import WindowPolicy
from lookout.domain.models import ThreatLevel


def window_policy_from(recorder: Any, duration: float | None = None) -> WindowPolicy:
    """Coerce a recorder's window policy (or a test double) into ``WindowPolicy``.

    Falls back to the documented 5 s-before/5 s-after defaults when the object
    does not expose a policy at all.
    """
    provider = getattr(recorder, "effective_window_policy", None)
    if not callable(provider):
        provider = getattr(recorder, "window_policy", None)
    if callable(provider):
        try:
            policy = provider(duration) if duration is not None else provider()
        except TypeError:
            try:
                policy = provider()
            except Exception:  # noqa: BLE001 - best-effort coercion
                policy = None
        except Exception:  # noqa: BLE001 - best-effort coercion
            policy = None
        if isinstance(policy, WindowPolicy):
            return policy
        if policy is not None:
            try:
                return WindowPolicy(
                    pre_seconds=float(getattr(policy, "pre_seconds", 5.0)),
                    post_seconds=float(getattr(policy, "post_seconds", 5.0)),
                    max_side_seconds=float(getattr(policy, "max_side_seconds", 30.0)),
                    step_seconds=float(getattr(policy, "step_seconds", 5.0)),
                    quiet_seconds=float(getattr(policy, "quiet_seconds", 5.0)),
                )
            except (TypeError, ValueError):
                pass
    return WindowPolicy()


def continuous_recording_support(cam: CameraConfig) -> tuple[bool, str | None]:
    """Return whether continuous recording is supported and an explanatory reason."""
    provider = ""
    for attr in ("native_provider", "provider", "camera_type"):
        value = getattr(cam, attr, None)
        if isinstance(value, str) and value.strip():
            provider = value.strip().lower()
            break
    if provider == "ring":
        return (False, RING_CONTINUOUS_UNSUPPORTED_REASON)
    return (True, None)


def infer_camera_icon(name_or_location: str | None) -> str:
    """Infer semantic emoji icon from camera name or location description."""
    if not name_or_location:
        return "📹"
    s = name_or_location.lower()
    if "front door" in s or "door" in s or "entry" in s:
        return "🚪"
    if "backyard" in s or "yard" in s or "garden" in s or "tree" in s:
        return "🌲"
    if "crate" in s or "kennel" in s:
        return "🐾"
    if "pan" in s or "dog" in s or "cat" in s or "pup" in s:
        return "🐶"
    if "office" in s or "desk" in s or "work" in s:
        return "💼"
    if "driveway" in s or "garage" in s or "car" in s:
        return "🚗"
    if "living" in s or "couch" in s or "lounge" in s:
        return "🛋️"
    if "porch" in s or "patio" in s or "deck" in s:
        return "🏡"
    return "📹"


def _quiet_hours_card(windows: Any) -> list[dict[str, Any]] | None:
    if windows is None:
        return None
    serialized: list[dict[str, Any]] = []
    for window in windows:
        if hasattr(window, "model_dump"):
            serialized.append(window.model_dump(mode="json"))
        elif isinstance(window, dict):
            serialized.append(
                {
                    "start": window.get("start"),
                    "end": window.get("end"),
                    "days": list(window.get("days") or []),
                }
            )
        else:
            serialized.append(
                {
                    "start": getattr(window, "start", None),
                    "end": getattr(window, "end", None),
                    "days": list(getattr(window, "days", None) or []),
                }
            )
    return serialized


def build_camera_card_data(
    cam: CameraConfig,
    event_count: int = 0,
    *,
    auth_required: bool = False,
    buffer_frames: int | None = None,
    continuous_enabled: bool = False,
    timezone_status: dict[str, Any] | None = None,
    record_audio_effective: bool | None = None,
    audio_capability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate structured camera card metadata with provider and stream badges."""
    provider_candidate = cam.provider or cam.native_provider or cam.camera_type
    s_raw = f"{cam.id or ''} {cam.name or ''} {cam.stream_url or ''}".lower()
    s = s_raw.replace("-", "_")

    if provider_candidate and provider_candidate.lower() not in ("generic", ""):
        prov = provider_candidate.lower()
        if "ring" in prov:
            provider_badge = "ring"
            inferred_stream_mode = "on_demand"
        elif "wyze" in prov:
            provider_badge = "wyze"
            inferred_stream_mode = "live_rtc"
        else:
            provider_badge = prov
            inferred_stream_mode = "live_rtc"
    else:
        # Auto-infer from cam.id, cam.name, or cam.stream_url
        if "front_door" in s or "backyard" in s or "ring" in s:
            provider_badge = "ring"
            inferred_stream_mode = "on_demand"
        elif "office_cam" in s or "wyze" in s or "pan" in s or "crate" in s:
            provider_badge = "wyze"
            inferred_stream_mode = "live_rtc"
        else:
            provider_badge = "generic"
            inferred_stream_mode = "live_rtc"

    stream_mode = cam.stream_mode or inferred_stream_mode
    custom_icon = (getattr(cam, "icon", None) or "").strip() or None
    icon = custom_icon or infer_camera_icon(cam.name or cam.location)
    timestamp_overlay = (
        cam.timestamp_overlay
        if cam.timestamp_overlay is not None
        else (provider_badge == "ring" or "ring" in (cam.provider or "").lower())
    )

    min_threat = getattr(cam, "notification_min_threat", None)
    threat_name: str | None = None
    if isinstance(min_threat, ThreatLevel):
        threat_name = min_threat.name
    elif isinstance(min_threat, int):
        threat_name = ThreatLevel(min_threat).name
    elif isinstance(min_threat, str):
        threat_name = min_threat

    continuous_supported, continuous_reason = continuous_recording_support(cam)
    per_camera_continuous = getattr(cam, "continuous_recording", None)
    continuous_active = (
        bool(per_camera_continuous)
        if per_camera_continuous is not None
        else bool(continuous_enabled)
    )
    record_duration = float(getattr(cam, "record_duration", 10.0) or 10.0)
    buffer_available = bool(buffer_frames)
    notification_categories = getattr(cam, "notification_categories", None)
    camera_quiet_timezone = getattr(cam, "quiet_hours_timezone", None)
    active_timezone = (
        (timezone_status or {}).get("active_timezone")
        if isinstance(timezone_status, dict)
        else None
    )
    effective_quiet_timezone = camera_quiet_timezone or active_timezone
    quiet_timezone_warning = (
        None
        if camera_quiet_timezone
        else (timezone_status or {}).get("warning")
        if isinstance(timezone_status, dict)
        else None
    )

    card: dict[str, Any] = {
        "id": cam.id,
        "name": cam.name,
        "stream_url": cam.stream_url,
        "camera_type": cam.camera_type,
        "provider": cam.provider,
        "enabled": cam.enabled,
        "location": cam.location,
        "icon": icon,
        "icon_custom": custom_icon,
        "provider_badge": provider_badge,
        "stream_mode": stream_mode,
        "continuous_recording": getattr(cam, "continuous_recording", None),
        "continuous_recording_active": continuous_active,
        "continuous_recording_supported": continuous_supported,
        "continuous_recording_reason": continuous_reason,
        "detection_mode": getattr(cam, "detection_mode", None),
        "detection_interval_seconds": getattr(cam, "detection_interval_seconds", 0.0),
        "detection_cooldown_seconds": getattr(cam, "detection_cooldown_seconds", None),
        "detection_clip_seconds": getattr(cam, "detection_clip_seconds", None),
        "detection_ai_enabled": getattr(cam, "detection_ai_enabled", True),
        "audio_classification_enabled": getattr(cam, "audio_classification_enabled", None),
        "record_audio": getattr(cam, "record_audio", None),
        "record_audio_effective": (
            record_audio_effective
            if record_audio_effective is not None
            else resolve_record_audio(cam)
        ),
        "audio_capability": audio_capability,
        "record_duration": record_duration,
        "buffer_available": buffer_available,
        "capture_mode": "instant" if buffer_available else "on_demand",
        "event_count": event_count,
        "timestamp_overlay": timestamp_overlay,
        "ptz_enabled": getattr(cam, "ptz_enabled", False),
        "ptz_protocol": getattr(cam, "ptz_protocol", "none"),
        "ptz_max_speed": getattr(cam, "ptz_max_speed", 0.5),
        "motion_tag_enabled": getattr(cam, "motion_tag_enabled", None),
        "pan_scan_enabled": getattr(cam, "pan_scan_enabled", None),
        "sd_coverage_enabled": bool(getattr(cam, "sd_coverage_enabled", False)),
        "wyze_push_settings": dict(getattr(cam, "wyze_push_settings", None) or {}),
        "native_provider": getattr(cam, "native_provider", None),
        "auth_required": bool(auth_required),
        "live_stream_url": getattr(cam, "live_stream_url", None),
        "live_source": getattr(cam, "live_stream_url", None),
        "has_live_stream": bool(getattr(cam, "live_stream_url", None)),
        "has_live_source": bool(getattr(cam, "live_stream_url", None)),
        "notifications_enabled": getattr(cam, "notifications_enabled", True),
        "notifications_muted": getattr(cam, "notifications_muted", False),
        "notification_min_threat": threat_name,
        "notification_event_types": list(
            getattr(cam, "notification_event_types", ["motion", "sound", "person", "ding"])
        ),
        "notify_pass1": getattr(cam, "notify_pass1", True),
        "notify_pass2": getattr(cam, "notify_pass2", True),
        "notification_categories": list(notification_categories)
        if notification_categories is not None
        else None,
        "ignored_categories": list(getattr(cam, "ignored_categories", None) or []),
        "ignore_stationary_vehicles": bool(getattr(cam, "ignore_stationary_vehicles", False)),
        "quiet_hours": _quiet_hours_card(getattr(cam, "quiet_hours", None)),
        "quiet_hours_timezone": camera_quiet_timezone,
        "effective_quiet_hours_timezone": effective_quiet_timezone,
        "quiet_hours_timezone_warning": quiet_timezone_warning,
        "ha_enabled": getattr(cam, "ha_enabled", True),
        "ha_entity_name": getattr(cam, "ha_entity_name", None),
        "ha_unique_id": getattr(cam, "ha_unique_id", None),
        "ha_device_class": getattr(cam, "ha_device_class", None),
        "ha_icon": getattr(cam, "ha_icon", None),
        "ha_event_types": list(
            getattr(cam, "ha_event_types", ["motion", "person", "sound", "ding"])
        ),
    }
    # Wyze grid tiles use the base id (the backend resolves it to the reliable
    # ``sd`` stream); the focus view uses this variant to retry ``hd``.
    if provider_badge == "wyze" and cam.id:
        card["focus_stream_id"] = f"{cam.id}_hd"
    return card
