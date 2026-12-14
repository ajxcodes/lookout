"""Egress port definitions for media recording, AI inference, persistence, and notifications."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from lookout.domain.identity import EntityIdentityEvidence

if TYPE_CHECKING:
    from lookout.domain.audio import MediaAudioSample
    from lookout.domain.event_filters import EventCountSummary
    from lookout.domain.histogram import EventHistogram
    from lookout.domain.models import (
        CameraEvent,
        DetectionMetrics,
        DeviceEventTypes,
        DeviceHealth,
        DeviceInfo,
        EventCategory,
        EvictionResult,
        InferenceProvenance,
        MotionProfile,
        MotionProfileWriteResult,
        MotionTagState,
        MotionTagWriteResult,
        PanScanState,
        PanScanWriteResult,
        PushSettingsState,
        PushSettingsWriteResult,
        SdCoverageResult,
        StorageStatus,
        ThreatLevel,
    )
    from lookout.domain.pagination import EventCursor
    from lookout.domain.saved_searches import SavedEventSearch
    from lookout.domain.storage import CameraMediaReference, CameraStorageUsage
    from lookout.domain.story_corrections import StoryCorrectionCount, StoryCorrectionRecord


@runtime_checkable
class VideoRecorderPort(Protocol):
    """Port for video clip capture and snapshot extraction."""

    async def record_clip(self, camera_id: str, duration_seconds: float) -> str:
        """Record video clip for given camera and duration; returns storage URI."""
        ...

    async def capture_snapshot(self, camera_id: str) -> str:
        """Capture single still snapshot image; returns storage URI."""
        ...


@runtime_checkable
class VisionInferencePort(Protocol):
    """Port for visual scene analysis and object detection."""

    async def analyze_scene(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        """Analyze scene image bytes and extract category, metrics, and provenance."""
        ...


@runtime_checkable
class AudioClassifierPort(Protocol):
    """Port for acoustic event detection and audio classification."""

    async def classify_audio(self, audio_bytes: bytes) -> tuple[str, float, InferenceProvenance]:
        """Classify audio sample returning label, confidence, and provenance."""
        ...


@runtime_checkable
class MediaAudioPort(Protocol):
    """Port for extracting the audio track that exists inside event media."""

    async def extract(
        self,
        media_uri: str,
        *,
        camera_id: str | None = None,
        start_offset: float = 0.0,
        duration: float | None = None,
    ) -> MediaAudioSample:
        """Return bounded audio bytes plus the real audio extent, never padded."""
        ...


@runtime_checkable
class FaceRecognitionPort(Protocol):
    """Port for facial detection and resident identity recognition."""

    async def identify_faces(self, image_bytes: bytes) -> list[tuple[str, float]]:
        """Identify enrolled resident faces; returns list of (resident_id, confidence)."""
        ...


@runtime_checkable
class EntityIdentityPort(Protocol):
    """Port for recognition providers supplying saved-entity identity evidence.

    Providers that cannot associate a face, pet, or vehicle with a specific box
    omit ``box_index``; the matcher then applies that evidence only to a frame
    with exactly one box of the claimed class.
    """

    async def identify_entities(self, image_bytes: bytes) -> list[EntityIdentityEvidence]:
        """Identify saved entities in an image; returns scored evidence claims."""
        ...


@runtime_checkable
class EventRepositoryPort(Protocol):
    """Port for storing and retrieving camera events."""

    async def save(self, event: CameraEvent) -> None:
        """Persist a camera event."""
        ...

    async def get_by_id(self, event_id: str) -> CameraEvent | None:
        """Retrieve an event by ID."""
        ...

    async def find(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
        cursor: EventCursor | None = None,
        corrected_only: bool = False,
    ) -> list[CameraEvent]:
        """Find events matching search criteria.

        The additive keywords compose as AND constraints: ``camera_id`` and
        ``camera_ids``, ``category`` and ``categories``, ``categories`` and
        ``exclude_categories``, and ``metadata_kinds`` (which matches either
        ``metadata.kind`` or ``metadata.trigger`` case-insensitively).

        ``cursor`` selects rows strictly older than that position in the total
        ``(timestamp DESC, id DESC)`` order, so a concurrent insert at the head
        cannot shift the page. ``corrected_only`` selects events carrying at
        least one operator story correction.
        """
        ...

    async def count(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
        corrected_only: bool = False,
    ) -> int:
        """Return the number of events matching the supplied filters.

        A zero-argument call still returns the global event total, including
        false positives; callers that want the viewer's default view pass the
        resolved predicate keywords.
        """
        ...

    async def count_by_camera(
        self,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
        corrected_only: bool = False,
    ) -> dict[str, int]:
        """Return ``camera_id -> count`` for the list predicate.

        The aggregate reuses exactly the keywords :meth:`find` and
        :meth:`count` take, so it is chip-aware and camera-scoped by
        construction. It is a scope total, never a page count: the camera
        switcher badges must not depend on how many rows the viewer has loaded.
        """
        ...

    async def histogram(
        self,
        *,
        start_time: datetime,
        end_time: datetime,
        bucket_count: int = 48,
        camera_id: str | None = None,
        category: EventCategory | None = None,
        min_threat: ThreatLevel | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        camera_ids: Sequence[str] | None = None,
        categories: Sequence[EventCategory] | None = None,
        exclude_categories: Sequence[EventCategory] | None = None,
        metadata_kinds: Sequence[str] | None = None,
        corrected_only: bool = False,
    ) -> EventHistogram:
        """Return bucketed density for the list predicate inside the window.

        ``start_time``/``end_time`` are the same predicate keywords the list
        route uses, so the bucket sum equals the filtered count over the
        window regardless of the viewer's loaded page.
        """
        ...

    async def count_summary(
        self,
        camera_id: str | None = None,
        camera_ids: Sequence[str] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        query: str | None = None,
        zone_id: str | None = None,
        entity: str | None = None,
        min_threat: ThreatLevel | None = None,
        corrected_only: bool = False,
    ) -> EventCountSummary:
        """Return one scope aggregate for the per-chip counts contract.

        Scope only: the active chip is deliberately not a parameter, so counts
        describe the current camera/time/search scope and each chip is a
        membership count. ``min_threat`` is a user scope dimension (the minimum
        severity the viewer asked for), never a chip, so it narrows the
        denominator alongside the other scope keywords.
        """
        ...

    async def delete(self, event_id: str) -> bool:
        """Delete an event by ID; returns True if deleted, False if not found."""
        ...

    async def list_camera_media_references(self, camera_id: str) -> list[CameraMediaReference]:
        """Return this camera's persisted media/snapshot references, oldest first."""
        ...


