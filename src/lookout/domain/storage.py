"""Pure per-camera storage usage, quota limits, and retention forecasting.

The module is deliberately stdlib-only: adapters compose it and serialise the
value objects without ever exposing host filesystem paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

GIB_BYTES = 1024**3
MIN_OBSERVED_SPAN_SECONDS = 3600.0
FORECAST_OK = "ok"
FORECAST_QUOTA_LIMITED = "quota_limited"
FORECAST_OVER_QUOTA = "over_quota"
FORECAST_INSUFFICIENT_DATA = "insufficient_data"
MANAGED_CLASSES = ("continuous", "exports")
MEDIA_CLASSES = ("continuous", "exports", "event_clips")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True)
class MediaClassUsage:
    """Usage summary for one media class (continuous, exports, event clips)."""

    count: int = 0
    bytes: int = 0
    oldest_at: datetime | None = None
    newest_at: datetime | None = None
    missing_count: int = 0
    in_progress_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "bytes": self.bytes,
            "oldest_at": _iso(self.oldest_at),
            "newest_at": _iso(self.newest_at),
            "missing_count": self.missing_count,
            "in_progress_count": self.in_progress_count,
        }


@dataclass(frozen=True)
class CameraStorageLimits:
    """Effective per-camera limits after merging overrides with global values."""

    continuous_retention_days: int
    export_retention_hours: int
    max_storage_gb: float | None = None
    max_segments: int | None = None
    max_exports: int | None = None
    max_event_clips: int | None = None
    overridden: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "continuous_retention_days": self.continuous_retention_days,
            "export_retention_hours": self.export_retention_hours,
            "max_storage_gb": self.max_storage_gb,
            "max_segments": self.max_segments,
            "max_exports": self.max_exports,
            "max_event_clips": self.max_event_clips,
            "overridden": list(self.overridden),
        }


@dataclass(frozen=True)
class RetentionForecast:
    """Projected managed media growth across the effective retention window."""

    retention_days: int
    observed_days: float = 0.0
    daily_bytes: float = 0.0
    projected_bytes: int = 0
    quota_bytes: int | None = None
    headroom_bytes: int | None = None
    days_until_quota: float | None = None
    state: str = FORECAST_INSUFFICIENT_DATA

    def to_dict(self) -> dict[str, Any]:
        return {
            "retention_days": self.retention_days,
            "observed_days": self.observed_days,
            "daily_bytes": self.daily_bytes,
            "projected_bytes": self.projected_bytes,
            "quota_bytes": self.quota_bytes,
            "headroom_bytes": self.headroom_bytes,
            "days_until_quota": self.days_until_quota,
            "state": self.state,
        }


@dataclass(frozen=True)
class CameraStorageUsage:
    """Complete per-camera inventory, limits, quota state, and forecast."""

    camera_id: str
    camera_name: str
    classes: dict[str, MediaClassUsage] = field(default_factory=dict)
    total_bytes: int = 0
    file_count: int = 0
    managed_bytes: int = 0
    oldest_at: datetime | None = None
    newest_at: datetime | None = None
    over_quota: bool = False
    over_quota_classes: tuple[str, ...] = ()
    limits: CameraStorageLimits | None = None
    forecast: RetentionForecast | None = None
    generated_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "camera_name": self.camera_name,
            "classes": {name: usage.to_dict() for name, usage in self.classes.items()},
            "total_bytes": self.total_bytes,
            "file_count": self.file_count,
            "managed_bytes": self.managed_bytes,
            "oldest_at": _iso(self.oldest_at),
            "newest_at": _iso(self.newest_at),
            "over_quota": self.over_quota,
            "over_quota_classes": list(self.over_quota_classes),
            "limits": self.limits.to_dict() if self.limits is not None else None,
            "forecast": self.forecast.to_dict() if self.forecast is not None else None,
            "generated_at": _iso(self.generated_at),
        }


@dataclass(frozen=True)
class CameraMediaReference:
    """One persisted event media/snapshot reference used for event-clip usage."""

    media_uri: str | None
    snapshot_uri: str | None
    at: datetime

    def to_json(self) -> dict[str, Any]:
        return {
            "media_uri": self.media_uri,
            "snapshot_uri": self.snapshot_uri,
            "at": self.at.isoformat(),
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> CameraMediaReference:
        raw_at = payload.get("at")
        at = raw_at if isinstance(raw_at, datetime) else datetime.fromisoformat(str(raw_at))
        media = payload.get("media_uri")
        snapshot = payload.get("snapshot_uri")
        return cls(
            media_uri=str(media) if media else None,
            snapshot_uri=str(snapshot) if snapshot else None,
            at=at,
        )


def _merge_span(
    first: datetime | None, second: datetime | None, *, newest: bool
) -> datetime | None:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second) if newest else min(first, second)


def forecast_retention(
    classes: Mapping[str, MediaClassUsage],
    retention_days: int,
    quota_bytes: int | None,
    now: datetime,
) -> RetentionForecast:
    """Project managed media growth over ``retention_days``.

    Only continuous segments and finished exports are managed; event clips are
    protected and excluded from the quota projection. Fewer than two managed
    media points or an observed span under one hour is ``insufficient_data``.
    """
    managed = [classes.get(name, MediaClassUsage()) for name in MANAGED_CLASSES]
    managed_count = sum(usage.count for usage in managed)
    managed_bytes = sum(usage.bytes for usage in managed)
    observed_days = 0.0
    for usage in managed:
        if usage.oldest_at is None or usage.newest_at is None:
            continue
        observed_days = max(
            observed_days,
            (usage.newest_at - usage.oldest_at).total_seconds() / 86400.0,
        )

    headroom = None if quota_bytes is None else quota_bytes - managed_bytes
    if managed_count < 2 or observed_days * 86400.0 < MIN_OBSERVED_SPAN_SECONDS:
        return RetentionForecast(
            retention_days=retention_days,
            observed_days=round(observed_days, 4),
            daily_bytes=0.0,
            projected_bytes=0,
            quota_bytes=quota_bytes,
            headroom_bytes=headroom,
            days_until_quota=None,
            state=FORECAST_INSUFFICIENT_DATA,
        )

    daily_bytes = managed_bytes / max(observed_days, 1.0)
    projected = int(daily_bytes * retention_days)
    if quota_bytes is not None and managed_bytes > quota_bytes:
        state = FORECAST_OVER_QUOTA
    elif quota_bytes is not None and projected > quota_bytes:
        state = FORECAST_QUOTA_LIMITED
    else:
        state = FORECAST_OK
    days_until_quota = (
        round(quota_bytes / daily_bytes, 2) if quota_bytes is not None and daily_bytes > 0 else None
    )
    return RetentionForecast(
        retention_days=retention_days,
        observed_days=round(observed_days, 4),
        daily_bytes=round(daily_bytes, 2),
        projected_bytes=projected,
        quota_bytes=quota_bytes,
        headroom_bytes=headroom,
        days_until_quota=days_until_quota,
        state=state,
    )


def summarize_usage(
    classes: Mapping[str, MediaClassUsage],
    limits: CameraStorageLimits,
    *,
    camera_id: str = "",
    camera_name: str = "",
    now: datetime | None = None,
    quota_bytes: int | None = None,
    extra_over_quota_classes: Sequence[str] = (),
) -> CameraStorageUsage:
    """Build a :class:`CameraStorageUsage` from scanned per-class usage."""
    moment = now or datetime.now().astimezone()
    normalized = {name: classes.get(name, MediaClassUsage()) for name in MEDIA_CLASSES}
    total_bytes = sum(usage.bytes for usage in normalized.values())
    file_count = sum(usage.count for usage in normalized.values())
    managed_bytes = sum(normalized[name].bytes for name in MANAGED_CLASSES)

    oldest: datetime | None = None
    newest: datetime | None = None
    for usage in normalized.values():
        oldest = _merge_span(oldest, usage.oldest_at, newest=False)
        newest = _merge_span(newest, usage.newest_at, newest=True)

    over_quota: set[str] = set(str(name) for name in extra_over_quota_classes)
    continuous = normalized["continuous"]
    exports = normalized["exports"]
    event_clips = normalized["event_clips"]
    if limits.max_segments is not None and continuous.count > limits.max_segments:
        over_quota.add("continuous")
    if limits.max_exports is not None and exports.count > limits.max_exports:
        over_quota.add("exports")
    if limits.max_storage_gb is not None:
        cap_bytes = int(limits.max_storage_gb * GIB_BYTES)
        if managed_bytes > cap_bytes:
            contributors = [name for name in MANAGED_CLASSES if normalized[name].bytes > 0] or [
                "continuous"
            ]
            over_quota.update(contributors)
    if limits.max_event_clips is not None and event_clips.count > limits.max_event_clips:
        over_quota.add("event_clips")

    ordered_classes = tuple(name for name in MEDIA_CLASSES if name in over_quota)
    forecast = forecast_retention(normalized, limits.continuous_retention_days, quota_bytes, moment)
    return CameraStorageUsage(
        camera_id=camera_id,
        camera_name=camera_name,
        classes=normalized,
        total_bytes=total_bytes,
        file_count=file_count,
        managed_bytes=managed_bytes,
        oldest_at=oldest,
        newest_at=newest,
        over_quota=bool(ordered_classes),
        over_quota_classes=ordered_classes,
        limits=limits,
        forecast=forecast,
        generated_at=moment,
    )
