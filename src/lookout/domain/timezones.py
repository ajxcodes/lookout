"""Pure stdlib timezone resolution and quiet-hours timezone status helpers."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC_NAMES: frozenset[str] = frozenset({"UTC", "ETC/UTC", "GMT", "ETC/GMT", "Z", "UNIVERSAL"})

_WARNING_MESSAGE = (
    "Quiet-hours timezone is not configured: both display_timezone and "
    "notifications.timezone are unset while the host/container timezone is UTC. "
    "Set display_timezone or notifications.timezone to an explicit IANA timezone."
)


def normalize_timezone_name(value: Any) -> str | None:
    """Validate an optional IANA timezone name; blank values become ``None``."""
    if value is None:
        return None
    candidate = str(value).strip()
    if not candidate:
        return None
    try:
        ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError) as err:
        raise ValueError(f"Unknown timezone '{value}'") from err
    return candidate


def host_timezone_name() -> str:
    """Best-effort stdlib-only name of the host/container timezone."""
    env_name = os.environ.get("TZ", "").strip().lstrip(":")
    if env_name:
        return env_name
    try:
        localtime = Path("/etc/localtime").resolve()
        parts = localtime.parts
        if "zoneinfo" in parts:
            zone = "/".join(parts[parts.index("zoneinfo") + 1 :])
            if zone:
                return zone
    except OSError:
        pass
    for name in time.tzname:
        if name and name.strip():
            return name.strip()
    return "UTC"


def host_timezone_is_utc(host_tz: str | None = None) -> bool:
    """Return True when the host/container timezone is UTC-like."""
    name = host_tz if host_tz is not None else host_timezone_name()
    return str(name).strip().upper() in UTC_NAMES


def timezone_status(config: Any, *, host_tz: str | None = None) -> dict[str, Any]:
    """Return configured/active/host timezone state plus a UTC-container warning."""
    notifications = getattr(config, "notifications", None)
    notification_tz = (
        getattr(notifications, "timezone", None) if notifications is not None else None
    )
    display_tz = getattr(config, "display_timezone", None)
    configured_timezone: str | None = None
    if isinstance(notification_tz, str) and notification_tz.strip():
        configured_timezone = notification_tz.strip()
    elif isinstance(display_tz, str) and display_tz.strip():
        configured_timezone = display_tz.strip()

    host_name = host_tz if host_tz is not None else host_timezone_name()
    host_is_utc = host_timezone_is_utc(host_name)
    active_timezone = configured_timezone or host_name
    configured = configured_timezone is not None
    warning = _WARNING_MESSAGE if (not configured and host_is_utc) else None
    return {
        "configured": configured,
        "configured_timezone": configured_timezone,
        "active_timezone": active_timezone,
        "host_timezone": host_name,
        "host_is_utc": host_is_utc,
        "warning": warning,
    }