@runtime_checkable
class StoryCorrectionPort(Protocol):
    """Port for storing the operator overlay over rule-derived story actions.

    Corrections are audit data keyed by event ID but deliberately independent of
    the event row: deleting or pruning an event keeps its corrections so
    per-camera/action tuning history survives retention.
    """

    async def save_story_correction(self, record: StoryCorrectionRecord) -> None:
        """Persist one correction; a duplicate false mark raises a conflict."""
        ...

    async def get_story_correction(self, correction_id: str) -> StoryCorrectionRecord | None:
        """Retrieve one correction by ID."""
        ...

    async def list_story_corrections(
        self,
        *,
        event_id: str | None = None,
        event_ids: Sequence[str] | None = None,
        camera_id: str | None = None,
        action: str | None = None,
        kind: str | None = None,
        limit: int | None = 100,
        offset: int = 0,
    ) -> list[StoryCorrectionRecord]:
        """Return matching corrections, oldest first, with optional paging."""
        ...

    async def count_story_corrections(
        self,
        *,
        event_id: str | None = None,
        camera_id: str | None = None,
        action: str | None = None,
        kind: str | None = None,
    ) -> int:
        """Return the total number of corrections matching the same filters."""
        ...

    async def delete_story_correction(self, correction_id: str) -> bool:
        """Delete a correction (undo); returns False when it never existed."""
        ...

    async def story_correction_counts(
        self,
        *,
        camera_id: str | None = None,
        action: str | None = None,
    ) -> list[StoryCorrectionCount]:
        """Aggregate false/missed counts per ``(camera_id, action)``."""
        ...


