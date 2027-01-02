"""Pydantic configuration schemas with strict cross-field validation."""

import logging
from typing import Any, Literal, Self
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lookout.config.deep_links import normalize_public_url
from lookout.domain.acoustic import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    DEFAULT_SOUND_LABEL_CATEGORIES,
)
from lookout.domain.local_detection import DetectionMode
from lookout.domain.models import EventCategory, ThreatLevel
from lookout.domain.notification_filters import normalize_notification_categories
from lookout.domain.timezones import normalize_timezone_name

logger = logging.getLogger(__name__)

RING_CONTINUOUS_UNSUPPORTED_REASON = (
    "Ring continuous recording is unsupported: Ring live bridge sessions "
    "are on-demand and cannot be continuously segmented safely."
)


class EntityPhotoReferenceConfig(BaseModel):
    """Structured reference photo metadata for a pet/vehicle entity."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(..., description="Reference photo path or media URI")
    camera_id: str | None = Field(
        default=None, description="Camera this reference is scoped to (None = global)"
    )
    kind: Literal["color", "day", "ir", "night", "unknown"] = Field(
        default="unknown", description="Reference illumination/domain kind"
    )

    @field_validator("path")
    @classmethod
    def _strip_path(cls, value: str) -> str:
        stripped = str(value).strip()
        if not stripped:
            raise ValueError("reference photo path must not be blank")
        return stripped

    @field_validator("camera_id", mode="before")
    @classmethod
    def _normalize_camera_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped or None

    @field_validator("kind", mode="before")
    @classmethod
    def _normalize_kind(cls, value: Any) -> str:
        kind = str(value or "unknown").strip().lower()
        if kind not in {"color", "day", "ir", "night", "unknown"}:
            return "unknown"
        return kind


def _normalize_photo_refs(
    value: list[str | EntityPhotoReferenceConfig | dict[str, Any]] | None,
) -> list[str | EntityPhotoReferenceConfig]:
    normalized: list[str | EntityPhotoReferenceConfig] = []
    for item in value or []:
        if isinstance(item, EntityPhotoReferenceConfig):
            normalized.append(item)
        elif isinstance(item, str):
            stripped = item.strip()
            if stripped:
                normalized.append(stripped)
        elif isinstance(item, dict):
            normalized.append(EntityPhotoReferenceConfig.model_validate(item))
        else:
            stripped = str(item).strip()
            if stripped:
                normalized.append(stripped)
    return normalized


class ResidentConfig(BaseModel):
    """Configuration for an enrolled household resident."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="Unique resident identifier")
    name: str = Field(..., description="Full or display name")
    notification_targets: list[str] = Field(
        default_factory=list, description="Target names to alert for this resident"
    )
    enrolled_faces: list[str | EntityPhotoReferenceConfig] = Field(
        default_factory=list, description="List of face embedding or reference image paths"
    )
    emoji: str = Field(default="👤", description="Display emoji for this catalog entity")

    @field_validator("enrolled_faces", mode="before")
    @classmethod
    def _normalize_enrolled_faces(cls, value: Any) -> list[str | EntityPhotoReferenceConfig]:
        if value is None:
            return []
        if isinstance(value, list):
            return _normalize_photo_refs(value)
        return _normalize_photo_refs(list(value))

    @property
    def enrolled_photos(self) -> list[str | EntityPhotoReferenceConfig]:
        """Compatibility alias: residents store their reference images as faces."""
        return self.enrolled_faces

    @enrolled_photos.setter
    def enrolled_photos(self, value: list[str | EntityPhotoReferenceConfig]) -> None:
        self.enrolled_faces = _normalize_photo_refs(list(value or []))


class PetConfig(BaseModel):
    """Configuration for an enrolled household pet."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="Unique pet identifier")
    name: str = Field(..., description="Pet name")
    species: str = Field(default="dog", description="Animal species (e.g., dog, cat)")
    breed: str | None = Field(default=None, description="Animal breed")
    color: str | None = Field(default=None, description="Coat color")
    enrolled_photos: list[str | EntityPhotoReferenceConfig] = Field(
        default_factory=list, description="List of reference photos"
    )
    emoji: str = Field(default="🐶", description="Display emoji for this catalog entity")

    @field_validator("enrolled_photos", mode="before")
    @classmethod
    def _normalize_enrolled_photos(cls, value: Any) -> list[str | EntityPhotoReferenceConfig]:
        if value is None:
            return []
        if isinstance(value, list):
            return _normalize_photo_refs(value)
        return _normalize_photo_refs(list(value))

    @property
    def enrolled_faces(self) -> list[str | EntityPhotoReferenceConfig]:
        """Compatibility alias: pets use the canonical photo list."""
        return self.enrolled_photos

    @enrolled_faces.setter
    def enrolled_faces(self, value: list[str | EntityPhotoReferenceConfig]) -> None:
        self.enrolled_photos = _normalize_photo_refs(list(value or []))


class VehicleConfig(BaseModel):
    """Configuration for an enrolled household vehicle."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="Unique vehicle identifier")
    name: str = Field(..., description="Vehicle name or label (e.g. Blue Sedan)")
    make: str | None = Field(default=None, description="Vehicle make (e.g. Toyota)")
    model: str | None = Field(default=None, description="Vehicle model (e.g. Corolla)")
    color: str | None = Field(default=None, description="Vehicle color (e.g. silver)")
    license_plate: str | None = Field(default=None, description="License plate number")
    enrolled_photos: list[str | EntityPhotoReferenceConfig] = Field(
        default_factory=list, description="List of reference photo paths or filenames"
    )
    emoji: str = Field(default="🚗", description="Display emoji for this catalog entity")

    @field_validator("enrolled_photos", mode="before")
    @classmethod
    def _normalize_enrolled_photos(cls, value: Any) -> list[str | EntityPhotoReferenceConfig]:
        if value is None:
            return []
        if isinstance(value, list):
            return _normalize_photo_refs(value)
        return _normalize_photo_refs(list(value))

    @property
    def enrolled_faces(self) -> list[str | EntityPhotoReferenceConfig]:
        """Compatibility alias: vehicles use the canonical photo list."""
        return self.enrolled_photos

    @enrolled_faces.setter
    def enrolled_faces(self, value: list[str | EntityPhotoReferenceConfig]) -> None:
        self.enrolled_photos = _normalize_photo_refs(list(value or []))


