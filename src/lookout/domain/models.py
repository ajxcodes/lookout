"""Pure domain models for Lookout camera intelligence platform."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any


class EventCategory(StrEnum):
    """Categorization of detected camera events."""

    VERIFIED_RESIDENT = "verified_resident"
    KNOWN_PET = "known_pet"
    COURIER_DELIVERY = "courier_delivery"
    FOOD_DELIVERY = "food_delivery"
    UNKNOWN_VISITOR = "unknown_visitor"
    ANIMAL_WILDLIFE = "animal_wildlife"
    VEHICLE = "vehicle"
    PACKAGE_EVENT = "package_event"
    SECURITY_INTRUSION = "security_intrusion"
    ACOUSTIC_ANOMALY = "acoustic_anomaly"
    FALSE_POSITIVE = "false_positive"
    PET_ELIMINATION = "pet_elimination"
    ABSTAINED = "abstained"
    MANUAL_CAPTURE = "manual_capture"


class ThreatLevel(IntEnum):
    """Graduated threat severity level with natural integer ordering."""

    INFO = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CRITICAL = 4


@dataclass(frozen=True)
class BoundingBox:
    """Normalized object bounding box coordinate and classification."""

    label: str
    confidence: float
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    entity_id: str | None = None
    entity_name: str | None = None


@dataclass
class DetectionMetrics:
    """Quantitative detection performance and signal metrics."""

    confidence: float = 0.0
    bounding_boxes: list[BoundingBox] = field(default_factory=list)
    audio_decibels: float | None = None
    duration_seconds: float = 0.0
    total_latency_ms: float = 0.0
    tracked_entities: list[str] = field(default_factory=list)
    posture_telemetry: dict[str, Any] | None = None
    zone_id: str | None = None


@dataclass
class InferenceProvenance:
    """Audit trail detailing model execution and provider attribution."""

    provider: str
    model_name: str
    latency_ms: float
    confidence: float
    tokens_used: int | None = None
    raw_output: str | None = None
    abstain_reason: str | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    summary: str | None = None


@dataclass
class CameraEvent:
    """Aggregate root entity representing a smart camera intelligence event."""

    id: str
    camera_id: str
    timestamp: datetime
    category: EventCategory
    threat_level: ThreatLevel
    summary: str
    metrics: DetectionMetrics = field(default_factory=DetectionMetrics)
    provenance: list[InferenceProvenance] = field(default_factory=list)
    resident_id: str | None = None
    pet_id: str | None = None
    media_uri: str | None = None
    snapshot_uri: str | None = None
    gif_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    zone_id: str | None = None
    vehicle_id: str | None = None
    matched_entities: list[str] = field(default_factory=list)
    bookmarked: bool = False
    native_provider: str | None = None
    native_event_id: str | None = None

    def is_threat(self) -> bool:
        """Evaluate if the event represents an actionable threat."""
        return self.threat_level >= ThreatLevel.MEDIUM

    def has_resident(self) -> bool:
        """Check if a verified resident is associated with the event."""
        return self.resident_id is not None or self.category == EventCategory.VERIFIED_RESIDENT

    def has_pet(self) -> bool:
        """Check if a known household pet is associated with the event."""
        return self.pet_id is not None or self.category == EventCategory.KNOWN_PET

    def has_vehicle(self) -> bool:
        """Check if a household or detected vehicle is associated with the event."""
        return (
            self.vehicle_id is not None
            or self.category == EventCategory.VEHICLE
            or any("vehicle" in e.lower() for e in self.matched_entities)
        )

    def is_pet_elimination(self) -> bool:
        """Check if the event represents pet elimination posture."""
        return self.category == EventCategory.PET_ELIMINATION


@dataclass
class StorageStatus:
    """Storage usage metrics, quota limits, and volume telemetry for local and archive tiers."""

    volume_total_bytes: int
    volume_used_bytes: int
    volume_available_bytes: int
    volume_used_percent: float
    media_total_bytes: int
    media_breakdown: dict[str, int]
    storage_root: str
    max_storage_bytes: int
    max_storage_gb: float
    max_storage_percent: float
    media_quota_used_percent: float
    warning_threshold_percent: float = 90.0
    is_warning: bool = False
    retention_mode: str = "fifo_oldest_first"
    preserve_bookmarked: bool = True
    cleanup_interval_seconds: float = 300.0
    retention_runway_hours: float | None = None
    archive_enabled: bool = False
    archive_path: str | None = None
    archive_available: bool = False
    archive_volume_total_bytes: int = 0
    archive_volume_used_bytes: int = 0
    archive_volume_available_bytes: int = 0
    archive_volume_used_percent: float = 0.0
    archive_media_total_bytes: int = 0
    archive_media_breakdown: dict[str, int] = field(default_factory=dict)
    archive_max_storage_bytes: int = 0
    archive_max_storage_gb: float | None = None
    archive_max_storage_percent: float | None = None
    archive_quota_used_percent: float = 0.0
    archive_is_warning: bool = False


@dataclass
class EvictionResult:
    """Outcome of a FIFO storage eviction run."""

    files_migrated: int = 0
    bytes_migrated: int = 0
    files_deleted: int = 0
    bytes_freed: int = 0
    events_pruned: int = 0
    exports_deleted: int = 0


@dataclass(frozen=True)
class MotionTagState:
    """Tri-state outcome of a motion-tag capability read.

    ``supported`` is False when the device does not advertise the cloud
    ``motion-detection`` capability (for example cam v3's HL stack).
    """

    supported: bool
    enabled: bool | None = None


@dataclass(frozen=True)
class MotionTagWriteResult:
    """Outcome of a motion-tag write, including the raw transport response."""

    supported: bool
    enabled: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PanScanState:
    """Tri-state outcome of a Wyze Pan Scan capability read.

    ``supported`` is False when the device does not advertise the cloud
    ``camera-pnt`` capability (for example a fixed, non-pan camera).
    ``tracking`` reports the smart-tracking state for the UI warning only.
    """

    supported: bool
    enabled: bool | None = None
    tracking: bool | None = None


@dataclass(frozen=True)
class PanScanWriteResult:
    """Outcome of a Pan Scan write, including the raw transport response."""

    supported: bool
    enabled: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)


# The six boolean push-notification capabilities readable and writable over the
# Wyze device-management cloud lane. ``PushNotificationAction`` is deliberately
# excluded: it is an action/enum in the APK, not a boolean toggle.
PUSH_SETTING_KEYS: tuple[str, ...] = (
    "MotionPush",
    "SoundPush",
    "SmartDetectionPush",
    "LowBatteryPush",
    "AiPush",
    "PushSwitch",
)


@dataclass(frozen=True)
class PushSettingsState:
    """Outcome of a Wyze cloud push-settings read.

    ``settings`` holds the confirmed boolean per capability; capabilities the
    device does not advertise (or whose value could not be read unambiguously)
    are listed in ``unsupported`` and omitted from ``settings``.
    """

    supported: bool
    settings: dict[str, bool] = field(default_factory=dict)
    unsupported: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PushSettingsWriteResult:
    """Outcome of a single push-setting write, including the raw response."""

    supported: bool
    key: str | None = None
    enabled: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SdCoverageInterval:
    """One merged SD recording interval (UTC, half-open)."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class SdCoverageResult:
    """Outcome of a read-only per-camera SD coverage query.

    ``supported`` is False when coverage is disabled, the camera is a
    non-V3 model, the ``sd-card`` capability is absent, or no transport is
    configured. ``reason`` is a machine-readable marker in that case.
    """

    supported: bool
    intervals: list[SdCoverageInterval] = field(default_factory=list)
    reason: str | None = None


@dataclass(frozen=True)
class DeviceInfo:
    """Typed identity and connectivity read for one Ring device.

    ``device_api_id`` is the stable upstream path key. Response fields whose
    shape or casing is not yet verified live stay in ``metadata``; they are
    never promoted to a typed property.
    """

    device_api_id: str
    device_id: str | None = None
    name: str | None = None
    model: str | None = None
    kind: str | None = None
    family: str | None = None
    connection_status: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeviceHealth:
    """Derived device reachability with the redacted read metadata."""

    device_api_id: str
    reachable: bool
    connection_status: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MotionProfile:
    """Read outcome for a device motion-sensitivity profile.

    ``supported`` is False when the capability endpoint answers 404/405.
    ``profile`` holds the untouched, redacted ``motion_sensitivity_profile``
    object; every other response key stays in ``metadata``.
    """

    device_api_id: str
    supported: bool
    profile: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


@dataclass(frozen=True)
class MotionProfileWriteResult:
    """Outcome of a motion-sensitivity profile write."""

    device_api_id: str
    supported: bool = True
    profile: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeviceEventTypes:
    """Read outcome for the device notification event types.

    ``supported`` is False when the capability endpoint answers 404/405.
    """

    device_api_id: str
    supported: bool
    event_types: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


@dataclass(frozen=True)
class DeviceSettingsSnapshot:
    """Composed typed snapshot for one camera's Ring device settings."""

    camera_id: str
    supported: bool
    device: DeviceInfo | None = None
    health: DeviceHealth | None = None
    motion_profile: MotionProfile | None = None
    event_types: DeviceEventTypes | None = None
    reason: str | None = None