@runtime_checkable
class SavedSearchRepositoryPort(Protocol):
    """Port for installation-scoped named event searches.

    Saved searches are viewer state, not event data: no method reads or writes
    an event row, so diagnostics, bookmarks and retention are unaffected by
    renaming, duplicating or deleting a search.
    """

    async def list_saved_searches(self) -> list[SavedEventSearch]:
        """Return every saved search in case-insensitive name order."""
        ...

    async def get_saved_search(self, search_id: str) -> SavedEventSearch | None:
        """Retrieve one saved search by ID."""
        ...

    async def create_saved_search(self, search: SavedEventSearch) -> SavedEventSearch:
        """Persist a new search; a duplicate name raises ``DuplicateSavedSearchNameError``."""
        ...

    async def update_saved_search(self, search: SavedEventSearch) -> SavedEventSearch | None:
        """Replace an existing search; ``None`` when the ID is unknown."""
        ...

    async def delete_saved_search(self, search_id: str) -> bool:
        """Delete one saved search; ``False`` when it never existed."""
        ...


@runtime_checkable
class NotificationPort(Protocol):
    """Port for dispatching alerts to external notification targets."""

    async def send_notification(
        self, event: CameraEvent, target: str, message: str | None = None
    ) -> bool:
        """Dispatch notification for an event to specified target destination."""
        ...


@runtime_checkable
class MediaTranscoderPort(Protocol):
    """Port for video normalization, preview generation, and thumbnail extraction."""

    async def normalize_mp4(self, input_path: str, output_path: str | None = None) -> str:
        """Normalize or remux video into standard faststart MP4; returns output path."""
        ...

    async def extract_frame(
        self,
        input_path: str,
        output_path: str,
        *,
        seek_seconds: float = 0.5,
    ) -> str:
        """Extract a single JPEG frame near seek_seconds; returns output path."""
        ...

    async def generate_preview_gif(
        self,
        input_path: str,
        output_path: str | None = None,
        duration_seconds: float = 2.5,
        fps: int = 6,
        width: int = 320,
    ) -> str:
        """Generate animated GIF push preview; returns output path."""
        ...

    async def generate_preview_webp(
        self,
        input_path: str,
        output_path: str | None = None,
        duration_seconds: float = 2.5,
        fps: int = 6,
        width: int = 320,
    ) -> str:
        """Generate animated WebP push preview; returns output path."""
        ...

    async def generate_thumbnails(
        self,
        input_path: str,
        output_dir: str | None = None,
        count: int = 5,
        width: int = 320,
    ) -> list[str]:
        """Extract scrubbed thumbnail stills across video duration; returns list of image paths."""
        ...


@runtime_checkable
class StorageServicePort(Protocol):
    """Port for storage quota monitoring, telemetry reporting, and FIFO eviction."""

    def get_storage_status(self) -> StorageStatus:
        """Calculate and return current dual-tier storage status."""
        ...

    async def execute_fifo_eviction(self, target_bytes: int | None = None) -> EvictionResult:
        """Execute FIFO eviction across tiers down to target bytes or low-watermark buffer."""
        ...

    def start(self) -> None:
        """Start background cleaner daemon."""
        ...

    async def stop(self) -> None:
        """Stop background cleaner daemon."""
        ...

    async def get_camera_usage(self, camera_id: str, now: Any = None) -> CameraStorageUsage | None:
        """Return one camera's storage inventory, or ``None`` when unknown."""
        ...

    async def get_camera_usages(self, now: Any = None) -> list[CameraStorageUsage]:
        """Return every configured/observed camera's storage inventory."""
        ...


@runtime_checkable
class MediaArchivalPort(Protocol):
    """Port for external media archival hooks before permanent file deletion."""

    async def on_pre_evict(self, event: CameraEvent, file_paths: list[Path]) -> None:
        """Hook invoked before permanent media file unlinking."""
        ...


@runtime_checkable
class PtzControlPort(Protocol):
    """Port for PTZ (pan/tilt/zoom) camera control with normalized speed (0.0-1.0)."""

    async def move(
        self, camera_id: str, pan: float, tilt: float, zoom: float, speed: float = 0.5
    ) -> Any:
        """Continuous move with pan/tilt/zoom deltas and normalized speed."""
        ...

    async def stop(self, camera_id: str, pan_tilt: bool = True, zoom: bool = True) -> Any:
        """Stop movement; pan_tilt and zoom independently controllable."""
        ...

    async def step(
        self, camera_id: str, direction: str, amount: float = 0.1, speed: float = 0.5
    ) -> Any:
        """Step (nudge) in a direction by amount at normalized speed."""
        ...

    async def goto_preset(self, camera_id: str, preset: str, speed: float = 0.5) -> Any:
        """Move to a named preset at normalized speed."""
        ...

    async def set_preset(self, camera_id: str, name: str) -> Any:
        """Save current position as a named preset."""
        ...

    async def list_presets(self, camera_id: str) -> Any:
        """List available presets for a camera."""
        ...

    async def get_position(self, camera_id: str) -> Any:
        """Get current pan/tilt/zoom position."""
        ...