class PolygonZoneConfig(BaseModel):
    """Configuration for an interactive spatial camera polygon zone."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="Unique zone identifier")
    name: str = Field(..., description="Human-readable zone name (e.g. Backyard (Lawn))")
    camera_id: str | None = Field(
        default=None, description="Associated camera identifier if camera-specific"
    )
    polygon: list[tuple[float, float]] = Field(
        ..., description="Normalized (x, y) coordinates defining polygon perimeter"
    )
    mode: Literal["include", "exclude"] = Field(
        default="include",
        description="Whether the zone is an include region or an exclusion mask",
    )
    ignore_categories: list[str] = Field(
        default_factory=list,
        description="Notification category tokens ignored for this zone",
    )

    @field_validator("id", "name")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        stripped = str(value).strip()
        if not stripped:
            raise ValueError("zone id and name must not be blank")
        return stripped

    @field_validator("polygon")
    @classmethod
    def _validate_polygon(cls, value: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if len(value) < 3:
            raise ValueError("zone polygon requires at least 3 points")
        normalized: list[tuple[float, float]] = []
        for point in value:
            x, y = point
            if not (0.0 <= float(x) <= 1.0) or not (0.0 <= float(y) <= 1.0):
                raise ValueError("zone polygon coordinates must be within [0.0, 1.0]")
            normalized.append((float(x), float(y)))
        return normalized

    @field_validator("ignore_categories", mode="before")
    @classmethod
    def _normalize_ignore_categories(cls, value: Any) -> list[str]:
        return normalize_notification_categories(value, allow_none=False) or []

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str):
            return self.name == other or self.id == other
        return super().__eq__(other)


class LightMLConfig(BaseModel):
    """Configuration for micro-footprint Light ML object and posture detector."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether Light ML detection is active")
    model_path: str = Field(
        default="models/yolov8n.onnx", description="Micro-footprint ONNX model path"
    )
    confidence_threshold: float = Field(
        default=0.45, ge=0.0, le=1.0, description="Detection confidence threshold"
    )
    glare_rejection: bool = Field(
        default=True, description="Reject non-physical glare and headlight sweeps"
    )
    posture_detection: bool = Field(
        default=True, description="Enable pet elimination posture detection"
    )
    elimination_min_frames: int = Field(
        default=3,
        ge=2,
        le=10,
        description="Consecutive confirmed elimination frames required to promote a pet event",
    )
    max_entities: int = Field(
        default=20, ge=1, description="Maximum concurrent bounding box detections"
    )
    iou_threshold: float = Field(
        default=0.45, ge=0.0, le=1.0, description="NMS IoU threshold for overlapping detections"
    )
    input_size: int = Field(
        default=640, ge=64, le=1280, description="Square ONNX input size (must match the export)"
    )
    execution_provider: Literal[
        "auto", "cpu", "cuda", "tensorrt", "openvino", "coreml", "rocm", "directml"
    ] = Field(
        default="auto",
        description="onnxruntime execution provider; auto prefers NPU/GPU providers then CPU",
    )
    tile_inference: bool = Field(
        default=False,
        description=(
            "Run tiled inference (NxN overlapping crops plus optional full-frame pass) to "
            "improve small/distant-subject recall. Opt-in; bounded to single-frame/Pass 1 "
            "analysis (multi-frame Pass 2 falls back to one single-pass run per frame to "
            "respect the i5-3339Y CPU budget). Disabled preserves single-pass behavior."
        ),
    )
    tile_grid: int = Field(
        default=2,
        ge=2,
        le=3,
        description="NxN tile grid when tile_inference is enabled (bounded: 4-9 tiles).",
    )
    tile_overlap: float = Field(
        default=0.2,
        ge=0.0,
        le=0.45,
        description="Fractional overlap between adjacent tiles when tile_inference is enabled.",
    )
    tile_full_frame: bool = Field(
        default=True,
        description=(
            "When tile_inference is enabled, also run one full-frame pass to avoid regressing "
            "large/centered subjects."
        ),
    )


class PtzPresetConfig(BaseModel):
    """Seed preset configuration for a PTZ camera."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Preset name")
    pan: float = Field(default=0.0, ge=0.0, le=1.0, description="Normalized pan position")
    tilt: float = Field(default=0.0, ge=0.0, le=1.0, description="Normalized tilt position")
    zoom: float = Field(default=0.0, ge=0.0, le=1.0, description="Normalized zoom position")


class ContinuousRecordingConfig(BaseModel):
    """Configuration for always-on continuous recording into the shared pool."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=False,
        description="Whether continuous recording is active (explicit opt-in; default off)",
    )
    segment_seconds: int = Field(
        default=60, ge=1, description="Length of each recorded segment in seconds"
    )
    retention_days: int = Field(
        default=1, ge=1, description="Target retention in days (FIFO rollover is the hard limit)"
    )
    max_storage_gb: float = Field(
        default=50.0, gt=0.0, description="Shared storage cap in gigabytes"
    )
    buffer_enabled: bool = Field(
        default=True,
        description="Whether the in-memory rolling frame buffer is maintained per camera",
    )
    buffer_seconds: int = Field(
        default=45,
        ge=35,
        le=600,
        description="In-memory frame retention window in seconds",
    )
    buffer_fps: float = Field(
        default=2.0,
        ge=0.5,
        le=10.0,
        description="Frames sampled per second into the rolling buffer",
    )
    buffer_max_bytes: int = Field(
        default=48 * 1024 * 1024,
        ge=1024 * 1024,
        description="Hard in-memory byte cap for one camera's frame buffer",
    )
    buffer_max_staleness_seconds: float = Field(
        default=5.0,
        gt=0.0,
        description="Newest buffered frame older than this is not served as a snapshot",
    )
    window_pre_seconds: float = Field(
        default=5.0, gt=0.0, description="Base pre-trigger window in seconds"
    )
    window_post_seconds: float = Field(
        default=5.0, gt=0.0, description="Base post-trigger window in seconds"
    )
    window_max_side_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="Maximum extension of either side of the window in seconds",
    )
    window_step_seconds: float = Field(
        default=5.0, gt=0.0, description="Extension increment while activity continues"
    )
    window_quiet_seconds: float = Field(
        default=5.0,
        gt=0.0,
        description="Quiet time at the window edge before extension stops",
    )
    window_max_samples: int = Field(
        default=12,
        ge=2,
        le=60,
        description="Maximum number of frames sampled from a buffered window",
    )
    local_detection_enabled: bool = Field(
        default=False,
        description="Whether buffered frames are scored locally to create candidates",
    )
    motion_threshold: float = Field(
        default=0.015,
        ge=0.0,
        le=1.0,
        description="Normalized frame-difference score that counts as motion",
    )
    motion_min_frames: int = Field(
        default=2,
        ge=1,
        le=30,
        description="Consecutive motion frames required before a candidate is emitted",
    )
    candidate_cooldown_seconds: float = Field(
        default=30.0,
        ge=0.0,
        description="Minimum seconds between local candidate emissions per camera",
    )
    dedupe_window_seconds: float = Field(
        default=60.0,
        ge=0.0,
        description="Proximity window for cross-source local/provider event dedupe",
    )
    export_max_range_seconds: int = Field(
        default=21600,
        ge=60,
        description="Maximum duration in seconds for a continuous-recording range export",
    )
    export_max_bytes: int = Field(
        default=4 * 1024**3,
        ge=1024,
        description="Maximum source-segment byte budget for a continuous-recording export",
    )
    export_retention_hours: int = Field(
        default=24,
        ge=1,
        description="Hours to retain finished continuous-recording exports",
    )
    restart_backoff_min_seconds: float = Field(
        default=1.0,
        gt=0.0,
        le=3600.0,
        description="Minimum delay before restarting a failed continuous recorder FFmpeg process",
    )
    restart_backoff_max_seconds: float = Field(
        default=120.0,
        gt=0.0,
        le=3600.0,
        description="Maximum delay for jittered exponential recorder restart backoff",
    )
    restart_jitter_fraction: float = Field(
        default=0.2,
        ge=0.0,
        le=1.0,
        description="Fractional jitter applied around the exponential restart backoff delay",
    )
    restart_circuit_failure_threshold: int = Field(
        default=5,
        ge=1,
        le=100,
        description="Consecutive rapid recorder failures that open the per-camera circuit breaker",
    )
    restart_circuit_probe_seconds: float = Field(
        default=60.0,
        gt=0.0,
        le=3600.0,
        description="Interval between stream probes while a camera's restart circuit is open",
    )
    restart_stream_recycle_threshold: int = Field(
        default=2,
        ge=1,
        le=100,
        description=(
            "Consecutive recorder failures before recycling the go2rtc stream registration "
            "prior to the next FFmpeg restart"
        ),
    )

    @model_validator(mode="after")
    def _validate_buffer_coverage(self) -> Self:
        if self.buffer_enabled and self.buffer_seconds < (
            self.window_pre_seconds + self.window_max_side_seconds
        ):
            raise ValueError(
                "buffer_seconds must cover window_pre_seconds + window_max_side_seconds"
            )
        return self

    @model_validator(mode="after")
    def _validate_restart_backoff_bounds(self) -> Self:
        if self.restart_backoff_max_seconds < self.restart_backoff_min_seconds:
            raise ValueError(
                "restart_backoff_max_seconds must be greater than or equal to "
                "restart_backoff_min_seconds"
            )
        return self


class CameraRetentionConfig(BaseModel):
    """Per-camera storage retention/quota overrides.

    Every field is optional; ``None`` inherits the matching global value. The
    byte cap covers continuous segments plus finished exports and deliberately
    excludes event media. ``max_event_clips`` is an alert-only cap because event
    clips and snapshots are never automatically deleted.
    """

    model_config = ConfigDict(extra="forbid")

    continuous_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="Days to retain this camera's continuous segments (None inherits global)",
    )
    export_retention_hours: int | None = Field(
        default=None,
        ge=1,
        le=8760,
        description="Hours to retain this camera's finished exports (None inherits global)",
    )
    max_storage_gb: float | None = Field(
        default=None,
        gt=0.0,
        description=(
            "Per-camera cap for continuous segments plus finished exports in GB "
            "(None inherits no per-camera cap; event media is protected)"
        ),
    )
    max_segments: int | None = Field(
        default=None,
        ge=1,
        description="Maximum continuous segments retained for this camera (None = uncapped)",
    )
    max_exports: int | None = Field(
        default=None,
        ge=1,
        description="Maximum finished exports retained for this camera (None = uncapped)",
    )
    max_event_clips: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Alert-only event-clip cap; crossing it reports over_quota but never "
            "deletes event media (None = uncapped)"
        ),
    )


_TIME_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"


class QuietHoursWindowConfig(BaseModel):
    """One local-time quiet-hours window; silence pushes inside it."""

    model_config = ConfigDict(extra="forbid")

    start: str = Field(..., pattern=_TIME_PATTERN, description="Window start (HH:MM, local)")
    end: str = Field(..., pattern=_TIME_PATTERN, description="Window end (HH:MM, local)")
    days: list[int] = Field(
        default_factory=list,
        description="Weekdays the window starts on (Monday=0, Sunday=6); empty means every day",
    )

    @field_validator("days")
    @classmethod
    def _validate_days(cls, value: list[int]) -> list[int]:
        invalid = [day for day in value if day < 0 or day > 6]
        if invalid:
            raise ValueError("quiet-hours days must be integers between 0 (Monday) and 6 (Sunday)")
        return value


class CameraConfig(BaseModel):
    """Configuration for an ingested camera feed."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., description="Unique camera identifier")
    name: str = Field(..., description="Human-readable camera name")
    stream_url: str = Field(..., description="RTSP, HTTP, or HTTPS stream endpoint")
    camera_type: str = Field(
        default="generic", description="Camera adapter type (e.g., generic, ring, go2rtc)"
    )
    provider: str | None = Field(
        default=None, description="Camera provider brand (e.g. ring, wyze, generic)"
    )
    stream_mode: str | None = Field(
        default=None, description="Camera stream delivery mode (e.g. on_demand, live_rtc)"
    )
    enabled: bool = Field(default=True, description="Whether camera feed ingestion is active")
    notifications_enabled: bool = Field(
        default=True, description="Whether notifications are enabled for this camera"
    )
    notifications_muted: bool = Field(
        default=False, description="Whether camera notifications are muted"
    )
    notification_min_threat: ThreatLevel | None = Field(
        default=None,
        description=(
            "Minimum threat level to trigger notifications (None inherits global threshold)"
        ),
    )
    notification_event_types: list[str] = Field(
        default_factory=lambda: ["motion", "sound", "person", "ding"],
        description="Event types that trigger notifications",
    )
    notification_categories: list[str] | None = Field(
        default=None,
        description=(
            "Optional notification category allowlist (None allows every category except "
            "the default-suppressed abstained/false_positive; including one opts in)"
        ),
    )
    ignored_categories: list[str] = Field(
        default_factory=list,
        description="Notification category tokens ignored for this camera (always wins)",
    )
    ignore_stationary_vehicles: bool = Field(
        default=False,
        description="Suppress parked/stationary vehicle notifications for this camera",
    )
    quiet_hours: list[QuietHoursWindowConfig] | None = Field(
        default=None,
        description=(
            "Per-camera quiet-hours windows; None inherits notifications.quiet_hours, "
            "an empty list disables quiet hours for this camera"
        ),
    )
    quiet_hours_timezone: str | None = Field(
        default=None,
        description="Optional IANA timezone override for this camera's quiet hours",
    )
    notify_pass1: bool = Field(default=True, description="Whether to send instant Pass 1 alerts")
    notify_pass2: bool = Field(
        default=True, description="Whether to send enriched Pass 2 clip updates"
    )
    location: str | None = Field(default=None, description="Physical location (e.g., Front Porch)")
    icon: str | None = Field(
        default=None,
        max_length=16,
        description=(
            "Optional user-chosen viewer display emoji; blank/missing falls back to inference"
        ),
    )
    sensitivity: float = Field(
        default=0.5, ge=0.0, le=1.0, description="Detection trigger sensitivity"
    )
    record_duration: float = Field(
        default=10.0, gt=0.0, description="Duration in seconds for captured video clips"
    )
    record_audio: bool | None = Field(
        default=None,
        description=(
            "Whether to include and transcode audio in event recordings "
            "(None inherits transcode.record_audio)"
        ),
    )
    audio_classification_enabled: bool | None = Field(
        default=None,
        description=(
            "Whether acoustic classification runs for this camera; None inherits the global "
            "audio_classifier.enabled switch. Independent of record_audio."
        ),
    )
    timestamp_overlay: bool | None = Field(
        default=None,
        description="Whether to render session timestamp overlay (auto-enabled for Ring)",
    )
    ptz_enabled: bool = Field(default=False, description="Whether PTZ control is enabled")
    ptz_protocol: Literal["go2rtc-wyze", "go2rtc-onvif", "native-wyze", "none"] = Field(
        default="none", description="PTZ control protocol"
    )
    ptz_cam_name: str | None = Field(
        default=None,
        description="Bridge camera name for PTZ topic (defaults to camera id)",
    )
    ptz_max_speed: float = Field(
        default=0.5, ge=0.0, le=1.0, description="Maximum normalized PTZ speed"
    )
    ptz_presets: list[PtzPresetConfig] = Field(default_factory=list, description="Seed PTZ presets")
    native_provider: str | None = Field(
        default=None, description="Native ingestion provider (wyze/ring) for this camera"
    )
    native_device_id: str | None = Field(
        default=None, description="Native provider device id for this camera"
    )
    native_model: str | None = Field(
        default=None,
        description=(
            "Native provider product model backfilled by discovery; preferred over the "
            "stream-URL model query for identity resolution"
        ),
    )
    ha_enabled: bool = Field(
        default=True, description="Whether this camera is published to Home Assistant"
    )
    ha_entity_name: str | None = Field(
        default=None, description="Home Assistant entity name / display name"
    )
    ha_unique_id: str | None = Field(
        default=None, description="Home Assistant unique id (defaults to camera id)"
    )
    ha_device_class: str | None = Field(default=None, description="Home Assistant device class")
    ha_icon: str | None = Field(default=None, description="Home Assistant icon")
    ha_event_types: list[str] = Field(
        default_factory=lambda: ["motion", "person", "sound", "ding"],
        description="Lookout event types mapped to Home Assistant event entities",
    )
    continuous_recording: bool | None = Field(
        default=None,
        description=(
            "Whether this camera records continuously (None inherits the global "
            "continuous_recording.enabled setting; Ring cameras are not continuously "
            "recorded by default and are unsupported when requested)"
        ),
    )
    retention: CameraRetentionConfig | None = Field(
        default=None,
        description=(
            "Optional per-camera retention/quota overrides; every unset field inherits "
            "the global value and event media is never auto-deleted"
        ),
    )
    detection_mode: DetectionMode | None = Field(
        default=None,
        description=(
            "Local detector ownership: cloud, local, or both. None inherits "
            "continuous_recording.local_detection_enabled (true resolves to both, "
            "false to cloud)."
        ),
    )
    detection_interval_seconds: float = Field(
        default=0.0,
        ge=0.0,
        le=300.0,
        description=(
            "Seconds between local detection samples. 0 uses the provider default: "
            "6.0 s for Ring snapshots, the buffer cadence for stream cameras."
        ),
    )
    detection_cooldown_seconds: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Minimum seconds between local candidates (None inherits "
            "continuous_recording.candidate_cooldown_seconds)"
        ),
    )
    detection_clip_seconds: float | None = Field(
        default=None,
        gt=0.0,
        le=30.0,
        description=("Local clip duration after a detection trigger (None uses record_duration)"),
    )
    detection_ai_enabled: bool = Field(
        default=True,
        description="Whether local candidates run AI classification or are stored unclassified",
    )
    light_ml_confidence_threshold: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Optional per-camera Light ML detector confidence floor override for Pass 2 "
            "story admission (None inherits light_ml.confidence_threshold). Use for "
            "night/IR cameras where the global floor discards low-contrast boxes."
        ),
    )
    light_ml_tile_inference: bool | None = Field(
        default=None,
        description=(
            "Optional per-camera tiled-inference override (None inherits light_ml.tile_inference). "
            "Enable to improve small/distant-subject recall on high-resolution cameras."
        ),
    )
    suppress_stationary_objects: bool | None = Field(
        default=None,
        description=(
            "Optional per-camera override for parked/stationary vehicle suppression "
            "(None inherits story.suppress_stationary_objects)"
        ),
    )
    motion_tag_enabled: bool | None = Field(
        default=None,
        description=(
            "Tri-state motion-tag toggle for Wyze ascent/cam4-class devices (None = unknown/hidden)"
        ),
    )
    pan_scan_enabled: bool | None = Field(
        default=None,
        description="Tri-state Pan Scan toggle for Wyze pan-class devices (None = unknown/hidden)",
    )
    sd_coverage_enabled: bool = Field(
        default=False,
        description=("Whether the read-only SD coverage panel queries this camera's SD card"),
    )
    wyze_push_settings: dict[str, bool] | None = Field(
        default=None,
        description=(
            "Last confirmed Wyze cloud push toggles keyed by capability "
            "(None = never synced/hidden)"
        ),
    )

    @field_validator("notification_categories", mode="before")
    @classmethod
    def _validate_notification_categories(cls, value: Any) -> list[str] | None:
        return normalize_notification_categories(value, allow_none=True)

    @field_validator("ignored_categories", mode="before")
    @classmethod
    def _validate_ignored_categories(cls, value: Any) -> list[str]:
        return normalize_notification_categories(value, allow_none=False) or []

    @field_validator("quiet_hours_timezone")
    @classmethod
    def _validate_quiet_hours_timezone(cls, value: str | None) -> str | None:
        return normalize_timezone_name(value)

    @model_validator(mode="after")
    def _sync_notification_flags(self) -> Self:
        if not self.notifications_enabled:
            self.notifications_muted = True
        elif self.notifications_muted:
            self.notifications_enabled = False
        return self

    @field_validator("stream_url")
    @classmethod
    def validate_stream_url(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("rtsp", "rtsps", "http", "https", "ring", "wyze"):
            raise ValueError(
                f"Invalid stream URL scheme '{parsed.scheme}'. "
                "Must be rtsp, rtsps, http, https, ring, or wyze."
            )
        if parsed.scheme in ("ring", "wyze"):
            # Native go2rtc sources carry their parameters in the query string and
            # may legitimately omit a netloc/path (e.g. ring:?camera_id=...).
            if not (parsed.netloc or parsed.path or parsed.query):
                raise ValueError("Invalid native stream URL: missing device or query parameters.")
            return v
        if not parsed.netloc and not parsed.path:
            raise ValueError("Invalid stream URL: missing host or network location.")
        return v


class Go2RtcConfig(BaseModel):
    """Configuration for go2rtc streaming server."""

    model_config = ConfigDict(extra="forbid")

    api_url: str = Field(
        default="http://localhost:1984", description="Base URL for go2rtc REST API"
    )
    timeout_seconds: float = Field(
        default=10.0, gt=0.0, description="HTTP request and stream timeout in seconds"
    )
    binary_path: str | None = Field(
        default=None,
        description="Path to the go2rtc binary used for embedded native streaming",
    )
    native_api_port: int = Field(
        default=11984,
        gt=0,
        le=65535,
        description="Preferred loopback port for the embedded go2rtc API",
    )
    native_runtime_dir: str | None = Field(
        default=None,
        description="Directory for the embedded go2rtc config/log files",
    )
    native_rtsp_port: int = Field(
        default=8554,
        gt=0,
        le=65535,
        description="Loopback RTSP listener port for embedded go2rtc (H.264 transcoding)",
    )
    native_rtsp_port_auto_fallback: bool = Field(
        default=True,
        description=(
            "Fall back to a free port from the reserved 19554-19574 range when the "
            "configured embedded go2rtc RTSP port is occupied"
        ),
    )


_LEGACY_WYZE_AUTH_FIELDS = frozenset({"totp_key", "api_id"})


class WyzeConfig(BaseModel):
    """Configuration for Wyze cloud and bridge adapter."""

    model_config = ConfigDict(extra="forbid")

    email: str | None = Field(default=None, description="Wyze account email")
    password: str | None = Field(default=None, description="Wyze account password")
    auth_token: str | None = Field(default=None, description="Wyze API access token")
    refresh_token: str | None = Field(default=None, description="Wyze API refresh token")
    key_id: str | None = Field(
        default=None,
        description="Wyze Developer API Key ID, sent as the 'keyid' login header",
    )
    api_key: str | None = Field(
        default=None,
        description="Wyze Developer API Key, sent as the 'apikey' login header",
    )
    user_id: str | None = Field(
        default=None,
        description="Wyze account user id override; defaults to the access-token JWT claim",
    )
    enabled: bool = Field(default=True, description="Whether Wyze bridge integration is active")
    native_ingestion: bool = Field(
        default=False, description="Whether native Wyze ingestion is enabled"
    )
    native_device_ids: list[str] = Field(
        default_factory=list, description="Discovered native Wyze device ids"
    )
    discovery_enabled: bool = Field(
        default=True, description="Whether native Wyze device discovery is enabled"
    )
    logged_out: bool = Field(
        default=False,
        description="Credentials were cleared locally via logout; suppress env/sidecar rediscovery",
    )
    bridge_rtsp_url: str | None = Field(
        default=None, description="Optional RTSP URL for legacy/external Wyze bridge"
    )
    external_bridge_url: str | None = Field(
        default=None, description="Optional base URL for external Wyze bridge API"
    )
    stream_dtls: bool = Field(
        default=True, description="Whether the go2rtc wyze:// TUTK source uses DTLS"
    )
    stream_subtype: str = Field(
        default="hd", description="Stream subtype requested from the Wyze TUTK producer"
    )
    stream_reconnect_backoff_seconds: float = Field(
        default=30.0,
        gt=0.0,
        description="Base seconds for exponential reconnect backoff on stream failures",
    )
    wcsa_base_url: str = Field(
        default="https://app.wyzecam.com", description="Wyze wcsa cloud base URL"
    )
    device_management_base_url: str = Field(
        default="https://devicemgmt-service.wyze.com",
        description="Wyze device-management REST base URL",
    )
    wcsa_timeout_seconds: float = Field(
        default=30.0, gt=0.0, description="Timeout for wcsa/device-management REST calls"
    )
    motion_tag_models: list[str] = Field(
        default_factory=lambda: ["HL_CAM4"],
        description="Product model strings that support the motion-detection capability",
    )
    hl_motion_tag_models: list[str] = Field(
        default_factory=lambda: ["WYZE_CAKP2JFUS", "HL_PAN3"],
        description=(
            "Product model strings that support the HL/Hualai camera-property motion_tagging lane"
        ),
    )
    sd_coverage_models: list[str] = Field(
        default_factory=lambda: ["WYZE_CAKP2JFUS", "HL_PAN3"],
        description=("Product models that support sd-card::query-playback-info (V3-class only)"),
    )
    hl_control_timeout_seconds: float = Field(
        default=10.0,
        gt=0.0,
        description="Timeout for HL bridge camera-property control requests",
    )
    device_capability_path: str | None = Field(
        default=None,
        description="Device-management path that returns iotIidMaps (unset until captured)",
    )
    device_management_signature_scheme: Literal["signature2", "legacy"] = Field(
        default="signature2",
        description="Device-management request signing scheme",
    )
    agora_ptz: bool = Field(
        default=False,
        description=(
            "Use the camera-position::* Lane-B PTZ adapter (cloud set_property transport) "
            "instead of the rotary_* cloud lane"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_auth_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            normalized = dict(data)
            legacy_api_id = normalized.get("api_id")
            if legacy_api_id and not normalized.get("key_id"):
                normalized["key_id"] = legacy_api_id
            return {k: v for k, v in normalized.items() if k not in _LEGACY_WYZE_AUTH_FIELDS}
        return data


class RingConfig(BaseModel):
    """Configuration for Ring cloud adapter."""

    model_config = ConfigDict(extra="forbid")

    auth_token: str | None = Field(default=None, description="Ring authentication / refresh token")
    api_url: str = Field(default="https://api.ring.com", description="Ring REST API base endpoint")
    timeout_seconds: float = Field(
        default=15.0, gt=0.0, description="Timeout for Ring cloud API requests"
    )
    refresh_token: str | None = Field(
        default=None, description="Ring OAuth refresh token (RINGTOKEN)"
    )
    email: str | None = Field(default=None, description="Ring account email")
    session_id: str | None = Field(default=None, description="Active 2FA challenge session ID")
    oauth_url: str = Field(
        default="https://oauth.ring.com", description="Ring OAuth authentication endpoint"
    )
    two_factor_auth_required: bool = Field(
        default=False, description="Whether 2FA challenge is currently pending"
    )
    enabled: bool = Field(default=True, description="Whether Ring bridge integration is active")
    native_ingestion: bool = Field(
        default=False, description="Whether native Ring ingestion is enabled"
    )
    webrtc_live: bool = Field(
        default=False,
        description=(
            "Opt in to the native SignalR/WebRTC live path; the ring: go2rtc source "
            "and snapshot fallback remain the default"
        ),
    )
    evm_history: bool = Field(
        default=False,
        description=(
            "Opt in to Ring EVM history and cloud media clips; async_history plus "
            "go2rtc remain the fallback"
        ),
    )
    snapshot_rest: bool = Field(
        default=False,
        description=(
            "Opt in to the Ring REST snapshot lane (clients_api/next/{device_id}); "
            "the go2rtc bridge frame and snapshot polling remain the fallback"
        ),
    )
    native_device_ids: list[str] = Field(
        default_factory=list, description="Discovered native Ring device ids"
    )
    discovery_enabled: bool = Field(
        default=True, description="Whether native Ring device discovery is enabled"
    )
    timestamp_overlay: bool = Field(
        default=True,
        description="Whether to render an elapsed session timestamp overlay on Ring live streams",
    )
    logged_out: bool = Field(
        default=False,
        description="Credentials were cleared locally via logout; suppress env/sidecar rediscovery",
    )
    api_user_agent: str | None = Field(
        default=None, description="Override the client user agent sent to Ring (device-compatible)"
    )
    api_version: int | None = Field(
        default=None, description="Override the Ring clients_api version header"
    )


class TranscodeConfig(BaseModel):
    """Configuration for FFmpeg media normalization and preview generation."""

    model_config = ConfigDict(extra="forbid")

    ffmpeg_path: str = Field(default="ffmpeg", description="Path to ffmpeg executable")
    ffprobe_path: str = Field(default="ffprobe", description="Path to ffprobe executable")
    use_stream_copy: bool = Field(
        default=True, description="Attempt direct stream-copy remux before re-encoding"
    )
    hwaccel: str = Field(
        default="none",
        pattern="^(auto|vaapi|qsv|videotoolbox|nvenc|v4l2m2m|none)$",
        description=(
            "Hardware acceleration offload method "
            "(auto, vaapi, qsv, videotoolbox, nvenc, v4l2m2m, none)"
        ),
    )
    hwaccel_device: str | None = Field(
        default=None,
        description="Path to hardware device for acceleration (e.g. /dev/dri/renderD128)",
    )
    max_threads: int = Field(
        default=2, ge=1, description="Maximum CPU threads allowed for transcode subprocesses"
    )
    nice_level: int = Field(
        default=10, ge=-20, le=19, description="Process priority (niceness) for transcode workers"
    )
    temp_dir: str = Field(
        default="/dev/shm", description="Temporary scratch directory for transcoding"
    )
    gif_enabled: bool = Field(
        default=True, description="Generate animated GIF previews for event clips"
    )
    gif_fps: int = Field(default=6, ge=1, description="Frame rate for preview GIF generation")
    gif_width: int = Field(
        default=320, ge=16, description="Pixel width for preview GIF downscaling"
    )
    gif_duration: float = Field(
        default=2.5, gt=0.0, description="Maximum duration in seconds for preview GIF"
    )
    record_audio: bool = Field(
        default=True,
        description="Whether to include and transcode audio (AAC) in event MP4 recordings",
    )
    thumbnail_count: int = Field(
        default=5, ge=1, description="Number of scrubbed thumbnail images to extract"
    )


class NotificationTargetConfig(BaseModel):
    """Configuration for external alert dispatch destinations."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="Unique target name identifier")
    target_type: str = Field(..., description="Target type (webhook, mobile, ntfy, etc.)")
    destination: str = Field(..., description="Destination endpoint, phone, or token")
    min_threat_level: ThreatLevel = Field(
        default=ThreatLevel.LOW, description="Minimum threat level to trigger dispatch"
    )
    enabled: bool = Field(default=True, description="Whether notification target is active")
    max_per_hour: int | None = Field(
        default=None,
        ge=0,
        description="Per-target hourly push cap override (None inherits global controls)",
    )
    cooldown_seconds: float | None = Field(
        default=None,
        ge=0.0,
        description="Per-target burst cooldown override in seconds (None inherits global controls)",
    )

    @field_validator("min_threat_level", mode="before")
    @classmethod
    def parse_threat_level(cls, v: Any) -> ThreatLevel:
        if isinstance(v, ThreatLevel):
            return v
        if isinstance(v, int):
            return ThreatLevel(v)
        if isinstance(v, str):
            try:
                return ThreatLevel[v.upper()]
            except KeyError as err:
                raise ValueError(f"Unknown threat level '{v}'") from err
        raise ValueError(f"Cannot parse threat level from {v}")