@runtime_checkable
class IotCapabilityPort(Protocol):
    """Port for Wyze device-management IoT capability reads/writes."""

    async def get_iot_prop(
        self, device_id: str, product_model: str, *, user_id: str | None = None
    ) -> Any:
        """Read IoT capability properties for a device."""
        ...

    async def run_action(
        self, device_id: str, product_model: str, *, user_id: str | None = None
    ) -> dict[str, Any]:
        """Run a device-management action and return the raw response."""
        ...


@runtime_checkable
class MotionTagPort(Protocol):
    """Wyze motion-tag toggle (cloud device-management lane or HL camera-property lane)."""

    async def get_motion_tag(self, camera_id: str) -> MotionTagState:
        """Read the motion-tag toggle; returns an explicit unsupported state when absent."""
        ...

    async def set_motion_tag(self, camera_id: str, enabled: bool) -> MotionTagWriteResult:
        """Write the motion-tag toggle; returns an explicit unsupported result when absent."""
        ...


@runtime_checkable
class PanScanPort(Protocol):
    """Wyze Pan Scan toggle over the cloud device-management lane."""

    async def get_pan_scan(self, camera_id: str) -> PanScanState:
        """Read the Pan Scan toggle; returns an explicit unsupported state when absent."""
        ...

    async def set_pan_scan(self, camera_id: str, enabled: bool) -> PanScanWriteResult:
        """Write the Pan Scan toggle; returns an explicit unsupported result when absent."""
        ...


@runtime_checkable
class SdCoveragePort(Protocol):
    """Port for read-only per-camera SD recording coverage."""

    async def get_sd_coverage(
        self, camera_id: str, start: datetime, end: datetime
    ) -> SdCoverageResult:
        """Return merged recording intervals intersecting [start, end)."""
        ...


@runtime_checkable
class WyzePushSettingsPort(Protocol):
    """Wyze cloud push-notification settings over the device-management lane."""

    async def get_push_settings(self, camera_id: str) -> PushSettingsState:
        """Read every advertised push setting; unsupported keys are reported explicitly."""
        ...

    async def set_push_setting(
        self, camera_id: str, key: str, enabled: bool
    ) -> PushSettingsWriteResult:
        """Write one push setting; an unobserved/absent capability degrades to unsupported."""
        ...


@runtime_checkable
class HlCameraPropertyPort(Protocol):
    """Port for HL/Hualai camera-property reads and writes over a control transport."""

    async def get_property(self, camera_name: str, property_name: str) -> Any:
        """Read a camera property and return the raw transport value."""
        ...

    async def set_property(self, camera_name: str, property_name: str, value: Any) -> Any:
        """Write a camera property and return the raw transport response."""
        ...


@runtime_checkable
class ConfigStorePort(Protocol):
    """Port for persisting the in-memory configuration model.

    The config type is intentionally erased to ``Any`` so the core does not
    depend on ``lookout.config``: each adapter knows the concrete model it
    persists and where it lives.
    """

    def save(self, config: Any) -> None:
        """Persist ``config``; implementations decide the storage and format."""
        ...


@runtime_checkable
class DeviceSettingsPort(Protocol):
    """Port for typed read/write of device settings and health.

    Capability reads that the device does not expose degrade to an explicit
    ``supported=False`` result; a missing device or failed write raises a typed
    adapter error instead.
    """

    async def get_device(self, device_id: str) -> DeviceInfo:
        """Read the typed device identity/connectivity record."""
        ...

    async def get_health(self, device_id: str, *, device: DeviceInfo | None = None) -> DeviceHealth:
        """Derive reachability, reusing a supplied device read when given."""
        ...

    async def get_motion_profile(self, device_id: str) -> MotionProfile:
        """Read the motion-sensitivity profile; absent capability is unsupported."""
        ...

    async def set_motion_profile(
        self, device_id: str, profile: dict[str, Any]
    ) -> MotionProfileWriteResult:
        """Write the motion-sensitivity profile; returns the raw redacted response."""
        ...

    async def list_event_types(self, device_id: str) -> DeviceEventTypes:
        """Read notification event types; absent capability is unsupported."""
        ...