NOTIFICATION_EVENT_TYPES = ("motion", "sound", "person", "ding", "pet_vocalization")


class NotificationControlsConfig(BaseModel):
    """Global notification controls: quiet hours, rate limits, and filters."""

    model_config = ConfigDict(extra="forbid")

    quiet_hours: list[QuietHoursWindowConfig] = Field(default_factory=list)
    timezone: str | None = Field(
        default=None,
        description=(
            "IANA timezone for quiet hours; None uses display_timezone, then the host zone"
        ),
    )
    max_per_hour: int = Field(default=0, ge=0, description="Global hourly push cap (0 = unlimited)")
    cooldown_seconds: float = Field(
        default=0.0, ge=0.0, description="Global minimum seconds between pushes (0 = off)"
    )
    event_types: list[str] | None = Field(
        default=None,
        description=(
            "Global event-type allowlist (motion, sound, person, ding); None or empty "
            "allows every type. Per-camera lists may only narrow this set."
        ),
    )
    min_confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Minimum detection confidence required to push (0 = no gate)",
    )
    pet_vocalization_min_confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum audio confidence required to notify for benign pet vocalizations "
            "(dog bark/whimper/meow). Separate from acoustic-anomaly sound notifications."
        ),
    )

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        return normalize_timezone_name(value)

    @field_validator("event_types")
    @classmethod
    def _validate_event_types(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        normalized: list[str] = []
        for item in value:
            key = str(item).strip().lower()
            if not key:
                continue
            if key not in NOTIFICATION_EVENT_TYPES:
                raise ValueError(
                    f"Unknown notification event type '{item}'; expected one of "
                    f"{', '.join(NOTIFICATION_EVENT_TYPES)}"
                )
            if key not in normalized:
                normalized.append(key)
        return normalized


class StorageConfig(BaseModel):
    """Storage and retention limits configuration."""

    model_config = ConfigDict(extra="forbid")

    base_path: str = Field(default="./data", description="Root directory for local data")
    database_path: str = Field(
        default="./data/lookout.db", description="Path to SQLite database file"
    )
    wal_mode: bool = Field(default=True, description="Enable SQLite Write-Ahead Logging (WAL) mode")
    routine_retention_days: int = Field(
        default=7, ge=1, description="Days to retain routine non-threat events and media"
    )
    critical_retention_days: int = Field(
        default=30, ge=1, description="Days to retain critical threat events and media"
    )
    busy_timeout_ms: int = Field(
        default=5000, ge=0, description="SQLite busy handler timeout in milliseconds"
    )
    retention_days: int = Field(default=30, ge=1, description="Days to retain events and clips")
    max_storage_gb: float = Field(
        default=50.0, gt=0.0, description="Max disk allocation in gigabytes"
    )
    max_storage_percent: float = Field(
        default=80.0, gt=0.0, le=100.0, description="Max percentage of local volume"
    )
    retention_mode: str = Field(
        default="fifo_oldest_first",
        pattern="^(fifo_oldest_first|events_priority)$",
        description="Eviction strategy",
    )
    preserve_bookmarked: bool = Field(
        default=True, description="Protect bookmarked media from eviction on both tiers"
    )
    cleanup_interval_seconds: float = Field(
        default=300.0, gt=0.0, description="Daemon audit interval"
    )
    low_watermark_percent: float = Field(
        default=90.0, gt=0.0, le=100.0, description="Safe buffer target percentage of quota"
    )

    @property
    def max_storage_bytes(self) -> int:
        return int(self.max_storage_gb * (1024**3))

    warning_threshold_percent: float = Field(
        default=90.0, gt=0.0, le=100.0, description="Warning alert trigger"
    )
    archive_enabled: bool = Field(
        default=False, description="Enable secondary tier archival to network share"
    )
    archive_path: str | None = Field(
        default=None, description="Path to mounted network share (e.g. NFS/SMB on ms)"
    )
    archive_max_storage_gb: float | None = Field(
        default=None, gt=0.0, description="Max disk allowance on archive server"
    )
    archive_max_storage_percent: float | None = Field(
        default=90.0, gt=0.0, le=100.0, description="Max percentage of archive volume"
    )


class OllamaConfig(BaseModel):
    """Configuration for local Ollama LAN vision inference."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(
        default="",
        description=(
            "Ollama server endpoint; empty means the Ollama tier is not_configured and skipped"
        ),
    )
    model: str = Field(default="moondream", description="Ollama vision model tag")
    timeout_seconds: float = Field(default=5.0, gt=0.0, description="Request timeout in seconds")
    enabled: bool = Field(default=True, description="Whether Ollama inference is active")


class OpenCodeConfig(BaseModel):
    """Configuration for OpenCode cloud vision inference (Go / Free)."""

    model_config = ConfigDict(extra="forbid")

    api_key: str | None = Field(default=None, description="OpenCode API key")
    api_url: str = Field(
        default="https://api.opencode.ai/v1", description="OpenCode API base endpoint"
    )
    model_go: str = Field(default="deepseek-v4.1-flash", description="Model for OpenCode Go tier")
    model_free: str = Field(
        default="deepseek-v4.1-flash-free", description="Model for OpenCode Free tier"
    )
    timeout_seconds: float = Field(default=8.0, gt=0.0, description="Request timeout in seconds")
    enabled: bool = Field(default=True, description="Whether OpenCode inference is active")


class GeminiConfig(BaseModel):
    """Configuration for Google Gemini cloud multimodal vision inference."""

    model_config = ConfigDict(extra="forbid")

    api_key: str | None = Field(default=None, description="Google Gemini API key")
    api_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta",
        description="Gemini API base endpoint",
    )
    model: str = Field(default="gemini-3.5-flash-lite", description="Gemini model name")
    timeout_seconds: float = Field(default=15.0, gt=0.0, description="Request timeout in seconds")
    enabled: bool = Field(default=True, description="Whether Gemini inference is active")


class CascadeConfig(BaseModel):
    """Configuration for multi-tier vision inference cascade."""

    model_config = ConfigDict(extra="forbid")

    tiers: list[str] = Field(
        default_factory=lambda: [
            "local_edge",
            "ollama",
            "opencode_go",
            "gemini",
            "opencode_free",
            "offline",
        ],
        description="Ordered sequence of inference tier identifiers",
    )
    total_timeout_seconds: float = Field(
        default=25.0, gt=0.0, description="Cumulative timeout across all tiers"
    )
    fallback_category: EventCategory = Field(
        default=EventCategory.ABSTAINED,
        description="Neutral category when all inference tiers fail (abstain, never guess)",
    )
    min_confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Minimum confidence required to accept tier result before cascading",
    )

    @field_validator("fallback_category")
    @classmethod
    def _validate_fallback_category(cls, value: EventCategory) -> EventCategory:
        if value not in (EventCategory.ABSTAINED, EventCategory.UNKNOWN_VISITOR):
            raise ValueError(
                "fallback_category must be 'abstained' or 'unknown_visitor': "
                "a neutral fallback must never claim a false positive"
            )
        if value is EventCategory.UNKNOWN_VISITOR:
            logger.warning(
                "cascade.fallback_category=unknown_visitor is aggressive: no-detection motion "
                "without a person signal will be recorded as unverified motion (not a confirmed "
                "person), while detections with person evidence still resolve normally"
            )
        return value


class FaceRecognitionConfig(BaseModel):
    """Configuration for local biometric face recognition."""

    model_config = ConfigDict(extra="forbid")

    similarity_threshold: float = Field(
        default=0.6, ge=0.0, le=1.0, description="Cosine similarity threshold for resident match"
    )
    model_name: str = Field(default="mobilefacenet", description="Face embedding model identifier")
    detector_model_path: str = Field(
        default="models/yunet.onnx",
        description="Micro-footprint ONNX face detector (YuNet) model path",
    )
    embedding_model_path: str = Field(
        default="models/mobilefacenet.onnx",
        description="Micro-footprint ONNX face embedding model path",
    )
    detector_input_size: int = Field(
        default=320,
        ge=160,
        le=640,
        description="Square detector input size for the YuNet ONNX export",
    )
    embedding_input_size: int = Field(
        default=112,
        ge=64,
        le=224,
        description="Square face-crop input size for the embedding export",
    )
    min_face_confidence: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="Minimum face detection confidence before embedding",
    )
    max_faces: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Maximum faces processed per frame",
    )
    max_reference_embeddings: int = Field(
        default=8,
        ge=1,
        le=64,
        description="Maximum reference embeddings stored per resident",
    )
    gallery_dir: str | None = Field(default=None, description="Optional local directory for faces")
    enabled: bool = Field(default=True, description="Whether face recognition is active")


class PhotoRecognitionConfig(BaseModel):
    """Configuration for pet/vehicle reference-photo recognition."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether reference-photo recognition is active")
    backend: Literal["auto", "onnx", "pillow"] = Field(
        default="auto",
        description=(
            "Descriptor backend: auto tries ONNX then falls back to Pillow, "
            "onnx prefers the ONNX embedding model, pillow forces the baseline"
        ),
    )
    model_path: str = Field(
        default="models/mobilenetv3_small.onnx",
        description="Micro-footprint ONNX visual embedding model path",
    )
    input_size: int = Field(
        default=224,
        ge=64,
        le=640,
        description="Square ONNX input size for visual embeddings",
    )


class EntityMatchingConfig(BaseModel):
    """Confidence and ambiguity policy for saved-entity identity evidence."""

    model_config = ConfigDict(extra="forbid")

    min_confidence: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="Minimum evidence confidence before a box may be named",
    )
    ambiguity_margin: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description=("Required confidence lead over the runner-up; a closer result stays unknown"),
    )
    allow_singleton_match: bool = Field(
        default=False,
        description=(
            "Explicit operator opt-in that names every box of a class when exactly "
            "one entity is enrolled. This is a prior, not recognition, and defaults off"
        ),
    )
    photo_similarity_threshold: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum appearance similarity for a pet/vehicle reference-photo match. "
            "The shipped baseline is a documented colour-layout plus average-hash "
            "descriptor, not biometric recognition; a match is gated again by "
            "ambiguity_margin and resolves to unknown below this floor"
        ),
    )


class ImmichConfig(BaseModel):
    """Configuration for self-hosted Immich gallery synchronization."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(default="http://localhost:2283", description="Immich instance base URL")
    api_key: str | None = Field(default=None, description="Immich API key")
    sync_interval_hours: int = Field(default=24, ge=1, description="Hours between sync cycles")
    include_persons: list[str] = Field(
        default_factory=list, description="Person names to include in sync (empty syncs all)"
    )
    enabled: bool = Field(default=True, description="Whether Immich sync is active")


class AudioClassifierConfig(BaseModel):
    """Configuration for acoustic event classification."""

    model_config = ConfigDict(extra="forbid")

    model_path: str = Field(default="models/yamnet.onnx", description="YAMNet model file path")
    class_map_path: str = Field(
        default="models/yamnet_class_map.csv",
        description="YAMNet AudioSet class-map CSV with a display_name column",
    )
    confidence_threshold: float = Field(
        default=DEFAULT_CONFIDENCE_THRESHOLD,
        ge=0.0,
        le=1.0,
        description="Minimum confidence before an acoustic label may set an event category",
    )
    sound_label_categories: dict[str, EventCategory | None] = Field(
        default_factory=lambda: dict(DEFAULT_SOUND_LABEL_CATEGORIES),
        description=(
            "Configurable YAMNet-style label to event-category mapping. A null value marks a "
            "benign label that must not raise an acoustic event; absent labels abstain."
        ),
    )
    sample_rate: int = Field(default=16000, gt=0, description="Expected audio sample rate in Hz")
    emergency_labels: list[str] = Field(
        default_factory=lambda: ["glass_break", "alarm", "smoke_alarm", "gunshot", "scream"],
        description="Sound labels categorized as emergencies",
    )
    pet_labels: list[str] = Field(
        default_factory=lambda: ["dog_bark", "dog_whimper", "cat_meow"],
        description="Sound labels categorized as pet activity",
    )
    enabled: bool = Field(default=True, description="Whether audio classification is active")


class MqttConfig(BaseModel):
    """Configuration for native MQTT camera-bridge event ingestion."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=False, description="Whether MQTT event ingestion is active")
    host: str = Field(default="127.0.0.1", description="MQTT broker host")
    port: int = Field(default=1883, ge=1, le=65535, description="MQTT broker port")
    username: str | None = Field(default=None, description="MQTT username")
    password: str | None = Field(default=None, description="MQTT password")
    cooldown_seconds: float = Field(
        default=30.0, ge=0.0, description="Minimum seconds between events per camera"
    )


class HomeAssistantConfig(BaseModel):
    """Configuration for Home Assistant integration and sync."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether Home Assistant sync is active")
    base_url: str | None = Field(
        default="http://localhost:8123", description="Home Assistant base URL"
    )
    access_token: str | None = Field(
        default=None, description="Long-lived Home Assistant access token"
    )
    ingress_url: str | None = Field(
        default=None, description="Home Assistant ingress URL for deep links"
    )
    mqtt_host: str | None = Field(default=None, description="Optional MQTT broker host override")
    mqtt_port: int | None = Field(
        default=None, ge=1, le=65535, description="Optional MQTT broker port override"
    )
    mqtt_username: str | None = Field(default=None, description="Optional MQTT username override")
    mqtt_password: str | None = Field(default=None, description="Optional MQTT password override")


class RuntimeHealthConfig(BaseModel):
    """Runtime health probe and watchdog thresholds."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether deep runtime health checks run")
    max_pid_percent: float = Field(
        default=0.85,
        gt=0.0,
        le=1.0,
        description="Maximum cgroup PID usage before /health reports unhealthy",
    )
    max_zombie_processes: int = Field(
        default=25, ge=0, description="Maximum zombie children before /health reports unhealthy"
    )
    max_poll_age_seconds: float = Field(
        default=120.0, gt=0.0, description="Maximum age of a successful/attempted native poll"
    )
    max_event_age_seconds: float = Field(
        default=43200.0, gt=0.0, description="Alert when no event has been ingested for this long"
    )
    max_camera_silence_seconds: float = Field(
        default=14400.0,
        gt=0.0,
        description="Alert when a single camera has not ingested an event for this long",
    )
    max_consecutive_failures: int = Field(
        default=3, ge=1, description="Consecutive camera failures before /health reports unhealthy"
    )
    max_concurrent_clips: int = Field(
        default=2, ge=1, description="Hard cap on concurrent background clip recordings"
    )
    db_check_timeout_seconds: float = Field(
        default=2.0, gt=0.0, description="Timeout for the SQLite write probe and event lookups"
    )
    check_interval_seconds: float = Field(
        default=30.0, gt=0.0, description="How often the runtime health monitor collects a snapshot"
    )
    alert_interval_seconds: float = Field(
        default=3600.0, gt=0.0, description="Minimum interval between watchdog alert log lines"
    )
    ai_failure_threshold: int = Field(
        default=1,
        ge=1,
        description="Consecutive AI tier failures before the cascade reports degraded",
    )


class NativeConfig(BaseModel):
    """Native event polling controls for Wyze/Ring cloud history."""

    model_config = ConfigDict(extra="forbid")

    poll_interval_seconds: float = Field(
        default=15.0, gt=0.0, description="Seconds between native event poll ticks"
    )
    lookback_seconds: float = Field(
        default=600.0,
        gt=0.0,
        description=(
            "History window (seconds) re-queried on every tick; must comfortably exceed "
            "measured provider history latency"
        ),
    )
    ring_history_limit: int = Field(
        default=50, ge=1, le=1000, description="Events requested per Ring history page"
    )
    ring_history_max_pages: int = Field(
        default=2, ge=1, le=10, description="Maximum Ring history pages fetched per poll"
    )
    wyze_page_limit: int = Field(
        default=20, ge=1, le=20, description="Wyze events.list page size (SDK cap is 20)"
    )
    wyze_max_pages: int = Field(
        default=8, ge=1, le=32, description="Maximum Wyze window splits per poll"
    )
    event_queue_size: int = Field(
        default=100, ge=1, description="Bounded queue size for accepted native events"
    )
    event_workers: int = Field(
        default=1, ge=1, le=8, description="Workers draining the native event queue"
    )


class StoryConfig(BaseModel):
    """Pass 2 temporal story controls (ONNX + rule-based only)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Whether the Pass 2 story pass runs")
    frames_per_clip: int = Field(
        default=12, ge=8, le=16, description="Evenly spaced frames sampled for a story"
    )
    candidate_min_detections: int = Field(
        default=1, ge=0, description="Minimum detections across the window to keep a story"
    )
    min_track_confidence: float = Field(
        default=0.35, ge=0.0, le=1.0, description="Minimum confidence for window extension"
    )
    scene_merge_seconds: float = Field(
        default=120.0, gt=0.0, description="Adjacent-event scene merge bucket in seconds"
    )
    require_onnx: bool = Field(
        default=True, description="Refuse to fabricate stories without a real backend"
    )
    notification_requires_change: bool = Field(
        default=True, description="Send a Pass 2 notification only when something changed"
    )
    review_ignored_events: bool = Field(
        default=True,
        description=(
            "Whether Pass 2 temporal evidence may review an ignored (false positive) event "
            "and correct it additively; the row is never deleted"
        ),
    )
    suppress_stationary_objects: bool = Field(
        default=True,
        description=(
            "Suppress parked/stationary vehicle Pass 2 timeline actions, corrections, and "
            "push alerts; configurable per camera"
        ),
    )


class LookoutConfig(BaseModel):
    """Top-level configuration schema for Lookout."""

    model_config = ConfigDict(extra="forbid")

    system_name: str = Field(default="Lookout", description="System installation name")
    display_timezone: str = Field(
        default="",
        description=(
            "IANA timezone (e.g. America/New_York) used by the viewer for event "
            "timestamps; empty means browser-local time"
        ),
    )
    hardware_profile: str | None = Field(
        default=None,
        description="Declarative edge hardware sizing profile name (e.g. intel-n100-mini-pc)",
    )
    api_key: str | None = Field(
        default=None,
        description=(
            "Optional shared API key for local-control REST routes; also read from LOOKOUT_API_KEY"
        ),
    )
    residents: list[ResidentConfig] = Field(default_factory=list)
    pets: list[PetConfig] = Field(default_factory=list)
    cameras: list[CameraConfig] = Field(default_factory=list)
    notification_targets: list[NotificationTargetConfig] = Field(default_factory=list)
    notifications: NotificationControlsConfig = Field(
        default_factory=NotificationControlsConfig,
        description="Global notification controls: quiet hours, rate limits, and filters",
    )
    storage: StorageConfig = Field(default_factory=StorageConfig)
    go2rtc: Go2RtcConfig = Field(default_factory=Go2RtcConfig)
    wyze: WyzeConfig = Field(default_factory=WyzeConfig)
    ring: RingConfig = Field(default_factory=RingConfig)
    transcode: TranscodeConfig = Field(default_factory=TranscodeConfig)
    cascade: CascadeConfig = Field(default_factory=CascadeConfig)
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    opencode: OpenCodeConfig = Field(default_factory=OpenCodeConfig)
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    face_recognition: FaceRecognitionConfig = Field(default_factory=FaceRecognitionConfig)
    photo_recognition: PhotoRecognitionConfig = Field(default_factory=PhotoRecognitionConfig)
    entity_matching: EntityMatchingConfig = Field(default_factory=EntityMatchingConfig)
    immich: ImmichConfig = Field(default_factory=ImmichConfig)
    audio_classifier: AudioClassifierConfig = Field(default_factory=AudioClassifierConfig)
    vehicles: list[VehicleConfig] = Field(default_factory=list)
    zones: list[PolygonZoneConfig] = Field(default_factory=list)
    light_ml: LightMLConfig = Field(default_factory=LightMLConfig)
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    continuous_recording: ContinuousRecordingConfig = Field(
        default_factory=ContinuousRecordingConfig,
        description="Always-on continuous recording policy",
    )
    story: StoryConfig = Field(
        default_factory=StoryConfig,
        description="Pass 2 ONNX temporal story pass configuration",
    )
    runtime_health: RuntimeHealthConfig = Field(
        default_factory=RuntimeHealthConfig,
        description="Runtime health probe and watchdog thresholds",
    )
    native: NativeConfig = Field(
        default_factory=NativeConfig, description="Native event polling controls"
    )
    public_url: str | None = Field(
        default=None,
        description=(
            "Absolute http(s) public base URL of Lookout, used for notification links "
            "and attached media"
        ),
    )
    companion_app_links: bool = Field(
        default=True,
        description=(
            "Emit Home Assistant Companion App homeassistant:// links when an HA base is configured"
        ),
    )

    @field_validator("public_url", mode="after")
    @classmethod
    def _validate_public_url(cls, value: str | None) -> str | None:
        return normalize_public_url(value)

    @field_validator("display_timezone")
    @classmethod
    def _validate_display_timezone(cls, value: str) -> str:
        if not value.strip():
            return ""
        try:
            ZoneInfo(value.strip())
        except (ZoneInfoNotFoundError, ValueError) as err:
            raise ValueError(f"Unknown timezone '{value}'") from err
        return value.strip()

    home_assistant_url: str | None = Field(
        default=None,
        description="Home Assistant base URL; when set, notification links open its Lookout panel",
    )
    home_assistant: HomeAssistantConfig = Field(
        default_factory=HomeAssistantConfig, description="Home Assistant integration settings"
    )
    pet_elimination_notifications: bool = Field(
        default=False,
        description=(
            "Opt in to pet-elimination push/HA notifications; also requires the camera event type"
        ),
    )

    @model_validator(mode="after")
    def validate_cross_field_invariants(self) -> "LookoutConfig":
        # 1. Unique camera IDs
        camera_ids = [c.id for c in self.cameras]
        if len(camera_ids) != len(set(camera_ids)):
            duplicates = [cid for cid in camera_ids if camera_ids.count(cid) > 1]
            raise ValueError(f"Duplicate camera ID(s) found: {set(duplicates)}")

        # 2. Unique resident IDs
        resident_ids = [r.id for r in self.residents]
        if len(resident_ids) != len(set(resident_ids)):
            duplicates = [rid for rid in resident_ids if resident_ids.count(rid) > 1]
            raise ValueError(f"Duplicate resident ID(s) found: {set(duplicates)}")

        # 3. Unique pet IDs
        pet_ids = [p.id for p in self.pets]
        if len(pet_ids) != len(set(pet_ids)):
            duplicates = [pid for pid in pet_ids if pet_ids.count(pid) > 1]
            raise ValueError(f"Duplicate pet ID(s) found: {set(duplicates)}")

        # 3b. Unique vehicle IDs
        vehicle_ids = [v.id for v in self.vehicles]
        if len(vehicle_ids) != len(set(vehicle_ids)):
            duplicates = [vid for vid in vehicle_ids if vehicle_ids.count(vid) > 1]
            raise ValueError(f"Duplicate vehicle ID(s) found: {set(duplicates)}")

        # 3c. Unique zone IDs
        zone_ids = [z.id for z in self.zones]
        if len(zone_ids) != len(set(zone_ids)):
            duplicates = [zid for zid in zone_ids if zone_ids.count(zid) > 1]
            raise ValueError(f"Duplicate zone ID(s) found: {set(duplicates)}")

        # 4. Unique notification target names
        target_names = [t.name for t in self.notification_targets]
        if len(target_names) != len(set(target_names)):
            duplicates = [name for name in target_names if target_names.count(name) > 1]
            raise ValueError(f"Duplicate notification target name(s) found: {set(duplicates)}")

        # 5. Resident notification targets exist in notification_targets
        valid_targets = set(target_names)
        for resident in self.residents:
            for target in resident.notification_targets:
                if target not in valid_targets:
                    raise ValueError(
                        f"Resident '{resident.id}' references undefined "
                        f"notification target '{target}'"
                    )

        # 6. Story/Light ML threshold mismatch (issue #318): warn, do not reject.
        if self.story and self.light_ml:
            story_floor = float(self.story.min_track_confidence)
            global_floor = float(self.light_ml.confidence_threshold)
            if global_floor > story_floor:
                logger.warning(
                    "light_ml.confidence_threshold (%.3f) is above story.min_track_confidence "
                    "(%.3f); Pass 2 clamps detector admission to min(detector, story) so "
                    "story-floor boxes are not discarded (issue #318).",
                    global_floor,
                    story_floor,
                )
            for camera in self.cameras:
                override = camera.light_ml_confidence_threshold
                if override is not None and float(override) > story_floor:
                    logger.warning(
                        "Camera '%s' light_ml_confidence_threshold (%.3f) is above "
                        "story.min_track_confidence (%.3f); Pass 2 clamps detector admission "
                        "to min(detector, story) for this camera (issue #318).",
                        camera.id,
                        float(override),
                        story_floor,
                    )

        return self


def resolve_record_audio(camera: Any, config: Any | None = None) -> bool:
    """Resolve the effective ``record_audio`` value for a camera.

    Precedence: a per-camera ``record_audio`` override, then the global
    ``transcode.record_audio`` value, then ``True``. ``camera`` may be a
    :class:`CameraConfig`, a lightweight camera stub, or a camera-id string
    (looked up in ``config.cameras``).
    """
    if isinstance(camera, str):
        matched: Any = None
        for candidate in getattr(config, "cameras", None) or []:
            if str(getattr(candidate, "id", "")) == camera:
                matched = candidate
                break
        camera = matched

    override = getattr(camera, "record_audio", None)
    if override is not None:
        return bool(override)

    transcode = getattr(config, "transcode", None)
    global_value = getattr(transcode, "record_audio", None)
    if global_value is not None:
        return bool(global_value)

    return True


SENSITIVE_KEYS: set[str] = {
    "password",
    "auth_token",
    "refresh_token",
    "api_key",
    "api_id",
    "key_id",
    "client_secret",
    "home_assistant_access_token",
    "home_assistant_token",
    "ha_access_token",
    "access_token",
    "mqtt_password",
    "user_id",
}


def mask_secret(val: str | None, prefix: int = 2, suffix: int = 2) -> str | None:
    """Mask secret token or password with asterisk characters."""
    if val is None:
        return None
    if not val:
        return ""
    if len(val) <= prefix + suffix:
        return "******"
    return f"{val[:prefix]}***{val[-suffix:]}"


def mask_config_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively traverse a dictionary and mask sensitive secrets."""
    masked: dict[str, Any] = {}
    for key, val in data.items():
        if isinstance(val, dict):
            masked[key] = mask_config_dict(val)
        elif isinstance(val, list):
            masked[key] = [
                mask_config_dict(item) if isinstance(item, dict) else item for item in val
            ]
        elif key.lower() == "password":
            masked[key] = "******" if val else val
        elif key.lower() in SENSITIVE_KEYS:
            masked[key] = mask_secret(str(val), prefix=2, suffix=2) if val is not None else None
        else:
            masked[key] = val
    return masked
