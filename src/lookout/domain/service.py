"""Domain orchestration service for camera event processing."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from lookout.domain.acoustic import AcousticConfigLike, resolve_acoustic_category
from lookout.domain.audio import (
    AUDIO_DISABLED,
    AUDIO_UNAVAILABLE,
    AudioAnalysisSpan,
    MediaAudioSample,
    media_bounds_from_metadata,
    resolve_audio_span,
    time_window_from_payload,
    wav_duration_seconds,
)
from lookout.domain.copy import (
    UNVERIFIED_MOTION_SUMMARY_PREFIX,
    describe_pet_elimination,
    event_subject_names,
    neutral_subject_phrase_for_category,
    pet_name_for_event,
    resolve_zone_name,
    subject_sublabel,
    unknown_subject_phrase,
    unverified_motion_summary,
)
from lookout.domain.evidence import (
    PERSON_LABELS,
    has_provider_person_signal,
    has_qualifying_person,
    is_no_evidence_classification,
    is_no_evidence_vision_result,
    is_unverified_person_fallback,
    qualifying_label_boxes,
)
from lookout.domain.frame_window import (
    MediaBounds,
    TimeWindow,
    WindowPolicy,
    fit_window_to_media,
    resolve_window,
)
from lookout.domain.identity import (
    EntityIdentityEvidence,
    resident_evidence_from_matches,
)
from lookout.domain.match_explanation import (
    MatchExplanation,
    frame_match_explanation,
    record_explanation,
)
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.notification_filters import category_allowed_for_event
from lookout.domain.object_labels import is_vehicle_label
from lookout.domain.story import (
    STORY_VERSION,
    FrameObservation,
    Story,
    TimedFrame,
    build_story_relationships,
    build_timeline,
    build_tracks,
    decide_correction,
    evenly_spaced_times,
    fingerprint,
    scene_id_for,
    story_is_candidate,
    summarize_story,
)
from lookout.domain.zones import is_event_suppressed_by_zones
from lookout.ports.egress import (
    AudioClassifierPort,
    EntityIdentityPort,
    EventRepositoryPort,
    FaceRecognitionPort,
    MediaAudioPort,
    NotificationPort,
    VideoRecorderPort,
    VisionInferencePort,
)
from lookout.ports.ingress import EventIngressPort

logger = logging.getLogger(__name__)

_UNSAFE_VISION_SUMMARY_MARKERS = ("unverified", "unknown person")


def _safe_vision_summary(summary: Any) -> str | None:
    """Return a stripped, non-empty remote VLM summary safe to store verbatim."""
    if not isinstance(summary, str):
        return None
    cleaned = summary.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _UNSAFE_VISION_SUMMARY_MARKERS):
        return None
    return cleaned


def _round_seconds(value: float | None) -> float | None:
    """Round an optional seconds value for stable metadata output."""
    return None if value is None else round(float(value), 3)


def parse_event_timestamp(raw_ts: Any) -> datetime:
    """Normalize an optional ISO string, epoch number, or datetime to UTC datetime."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return datetime.now(UTC)
    if isinstance(raw_ts, datetime):
        return raw_ts.replace(tzinfo=UTC) if raw_ts.tzinfo is None else raw_ts.astimezone(UTC)
    if isinstance(raw_ts, (int, float)):
        try:
            num = float(raw_ts)
            if abs(num) >= 1e12:
                num /= 1000.0
            return datetime.fromtimestamp(num, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return datetime.now(UTC)
    if isinstance(raw_ts, str):
        stripped = raw_ts.strip()
        if not stripped:
            return datetime.now(UTC)
        try:
            dt = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
        try:
            num = float(stripped)
            if abs(num) >= 1e12:
                num /= 1000.0
            return datetime.fromtimestamp(num, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return datetime.now(UTC)
    return datetime.now(UTC)


try:
    from lookout.domain.ptz_service import PtzControlService as PtzControlService
except Exception:  # pragma: no cover
    PtzControlService = None  # type: ignore

try:
    from lookout.domain.native_ingestion_service import (
        NativeIngestionService as NativeIngestionService,
    )
except Exception:  # pragma: no cover
    NativeIngestionService = None  # type: ignore


class EventProcessingService(EventIngressPort):
    """Core domain orchestrator coordinating ingress, inference, evaluation, and dispatch."""

    def __init__(
        self,
        repository: EventRepositoryPort,
        notification: NotificationPort | None = None,
        video_recorder: VideoRecorderPort | None = None,
        vision_inference: VisionInferencePort | None = None,
        audio_classifier: AudioClassifierPort | None = None,
        face_recognition: FaceRecognitionPort | None = None,
        light_ml_detector: Any = None,
        illumination_filter: Any = None,
        pet_classifier: Any = None,
        zone_evaluator: Any = None,
        entity_matcher: Any = None,
        identity_provider: EntityIdentityPort | None = None,
        notification_threshold: ThreatLevel = ThreatLevel.LOW,
        notification_target: str = "default",
        config: Any = None,
        audio_config: AcousticConfigLike | None = None,
        media_audio: MediaAudioPort | None = None,
        continuous_audio_source: Callable[
            [str, TimeWindow, float | None], Awaitable[MediaAudioSample | None]
        ]
        | None = None,
    ) -> None:
        self.repository = repository
        self.notification = notification
        self.video_recorder = video_recorder
        self.vision_inference = vision_inference
        self.audio_classifier = audio_classifier
        self.face_recognition = face_recognition
        self.light_ml_detector = light_ml_detector
        self.illumination_filter = illumination_filter
        self.pet_classifier = pet_classifier
        self.zone_evaluator = zone_evaluator
        self.entity_matcher = entity_matcher
        self.identity_provider = identity_provider
        self.notification_threshold = notification_threshold
        self.notification_target = notification_target
        self.config = config
        self.audio_config = audio_config or (
            getattr(config, "audio_classifier", None) if config is not None else None
        )
        self.media_audio = media_audio
        self._continuous_audio_source = continuous_audio_source

    @staticmethod
    def _is_unresolved(category: EventCategory) -> bool:
        """True only while a category has not been resolved by a trusted signal."""
        return category in (EventCategory.ABSTAINED, EventCategory.UNKNOWN_VISITOR)

    @staticmethod
    def _subject_summary(event: CameraEvent | SimpleNamespace) -> str:
        """Build a normal subject-aware summary (no unverified/no-person-claim fallback)."""
        camera_id = event.camera_id
        category = event.category
        boxes = event.metrics.bounding_boxes if event.metrics is not None else []
        matched_entities = list(getattr(event, "matched_entities", None) or [])
        subject_names = event_subject_names(boxes, category)
        subject_phrase = unknown_subject_phrase(boxes, category)
        sublabel = subject_sublabel(boxes, category)
        if subject_names:
            subject = ", ".join(subject_names)
        elif subject_phrase is not None:
            subject = f"{subject_phrase} ({sublabel})" if sublabel is not None else subject_phrase
        elif matched_entities:
            subject = ", ".join(matched_entities)
        elif sublabel is not None:
            subject = sublabel
        else:
            subject = neutral_subject_phrase_for_category(category) or category.value.replace(
                "_", " "
            )
        return f"Detected {subject} on camera {camera_id}"

    @staticmethod
    def _person_box_confidence_max(boxes: list[BoundingBox] | None) -> float:
        """Return the max confidence among person-labeled boxes (0.0 if none)."""
        person_boxes = qualifying_label_boxes(boxes, PERSON_LABELS, threshold=0.0)
        if not person_boxes:
            return 0.0
        return max(float(getattr(box, "confidence", 0.0)) for box in person_boxes)

    @staticmethod
    def _record_pass2_conflict(
        event: CameraEvent | SimpleNamespace,
        *,
        source: str,
        proposed_category: EventCategory,
        kept_category: EventCategory,
        reason: str,
        person_box_confidence_max: float,
        threshold: float,
    ) -> None:
        """Append an auditable Pass 2 conflict record to event metadata."""
        if event.metadata is None:
            event.metadata = {}
        conflicts = event.metadata.get("pass2_conflicts")
        if not isinstance(conflicts, list):
            conflicts = []
            event.metadata["pass2_conflicts"] = conflicts
        conflicts.append(
            {
                "source": source,
                "proposed_category": proposed_category.value,
                "kept_category": kept_category.value,
                "reason": reason,
                "person_box_confidence_max": round(float(person_box_confidence_max), 6),
                "threshold": float(threshold),
            }
        )

    def _audio_capability(self) -> tuple[bool, str | None, dict[str, Any]]:
        """Return ``(available, reason, status)`` for the wired audio classifier."""
        classifier = self.audio_classifier
        if classifier is None:
            return False, "audio_classifier_disabled", {"available": False}
        status_fn = getattr(classifier, "status", None)
        if not callable(status_fn):
            # A duck-typed test/stub classifier without a capability report is
            # treated as available so legacy stubs keep classifying.
            return True, None, {}
        try:
            status = status_fn() or {}
        except Exception:  # noqa: BLE001 - capability is never allowed to fail ingest
            return True, None, {}
        if not isinstance(status, dict):
            return True, None, {}
        available = bool(status.get("available", True))
        reason = None
        if not available:
            reason = status.get("reason") or "model_unavailable"
        return available, reason, status

    def _camera_audio_opt_out(self, camera_id: str | None) -> bool:
        """True only for an explicit per-camera acoustic-classification opt-out.

        The global switch keeps its existing ``audio_classifier_disabled``
        reason; only an explicit ``audio_classification_enabled is False`` on the
        camera resolves to ``audio_disabled``.
        """
        if not camera_id:
            return False
        config = self.config
        if config is None:
            return False
        for camera in getattr(config, "cameras", None) or []:
            if str(getattr(camera, "id", "")) == str(camera_id):
                return getattr(camera, "audio_classification_enabled", None) is False
        return False

    async def _apply_audio_classification(
        self,
        metadata: dict[str, Any],
        *,
        audio_bytes: bytes | None,
        span: AudioAnalysisSpan | None,
        window: TimeWindow | None = None,
        media_bounds: MediaBounds | None = None,
        record_audio: bool | None = None,
        requested_duration_seconds: float | None = None,
        provenance: list[InferenceProvenance] | None = None,
        camera_id: str | None = None,
    ) -> tuple[EventCategory | None, str | None]:
        """Classify one bounded audio span and persist one honest audio block.

        This is the single shared path for Stage 1 ingestion and Pass 2 media
        enrichment. It never classifies when the capability or the media audio is
        unavailable, and it records the exact span that was analyzed.
        """
        available, capability_reason, _status = self._audio_capability()
        model_name = getattr(self.audio_config, "model_path", None)
        media_duration: float | None = None
        if media_bounds is not None:
            media_duration = media_bounds.duration_seconds

        if self._camera_audio_opt_out(camera_id):
            metadata["audio_classification"] = {
                "status": AUDIO_DISABLED,
                "reason": "audio_disabled",
                "source": "camera",
                "available": False,
                "model": model_name,
                "pet_vocalization": False,
                "audio_started_at": None,
                "audio_duration_seconds": None,
                "requested_duration_seconds": _round_seconds(requested_duration_seconds),
                "media_duration_seconds": _round_seconds(media_duration),
            }
            metadata["audio_state"] = AUDIO_DISABLED
            metadata["audio_reason"] = "audio_disabled"
            return None, None

        if self.audio_classifier is None or capability_reason == "audio_classifier_disabled":
            metadata["audio_classification"] = {
                "status": AUDIO_DISABLED,
                "reason": "audio_classifier_disabled",
                "available": False,
                "model": model_name,
                "pet_vocalization": False,
                "audio_started_at": None,
                "audio_duration_seconds": None,
                "requested_duration_seconds": requested_duration_seconds,
                "media_duration_seconds": media_duration,
            }
            metadata["audio_state"] = AUDIO_DISABLED
            metadata["audio_reason"] = "audio_classifier_disabled"
            return None, None

        if not available:
            reason = capability_reason or "model_unavailable"
            metadata["audio_classification"] = {
                "status": AUDIO_UNAVAILABLE,
                "reason": reason,
                "available": False,
                "model": model_name,
                "pet_vocalization": False,
                "audio_started_at": None,
                "audio_duration_seconds": None,
                "requested_duration_seconds": _round_seconds(requested_duration_seconds),
                "media_duration_seconds": _round_seconds(media_duration),
            }
            metadata["audio_state"] = AUDIO_UNAVAILABLE
            metadata["audio_reason"] = reason
            return None, None

        if span is None:
            span = resolve_audio_span(
                window=window,
                media_bounds=media_bounds,
                audio_started_at=None,
                audio_duration_seconds=None,
                requested_duration_seconds=requested_duration_seconds,
                record_audio=record_audio,
                unavailable_reason="media_unavailable",
            )

        if span.status in (AUDIO_UNAVAILABLE, AUDIO_DISABLED):
            metadata["audio_classification"] = {
                "status": span.status,
                "reason": span.reason,
                "available": True,
                "model": model_name,
                "pet_vocalization": False,
                "audio_started_at": span.started_at.isoformat()
                if span.started_at is not None
                else None,
                "audio_duration_seconds": _round_seconds(span.duration_seconds),
                "requested_duration_seconds": _round_seconds(span.requested_duration_seconds),
                "media_duration_seconds": _round_seconds(media_duration),
            }
            metadata["audio_state"] = span.status
            metadata["audio_reason"] = span.reason
            return None, None

        label, confidence, audio_prov = await self.audio_classifier.classify_audio(
            audio_bytes or b""
        )
        if provenance is not None:
            provenance.append(audio_prov)
        audio_category, audio_reason = resolve_acoustic_category(
            label, confidence, self.audio_config
        )
        pet_labels = getattr(
            self.audio_config, "pet_labels", ("dog_bark", "dog_whimper", "cat_meow")
        )
        pet_vocalization = label in tuple(pet_labels or ())
        metadata["audio_classification"] = {
            "status": span.status,
            "reason": span.reason,
            "available": True,
            "model": model_name,
            "label": label,
            "confidence": _round_seconds(confidence),
            "benign": audio_category is None,
            "pet_vocalization": pet_vocalization,
            "audio_started_at": span.started_at.isoformat()
            if span.started_at is not None
            else None,
            "audio_duration_seconds": _round_seconds(span.duration_seconds),
            "requested_duration_seconds": _round_seconds(span.requested_duration_seconds),
            "media_duration_seconds": _round_seconds(media_duration),
        }
        metadata["audio_state"] = span.status
        metadata["audio_reason"] = span.reason
        return audio_category, audio_reason

    @staticmethod
    def _event_pet_name(event: CameraEvent) -> str | None:
        """Return the best available pet display name, never a synthesized one."""
        return pet_name_for_event(event)

    @staticmethod
    def _merge_identity_evidence(
        evidence: list[EntityIdentityEvidence],
    ) -> list[EntityIdentityEvidence]:
        """Dedupe evidence by target, keeping the strongest claim for each."""
        merged: dict[tuple[str, str, int | None], EntityIdentityEvidence] = {}
        for item in evidence:
            key = (item.entity_type, item.entity_id, item.box_index)
            existing = merged.get(key)
            if existing is None or item.confidence > existing.confidence:
                merged[key] = item
        return list(merged.values())

    async def _identify_faces(self, image_bytes: bytes) -> list[tuple[str, float]]:
        """Return best-effort face matches; recognition failure degrades to none."""
        if self.face_recognition is None:
            return []
        try:
            result: Any = self.face_recognition.identify_faces(image_bytes)
            if inspect.isawaitable(result):
                result = await result
        except Exception:  # noqa: BLE001 - recognition is best effort
            logger.debug("Face recognition failed during ingest", exc_info=True)
            return []
        return list(result or [])

    async def _provider_evidence(self, image_bytes: bytes) -> list[EntityIdentityEvidence]:
        """Return best-effort evidence from the configured identity provider."""
        if self.identity_provider is None:
            return []
        try:
            result: Any = self.identity_provider.identify_entities(image_bytes)
            if inspect.isawaitable(result):
                result = await result
        except Exception:  # noqa: BLE001 - recognition is best effort
            logger.debug("Identity provider failed during ingest", exc_info=True)
            return []
        return list(result or [])

    async def _identity_evidence(
        self,
        image_bytes: bytes,
        *,
        face_matches: list[tuple[str, float]] | None = None,
    ) -> list[EntityIdentityEvidence]:
        """Combine provider evidence with resident face evidence, deduped."""
        evidence = await self._provider_evidence(image_bytes)
        matches = (
            face_matches if face_matches is not None else await self._identify_faces(image_bytes)
        )
        evidence.extend(resident_evidence_from_matches(matches))
        return self._merge_identity_evidence(evidence)

    def _resident_display_name(self, resident_id: str) -> str | None:
        """Return the catalog/config display name for a resident id, never the id."""
        catalogs: list[Any] = []
        residents = getattr(self.entity_matcher, "residents", None)
        if residents:
            catalogs.append(residents)
        configured = getattr(self.config, "residents", None)
        if configured:
            catalogs.append(configured)
        for catalog in catalogs:
            for resident in catalog:
                if getattr(resident, "id", None) != resident_id:
                    continue
                name = getattr(resident, "name", None)
                if isinstance(name, str) and name.strip():
                    return name
                return None
        return None

    def _posture_min_frames(self) -> int:
        """Resolve the configured consecutive-evidence requirement."""
        detector_value = getattr(self.light_ml_detector, "posture_min_frames", None)
        if isinstance(detector_value, int) and detector_value > 0:
            return detector_value
        light_ml = getattr(self.config, "light_ml", None)
        configured = getattr(light_ml, "elimination_min_frames", None)
        if isinstance(configured, int) and configured > 0:
            return configured
        return 3

    def _evidence_confidence_threshold(self) -> float:
        """Resolve the cascade confidence floor used by the no-evidence gate."""
        cascade = getattr(self.config, "cascade", None)
        configured = getattr(cascade, "min_confidence", 0.5)
        try:
            return float(configured)
        except (TypeError, ValueError):
            return 0.5

    def _matcher_policy(self) -> tuple[float, float, float | None]:
        """Return the matcher's (min_confidence, ambiguity_margin, photo floor)."""
        matcher = self.entity_matcher
        raw_min = getattr(matcher, "min_confidence", 0.6)
        raw_margin = getattr(matcher, "ambiguity_margin", 0.1)
        photo_matcher = getattr(matcher, "photo_matcher", None)
        raw_photo = getattr(photo_matcher, "min_similarity", None)
        try:
            min_confidence = float(raw_min)
        except (TypeError, ValueError):
            min_confidence = 0.6
        try:
            ambiguity_margin = float(raw_margin)
        except (TypeError, ValueError):
            ambiguity_margin = 0.1
        try:
            photo_threshold = float(raw_photo) if raw_photo is not None else None
        except (TypeError, ValueError):
            photo_threshold = None
        return min_confidence, ambiguity_margin, photo_threshold

    def _match_entities(
        self,
        boxes: list[BoundingBox],
        frame_bytes: bytes,
        evidence: list[EntityIdentityEvidence],
        camera_id: str | None = None,
    ) -> tuple[
        list[BoundingBox],
        list[str],
        str | None,
        str | None,
        str | None,
        MatchExplanation | None,
    ]:
        """Match boxes through the detailed entry point when the matcher has it.

        Duck-typed/stub matchers that only expose the legacy tuple method keep
        working unchanged; their decision is simply not explained.
        """
        matcher = self.entity_matcher
        detailed = getattr(matcher, "match_entities_detailed", None)
        if callable(detailed):
            try:
                result = detailed(
                    boxes,
                    frame_bytes=frame_bytes,
                    evidence=evidence,
                    camera_id=camera_id,
                )
            except TypeError:
                result = detailed(boxes, frame_bytes=frame_bytes, evidence=evidence)
            return (
                result.annotated_boxes,
                result.matched_names,
                result.resident_id,
                result.pet_id,
                result.vehicle_id,
                result.explanation,
            )
        try:
            annotated, names, resident_id, pet_id, vehicle_id = matcher.match_entities_for_boxes(
                boxes,
                frame_bytes=frame_bytes,
                evidence=evidence,
                camera_id=camera_id,
            )
        except TypeError:
            annotated, names, resident_id, pet_id, vehicle_id = matcher.match_entities_for_boxes(
                boxes,
                frame_bytes=frame_bytes,
                evidence=evidence,
            )
        return annotated, names, resident_id, pet_id, vehicle_id, None

    def _story_settings(self) -> Any:
        return getattr(self.config, "story", None)

    def _stationary_suppression_enabled(self, camera_id: str | None) -> bool:
        """Resolve the effective parked/stationary suppression toggle for a camera."""
        story_cfg = self._story_settings()
        enabled = bool(getattr(story_cfg, "suppress_stationary_objects", True))
        if camera_id and self.config is not None:
            for camera in getattr(self.config, "cameras", None) or []:
                if str(getattr(camera, "id", "")) == str(camera_id):
                    override = getattr(camera, "suppress_stationary_objects", None)
                    if override is not None:
                        enabled = bool(override)
                    if getattr(camera, "ignore_stationary_vehicles", False):
                        enabled = True
                    break
        return enabled

    def _story_detector_confidence_threshold(self, camera_id: str | None) -> float:
        """Resolve the effective Pass 2 detector floor (issue #318).

        The story floor is the single source of truth for story admission: the
        detector must not drop boxes the story is configured to accept. A
        per-camera override may lower/raise the detector floor, but the
        effective floor is clamped to min(detector_floor, story_floor).
        """
        story_cfg = self._story_settings()
        story_floor_raw = getattr(story_cfg, "min_track_confidence", None)
        story_floor = 0.35 if story_floor_raw is None else float(story_floor_raw)
        light_cfg = getattr(self.config, "light_ml", None)
        detector_floor_raw = getattr(light_cfg, "confidence_threshold", None)
        detector_floor = 0.45 if detector_floor_raw is None else float(detector_floor_raw)
        if camera_id and self.config is not None:
            for camera in getattr(self.config, "cameras", None) or []:
                if str(getattr(camera, "id", "")) == str(camera_id):
                    override = getattr(camera, "light_ml_confidence_threshold", None)
                    if override is not None:
                        detector_floor = float(override)
                    break
        return min(detector_floor, story_floor)

    def _story_detector_tile_inference(self, camera_id: str | None) -> bool:
        """Resolve effective tiled-inference setting for a camera (issue #321)."""
        light_cfg = getattr(self.config, "light_ml", None)
        enabled = bool(getattr(light_cfg, "tile_inference", False))
        if camera_id and self.config is not None:
            for camera in getattr(self.config, "cameras", None) or []:
                if str(getattr(camera, "id", "")) == str(camera_id):
                    override = getattr(camera, "light_ml_tile_inference", None)
                    if override is not None:
                        enabled = bool(override)
                    break
        return enabled

    def _resolve_story_window(
        self,
        payload: dict[str, Any] | None,
        frames: list[TimedFrame],
        anchor: datetime,
    ) -> TimeWindow:
        if isinstance(payload, dict):
            try:
                start = datetime.fromisoformat(str(payload["start"]).replace("Z", "+00:00"))
                end = datetime.fromisoformat(str(payload["end"]).replace("Z", "+00:00"))
            except (KeyError, TypeError, ValueError):
                start = end = None  # type: ignore[assignment]
            if start is not None and end is not None and end > start:
                return TimeWindow(
                    start=start.astimezone(UTC),
                    end=end.astimezone(UTC),
                    extended_before=float(payload.get("extended_before", 0.0) or 0.0),
                    extended_after=float(payload.get("extended_after", 0.0) or 0.0),
                )
        if frames:
            start = min(frame.at for frame in frames)
            end = max(frame.at for frame in frames)
            if end > start:
                return TimeWindow(start=start.astimezone(UTC), end=end.astimezone(UTC))
        continuous = getattr(self.config, "continuous_recording", None)
        policy = WindowPolicy(
            pre_seconds=float(getattr(continuous, "window_pre_seconds", 5.0) or 5.0),
            post_seconds=float(getattr(continuous, "window_post_seconds", 5.0) or 5.0),
            max_side_seconds=float(getattr(continuous, "window_max_side_seconds", 30.0) or 30.0),
            step_seconds=float(getattr(continuous, "window_step_seconds", 5.0) or 5.0),
            quiet_seconds=float(getattr(continuous, "window_quiet_seconds", 5.0) or 5.0),
        )
        return resolve_window(anchor, [frame.at for frame in frames], policy)

    @staticmethod
    def _evaluate_threat_level(category: EventCategory) -> ThreatLevel:
        """Map event category to domain default threat level."""
        match category:
            case (
                EventCategory.VERIFIED_RESIDENT
                | EventCategory.KNOWN_PET
                | EventCategory.FALSE_POSITIVE
                | EventCategory.PET_ELIMINATION
                | EventCategory.ABSTAINED
                | EventCategory.MANUAL_CAPTURE
            ):
                return ThreatLevel.INFO
            case (
                EventCategory.COURIER_DELIVERY
                | EventCategory.FOOD_DELIVERY
                | EventCategory.PACKAGE_EVENT
                | EventCategory.VEHICLE
                | EventCategory.ANIMAL_WILDLIFE
            ):
                return ThreatLevel.LOW
            case EventCategory.UNKNOWN_VISITOR:
                return ThreatLevel.MEDIUM
            case EventCategory.ACOUSTIC_ANOMALY:
                return ThreatLevel.HIGH
            case EventCategory.SECURITY_INTRUSION:
                return ThreatLevel.CRITICAL
            case _:
                return ThreatLevel.LOW

    @staticmethod
    def _native_identity(metadata: dict[str, Any]) -> tuple[str | None, str | None]:
        """Extract the durable native provider/id pair from adapter metadata."""
        nested = metadata.get("metadata")
        provider: Any = nested.get("provider") if isinstance(nested, dict) else None
        if not isinstance(provider, str) or not provider.strip():
            provider = metadata.get("provider")
        if not isinstance(provider, str) or not provider.strip():
            provider = metadata.get("native_provider")
        if not isinstance(provider, str):
            return None, None
        native_provider = provider.strip().lower()
        if native_provider not in ("wyze", "ring"):
            return None, None

        native_event_id: Any = metadata.get("event_id")
        if not isinstance(native_event_id, str) or not native_event_id:
            native_event_id = nested.get("event_id") if isinstance(nested, dict) else None
        if not isinstance(native_event_id, str) or not native_event_id:
            native_event_id = metadata.get("native_event_id")
        if not isinstance(native_event_id, str) or not native_event_id:
            raw_id = metadata.get("id")
            if (
                isinstance(raw_id, str)
                and raw_id.startswith("ring-")
                and len(raw_id) > len("ring-")
            ):
                native_event_id = raw_id[len("ring-") :]
        if not isinstance(native_event_id, str) or not native_event_id:
            kind = metadata.get("kind") or metadata.get("alarm_type") or ""
            native_event_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{native_provider}:{metadata.get('timestamp')}:{kind}",
                )
            )
        return native_provider, native_event_id

    async def ingest_raw_event(
        self, camera_id: str, payload: bytes | dict[str, Any]
    ) -> CameraEvent:
        """Classify an incoming raw trigger, then persist and dispatch it."""
        return await self.process_event(await self.classify_raw_event(camera_id, payload))

    async def classify_raw_event(
        self, camera_id: str, payload: bytes | dict[str, Any]
    ) -> CameraEvent:
        """Classify an incoming raw trigger into a fully evaluated CameraEvent.

        Persistence is deliberately separate: the local-candidate pre-filter
        decides whether a classified candidate deserves a row, so this method
        never saves or notifies.
        """
        image_bytes = b""
        audio_bytes: bytes | None = None
        metadata: dict[str, Any] = {}

        if isinstance(payload, dict):
            raw_img = payload.get("image")
            if isinstance(raw_img, bytes):
                image_bytes = raw_img
            raw_audio = payload.get("audio")
            if isinstance(raw_audio, bytes):
                audio_bytes = raw_audio
            raw_meta = payload.get("metadata")
            if isinstance(raw_meta, dict):
                metadata = raw_meta
        elif isinstance(payload, bytes):
            image_bytes = payload

        native_provider, native_event_id = self._native_identity(metadata)

        snapshot_uri: str | None = None
        media_uri: str | None = None
        if isinstance(payload, dict):
            raw_snap = payload.get("snapshot_uri")
            if isinstance(raw_snap, str):
                snapshot_uri = raw_snap
            raw_media = payload.get("media_uri")
            if isinstance(raw_media, str):
                media_uri = raw_media
        if self.video_recorder is not None:
            snapshot_uri = await self.video_recorder.capture_snapshot(camera_id)
            media_uri = await self.video_recorder.record_clip(camera_id, 10.0)

        category = EventCategory.ABSTAINED
        abstain_reason: str | None = None
        metrics = DetectionMetrics()
        provenance: list[InferenceProvenance] = []
        resident_id: str | None = None
        pet_id: str | None = None
        zone_id: str | None = None
        zone_name: str | None = None
        vehicle_id: str | None = None
        matched_entities: list[str] = []
        summary = ""
        vision_summary: str | None = None

        # Local candidates may explicitly bypass AI (camera detection_ai_enabled
        # false). Only a local payload can carry the flag; provider payloads are
        # never affected.
        skip_ai = bool(
            isinstance(payload, dict)
            and metadata.get("local_candidate") is True
            and payload.get("skip_ai") is True
        )

        event_ts = self._parse_event_timestamp(
            metadata.get("timestamp")
            or (payload.get("timestamp") if isinstance(payload, dict) else None)
        )

        # Stage 1: Illumination pre-filter
        is_glare = False
        if not skip_ai and self.illumination_filter is not None and image_bytes:
            glare_res = self.illumination_filter.evaluate_frame(image_bytes)
            if getattr(glare_res, "is_glare", False):
                is_glare = True
                category = EventCategory.FALSE_POSITIVE
                reason = getattr(glare_res, "rejection_reason", "excessive glare")
                summary = f"False trigger rejected: {reason}"

        if skip_ai:
            # No illumination filter, detector, vision cascade, face, or audio:
            # persist the motion event unresolved so the timeline still works.
            abstain_reason = "ai_disabled_for_camera"
            summary = f"Unclassified activity on camera {camera_id}"
            threat_level = self._evaluate_threat_level(category)
        elif not is_glare:
            # Identity evidence is computed once per ingest and reused by the
            # matcher, the face block, and the Pass 2 story path. Recognition is
            # best effort: failure degrades to unknown, never a blocked ingest.
            face_matches: list[tuple[str, float]] = []
            identity_evidence: list[EntityIdentityEvidence] = []
            if image_bytes:
                face_matches = await self._identify_faces(image_bytes)
                identity_evidence = await self._identity_evidence(
                    image_bytes, face_matches=face_matches
                )

            # Stage 1: Light ML Object Detector
            if self.light_ml_detector is not None and image_bytes:
                story_tile = self._story_detector_tile_inference(camera_id)
                try:
                    boxes, latency_ms = self.light_ml_detector.detect_objects(
                        image_bytes, tile_inference=story_tile
                    )
                except TypeError:
                    boxes, latency_ms = self.light_ml_detector.detect_objects(image_bytes)
                metrics.bounding_boxes = boxes
                metrics.total_latency_ms = latency_ms

                # Pet elimination posture classifier. Only validated structured
                # keypoint evidence may promote a pet to PET_ELIMINATION; a box
                # alone defaults the event to KNOWN_PET.
                pet_boxes = [b for b in boxes if b.label in ("dog", "cat", "pet")]
                if self.pet_classifier is not None and pet_boxes:
                    posture_res = self.pet_classifier.classify_posture(pet_boxes[0])
                    posture_telemetry = getattr(posture_res, "telemetry", None) or {}
                    metrics.posture_telemetry = posture_telemetry
                    is_confirmed = bool(
                        getattr(posture_res, "is_elimination", False)
                        and getattr(posture_res, "confirmed", False)
                    )
                    if is_confirmed:
                        candidate_category = EventCategory.PET_ELIMINATION
                    else:
                        if getattr(posture_res, "is_elimination", False):
                            metadata["posture_candidate"] = posture_telemetry
                        candidate_category = EventCategory.KNOWN_PET
                    if self._is_unresolved(category):
                        category = candidate_category
                    source = getattr(posture_res, "source", "none")
                    reason = getattr(posture_res, "reason", "")
                    aspect_ratio = (
                        posture_telemetry.get("aspect_ratio")
                        if isinstance(posture_telemetry, dict)
                        else None
                    )
                    aspect_text = (
                        f"{float(aspect_ratio):.4f}"
                        if isinstance(aspect_ratio, (int, float))
                        else "na"
                    )
                    provenance.append(
                        InferenceProvenance(
                            provider="local_edge",
                            model_name="pet-posture",
                            latency_ms=0.0,
                            confidence=float(getattr(posture_res, "confidence", 0.0)),
                            raw_output=(
                                f"posture={candidate_category.value}:source={source}:"
                                f"confirmed={is_confirmed}:reason={reason}:"
                                f"aspect_ratio={aspect_text}"
                            ),
                        )
                    )
                elif pet_boxes and self._is_unresolved(category):
                    category = EventCategory.KNOWN_PET

                # Spatial zone evaluator
                if self.zone_evaluator is not None and boxes:
                    ref_box = next((b for b in boxes if b.label in ("dog", "cat", "pet")), boxes[0])
                    resolved_zone = self.zone_evaluator.resolve_zone(ref_box, camera_id=camera_id)
                    if resolved_zone is not None:
                        zone_id = getattr(resolved_zone, "id", None)
                        metrics.zone_id = zone_id
                zone_name = resolve_zone_name(self.config, zone_id)
                if zone_name is not None:
                    metadata["zone_name"] = zone_name

                # Entity catalog matcher
                if self.entity_matcher is not None and boxes:
                    (
                        ann_boxes,
                        m_names,
                        r_id,
                        p_id,
                        v_id,
                        explanation,
                    ) = self._match_entities(
                        boxes, image_bytes, identity_evidence, camera_id=camera_id
                    )
                    metrics.bounding_boxes = ann_boxes
                    matched_entities = list(m_names)
                    metrics.tracked_entities = list(m_names)
                    if explanation is not None:
                        record_explanation(metadata, explanation)
                    if r_id:
                        resident_id = r_id
                    if p_id:
                        pet_id = p_id
                    if v_id:
                        vehicle_id = v_id

                    # The catalog is authoritative: a matched entity resolves the
                    # category so later VLM/audio stages cannot downgrade it.
                    if self._is_unresolved(category):
                        if r_id:
                            category = EventCategory.VERIFIED_RESIDENT
                        elif p_id:
                            category = EventCategory.KNOWN_PET
                        elif v_id:
                            evidence_threshold = self._evidence_confidence_threshold()
                            boxes = metrics.bounding_boxes
                            if has_qualifying_person(boxes, threshold=evidence_threshold):
                                self._record_pass2_conflict(
                                    SimpleNamespace(metadata=metadata),
                                    source="entity_matcher",
                                    proposed_category=EventCategory.VEHICLE,
                                    kept_category=category,
                                    reason="person_subject_precedence",
                                    person_box_confidence_max=self._person_box_confidence_max(
                                        boxes
                                    ),
                                    threshold=evidence_threshold,
                                )
                            else:
                                category = EventCategory.VEHICLE

            # Stage 2: Heavy VLM Cascade (only while the event is unresolved)
            if self.vision_inference is not None and image_bytes and self._is_unresolved(category):
                vis_cat, vis_metrics, vis_prov = await self.vision_inference.analyze_scene(
                    image_bytes
                )
                vision_summary = _safe_vision_summary(getattr(vis_prov, "summary", None))
                evidence_threshold = self._evidence_confidence_threshold()
                if vis_cat == EventCategory.VEHICLE and has_qualifying_person(
                    metrics.bounding_boxes, threshold=evidence_threshold
                ):
                    self._record_pass2_conflict(
                        SimpleNamespace(metadata=metadata),
                        source="vision_cascade",
                        proposed_category=EventCategory.VEHICLE,
                        kept_category=category,
                        reason="person_subject_precedence",
                        person_box_confidence_max=self._person_box_confidence_max(
                            metrics.bounding_boxes
                        ),
                        threshold=evidence_threshold,
                    )
                else:
                    category = vis_cat
                    if getattr(vis_prov, "abstain_reason", None):
                        abstain_reason = vis_prov.abstain_reason
                    if not metrics.bounding_boxes:
                        metrics = vis_metrics
                provenance.append(vis_prov)

                # A false positive with no object evidence is an abstention, not
                # a resolved rejection. Demoting it lets a meaningful provider
                # tag (Pet/Person/Vehicle) resolve the event below.
                if is_no_evidence_vision_result(category, metrics, vis_prov, evidence_threshold):
                    category = EventCategory.ABSTAINED
                    abstain_reason = getattr(vis_prov, "abstain_reason", None) or "no_detections"

            if (
                self.face_recognition is not None
                and image_bytes
                and not resident_id
                and face_matches
            ):
                best_face, _ = face_matches[0]
                resident_id = best_face
                category = EventCategory.VERIFIED_RESIDENT
                display_name = self._resident_display_name(best_face)
                if display_name is not None and display_name not in matched_entities:
                    matched_entities.append(display_name)

                # The face-only fallback applies a name with no detection box.
                # Explain that decision from the same evidence and policy without
                # fabricating a box.
                frame_evidence = any(
                    item.entity_type == "resident" and item.entity_id == best_face
                    for item in identity_evidence
                )
                boxed = any(box.entity_id == best_face for box in (metrics.bounding_boxes or []))
                if frame_evidence and not boxed:
                    policy_min, policy_margin, photo_floor = self._matcher_policy()
                    record_explanation(
                        metadata,
                        frame_match_explanation(
                            identity_evidence,
                            entity_type="resident",
                            entity_id=best_face,
                            entity_name=display_name,
                            label="person",
                            min_confidence=policy_min,
                            ambiguity_margin=policy_margin,
                            photo_threshold=photo_floor,
                        ),
                    )

            if self.audio_classifier is not None and audio_bytes:
                wav_duration = wav_duration_seconds(audio_bytes)
                if wav_duration is not None and wav_duration > 0:
                    audio_window = TimeWindow(
                        start=event_ts, end=event_ts + timedelta(seconds=wav_duration)
                    )
                    audio_span = resolve_audio_span(
                        window=audio_window,
                        media_bounds=None,
                        audio_started_at=event_ts,
                        audio_duration_seconds=wav_duration,
                        requested_duration_seconds=wav_duration,
                    )
                else:
                    # A legacy caller blob with no readable header still
                    # classifies, but records an unmeasured analyzed span.
                    audio_window = None
                    audio_span = resolve_audio_span(
                        window=None,
                        media_bounds=None,
                        audio_started_at=event_ts,
                        audio_duration_seconds=None,
                        requested_duration_seconds=None,
                        duration_unbounded=True,
                    )
                audio_category, audio_reason = await self._apply_audio_classification(
                    metadata,
                    audio_bytes=audio_bytes,
                    span=audio_span,
                    window=audio_window,
                    provenance=provenance,
                    camera_id=camera_id,
                )
                if audio_category is not None and self._is_unresolved(category):
                    category = audio_category
                elif audio_reason and self._is_unresolved(category):
                    abstain_reason = audio_reason

            alarm_type = str(metadata.get("alarm_type", "")).lower()
            trigger_type = str(metadata.get("trigger", "")).lower()
            kind_type = str(metadata.get("kind", "")).lower()
            ai_tags = (
                [str(t).lower() for t in metadata.get("ai_tags", [])]
                if isinstance(metadata.get("ai_tags"), list)
                else []
            )
            # A bare 'sound' trigger is not evidence of an acoustic anomaly: bark and
            # other benign sounds must not escalate an event.
            if self._is_unresolved(category) and ai_tags:
                evidence_threshold = self._evidence_confidence_threshold()
                boxes = metrics.bounding_boxes
                has_qp = has_qualifying_person(boxes, threshold=evidence_threshold)
                if "package" in ai_tags:
                    category = EventCategory.PACKAGE_EVENT
                elif "vehicle" in ai_tags:
                    if has_qp:
                        self._record_pass2_conflict(
                            SimpleNamespace(metadata=metadata),
                            source="ai_tags",
                            proposed_category=EventCategory.VEHICLE,
                            kept_category=category,
                            reason="person_subject_precedence",
                            person_box_confidence_max=self._person_box_confidence_max(boxes),
                            threshold=evidence_threshold,
                        )
                    else:
                        category = EventCategory.VEHICLE
                if self._is_unresolved(category) and "pet" in ai_tags:
                    if has_qp:
                        self._record_pass2_conflict(
                            SimpleNamespace(metadata=metadata),
                            source="ai_tags",
                            proposed_category=EventCategory.KNOWN_PET,
                            kept_category=category,
                            reason="person_subject_precedence",
                            person_box_confidence_max=self._person_box_confidence_max(boxes),
                            threshold=evidence_threshold,
                        )
                    else:
                        category = EventCategory.KNOWN_PET
                if self._is_unresolved(category) and "person" in ai_tags:
                    category = EventCategory.UNKNOWN_VISITOR
                if self._is_unresolved(category) and any(
                    tag in ai_tags for tag in ("shadow", "wind", "leaves")
                ):
                    category = EventCategory.FALSE_POSITIVE
            if (
                (alarm_type == "sound" or trigger_type == "sound")
                and self._is_unresolved(category)
                and abstain_reason is None
            ):
                abstain_reason = "sound_trigger_without_confident_audio"

            unverified_fallback = is_unverified_person_fallback(
                category,
                abstain_reason=abstain_reason,
                metrics=metrics,
                metadata=metadata,
            )
            if unverified_fallback:
                metadata["unverified"] = True
                metadata["unverified_reason"] = "no_person_signal_no_detections"
                if abstain_reason is not None:
                    metadata["abstain_reason"] = abstain_reason

            threat_level = self._evaluate_threat_level(category)

            # Targeted summary generation
            if kind_type == "ding" or trigger_type == "ding":
                summary = f"Doorbell ding on camera {camera_id}"
            elif category == EventCategory.ACOUSTIC_ANOMALY:
                summary = f"Sound alarm detected on camera {camera_id}"
            elif category == EventCategory.PET_ELIMINATION:
                pet_display_name = pet_name_for_event(
                    SimpleNamespace(
                        metrics=metrics,
                        matched_entities=matched_entities,
                        pet_id=pet_id,
                        vehicle_id=vehicle_id,
                        resident_id=resident_id,
                        metadata=metadata,
                    )
                )
                if pet_display_name:
                    metadata["pet_name"] = pet_display_name
                summary = describe_pet_elimination(pet_display_name, zone_name)
            elif category == EventCategory.ABSTAINED:
                summary = f"Unclassified activity on camera {camera_id}"
            elif unverified_fallback:
                summary = unverified_motion_summary(camera_id)
            elif vision_summary:
                summary = vision_summary
            else:
                subject_names = event_subject_names(metrics.bounding_boxes, category)
                subject_phrase = unknown_subject_phrase(metrics.bounding_boxes, category)
                sublabel = subject_sublabel(metrics.bounding_boxes, category)
                if subject_names:
                    summary = f"Detected {', '.join(subject_names)} on camera {camera_id}"
                elif subject_phrase is not None:
                    subject = (
                        f"{subject_phrase} ({sublabel})" if sublabel is not None else subject_phrase
                    )
                    summary = f"Detected {subject} on camera {camera_id}"
                elif matched_entities:
                    summary = f"Detected {', '.join(matched_entities)} on camera {camera_id}"
                elif sublabel is not None:
                    summary = f"Detected {sublabel} on camera {camera_id}"
                else:
                    subject = neutral_subject_phrase_for_category(
                        category
                    ) or category.value.replace("_", " ")
                    summary = f"Detected {subject} on camera {camera_id}"
        else:
            threat_level = ThreatLevel.INFO

        if category == EventCategory.ABSTAINED:
            reason = abstain_reason or "no_classification_signal"
            metadata["abstain_reason"] = reason
            logger.info("Abstained event on camera %s: %s", camera_id, reason)

        explicit_event_id = payload.get("event_id") if isinstance(payload, dict) else None
        event_id = (
            explicit_event_id.strip()
            if isinstance(explicit_event_id, str) and explicit_event_id.strip()
            else str(uuid4())
        )

        event = CameraEvent(
            id=event_id,
            camera_id=camera_id,
            timestamp=event_ts,
            category=category,
            threat_level=threat_level,
            summary=summary,
            metrics=metrics,
            provenance=provenance,
            resident_id=resident_id,
            pet_id=pet_id,
            media_uri=media_uri,
            snapshot_uri=snapshot_uri,
            metadata=metadata,
            zone_id=zone_id,
            vehicle_id=vehicle_id,
            matched_entities=matched_entities,
            native_provider=native_provider,
            native_event_id=native_event_id,
        )

        return event

    @staticmethod
    def _parse_event_timestamp(raw_ts: Any) -> datetime:
        """Normalize an optional ISO string, epoch number, or datetime to UTC datetime."""
        return parse_event_timestamp(raw_ts)

    def get_camera(self, camera_id: str) -> Any | None:
        """Look up a configured camera by its ID."""
        if self.config is None:
            return None
        for cam in getattr(self.config, "cameras", []):
            if getattr(cam, "id", None) == camera_id:
                return cam
        return None

    def classify_event_types(self, event: CameraEvent) -> set[str]:
        """Classify an event into granular notification filter types."""
        if event.category == EventCategory.PET_ELIMINATION:
            return {"pet_elimination"}
        types: set[str] = set()
        meta = event.metadata or {}
        kind = str(meta.get("kind", "")).lower()
        trigger = str(meta.get("trigger", "")).lower()
        detection_type = str(meta.get("detection_type", "")).lower()
        ai_tags = (
            [str(t).lower() for t in meta.get("ai_tags", [])]
            if isinstance(meta.get("ai_tags"), list)
            else []
        )
        summary_lower = (event.summary or "").lower()

        if (
            kind == "ding"
            or trigger == "ding"
            or "ding" in summary_lower
            or "doorbell" in summary_lower
        ):
            types.add("ding")

        # Only a real acoustic anomaly adds the 'sound' type; a benign bark with a
        # bare sound trigger stays a motion event.
        if event.category == EventCategory.ACOUSTIC_ANOMALY:
            types.add("sound")

        audio = meta.get("audio_classification")
        if isinstance(audio, dict) and audio.get("pet_vocalization") is True:
            notifications = getattr(self.config, "notifications", None)
            threshold_raw = (
                getattr(notifications, "pet_vocalization_min_confidence", 0.5)
                if notifications is not None
                else 0.5
            )
            try:
                threshold = float(threshold_raw)
            except (TypeError, ValueError):
                threshold = 0.5
            try:
                confidence = float(audio.get("confidence") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence >= threshold:
                types.add("pet_vocalization")

        if (
            detection_type == "person"
            or "person" in ai_tags
            or event.category
            in (
                EventCategory.VERIFIED_RESIDENT,
                EventCategory.SECURITY_INTRUSION,
            )
            or "person" in summary_lower
        ):
            types.add("person")

        if trigger == "motion" or kind == "motion" or not types:
            types.add("motion")

        return types

    def should_notify(self, event: CameraEvent, pass_num: int = 1) -> bool:
        """Evaluate per-camera notification granularity rules for Pass 1 or Pass 2."""
        cam = self.get_camera(event.camera_id)
        # Category gate: abstained/false_positive are suppressed by default and
        # require an explicit camera opt-in; ignore always wins over allow.
        allowed_categories = (
            getattr(cam, "notification_categories", None) if cam is not None else None
        )
        ignored_categories = getattr(cam, "ignored_categories", None) if cam is not None else None
        if not category_allowed_for_event(event, allowed_categories, ignored_categories):
            return False
        # No-detection motion is not an alert; the AI-disabled marker is exempt.
        if is_no_evidence_classification(event):
            return False
        # Events matched by a configured zone exclusion/category rule stay stored
        # for audit/search but never page.
        if is_event_suppressed_by_zones(event, getattr(self.config, "zones", None) or []):
            return False
        # A row whose Pass 1 state was ignored stays silent even after a Pass 2
        # correction moves it into the visible feed.
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        pass1_state = metadata.get("pass1_state")
        if (
            pass_num == 2
            and isinstance(pass1_state, dict)
            and pass1_state.get("category") == EventCategory.FALSE_POSITIVE.value
        ):
            return False
        # Manual captures are viewer/SSE-only by default; never push them.
        if event.category == EventCategory.MANUAL_CAPTURE or (
            isinstance(event.metadata, dict) and event.metadata.get("kind") == "manual_capture"
        ):
            return False
        # Pet-elimination notifications are explicit opt-in. Even when enabled,
        # the per-camera checks below still require the event type and threat.
        if event.category == EventCategory.PET_ELIMINATION and not getattr(
            self.config, "pet_elimination_notifications", False
        ):
            return False
        if (
            event.category == EventCategory.VEHICLE
            and (
                metadata.get("stationary_vehicle") is True
                or metadata.get("motion_state") == "parked"
            )
            and self._stationary_suppression_enabled(event.camera_id)
        ):
            return False

        # Global filters run before per-camera checks: the per-camera settings may
        # only narrow this allowlist, never add a type the global list rejects.
        controls = getattr(self.config, "notifications", None)
        global_types = getattr(controls, "event_types", None) if controls is not None else None
        detected_types: set[str] | None = None
        if global_types:
            detected_types = self.classify_event_types(event)
            if not (detected_types & set(global_types)):
                return False
        min_confidence = (
            float(getattr(controls, "min_confidence", 0.0) or 0.0) if controls is not None else 0.0
        )
        if min_confidence > 0:
            metrics = getattr(event, "metrics", None)
            confidence = float(getattr(metrics, "confidence", 0.0) or 0.0)
            if confidence < min_confidence:
                return False

        if cam is None:
            return event.threat_level >= self.notification_threshold

        if not getattr(cam, "enabled", True):
            return False
        if not getattr(cam, "notifications_enabled", True) or getattr(
            cam, "notifications_muted", False
        ):
            return False

        if pass_num == 1 and not getattr(cam, "notify_pass1", True):
            return False
        if pass_num == 2 and not getattr(cam, "notify_pass2", True):
            return False

        min_threat = getattr(cam, "notification_min_threat", None) or self.notification_threshold
        if event.threat_level < min_threat:
            return False

        allowed_types = getattr(cam, "notification_event_types", None)
        if allowed_types is not None:
            allowed = set(allowed_types)
            if global_types:
                allowed &= set(global_types)
            if detected_types is None:
                detected_types = self.classify_event_types(event)
            if not (detected_types & allowed):
                return False

        return True

    def build_notification_message(self, event: CameraEvent) -> str:
        """Build a notification message; include pet-vocalization label/confidence when present."""
        message = f"[{event.threat_level.name}] {event.summary}"
        meta = event.metadata if isinstance(event.metadata, dict) else {}
        audio = meta.get("audio_classification")
        if not isinstance(audio, dict) or not audio.get("pet_vocalization"):
            return message
        label = audio.get("label")
        label_text = str(label).strip() if label is not None else ""
        confidence = audio.get("confidence")
        detail_parts: list[str] = []
        if label_text:
            detail_parts.append(label_text)
        if confidence is not None:
            try:
                pct = round(float(confidence) * 100)
                detail_parts.append(f"{pct}%")
            except (TypeError, ValueError):
                pass
        if not detail_parts:
            return message
        if len(detail_parts) == 2:
            return f"{message} (Label: {detail_parts[0]}, {detail_parts[1]})"
        return f"{message} (Label: {detail_parts[0]})"

    async def process_event(self, event: CameraEvent) -> CameraEvent:
        """Persist event to repository and dispatch notification if threshold met."""
        await self.repository.save(event)

        if self.notification is not None and self.should_notify(event, pass_num=1):
            delivered = await self.notification.send_notification(
                event=event,
                target=self.notification_target,
                message=self.build_notification_message(event),
            )
            if delivered is False:
                logger.debug("Notification for event %s was not delivered", event.id)
            # Persist the per-target disposition (delivered/failed/suppressed) so
            # suppressed alerts stay visible in event history rather than being
            # silently dropped.
            metadata = event.metadata if isinstance(event.metadata, dict) else {}
            if metadata.get("notification_delivery"):
                await self.repository.save(event)

        return event

    async def enrich_event_from_media(
        self,
        event_id: str,
        frame_samples: list[bytes],
        audio_bytes: bytes | None = None,
        *,
        timed_frames: list[TimedFrame] | None = None,
        window: dict[str, Any] | None = None,
        frames_source: str = "event",
        media_bounds: MediaBounds | None = None,
    ) -> CameraEvent | None:
        """Enrich existing event with asynchronous multi-frame video clip and audio analysis."""
        event = await self.repository.get_by_id(event_id)
        if event is None:
            return None
        if event.metadata is None:
            event.metadata = {}
        pass1_state: dict[str, Any] = {
            "category": event.category.value,
            "threat": int(event.threat_level),
            "summary": event.summary,
        }
        if "pass1_state" not in event.metadata:
            event.metadata["pass1_state"] = dict(pass1_state)
        previous_pass2 = event.metadata.get("pass2")
        previous_pass2 = dict(previous_pass2) if isinstance(previous_pass2, dict) else {}
        existing_story = event.metadata.get("story")
        existing_story_summary = (
            str(existing_story.get("summary") or "") if isinstance(existing_story, dict) else ""
        )
        stored_pass1 = event.metadata.get("pass1_state")
        if not isinstance(stored_pass1, dict):
            stored_pass1 = dict(pass1_state)
        story_cfg = self._story_settings()
        require_onnx = bool(getattr(story_cfg, "require_onnx", True))

        abstain_reason: str | None = event.metadata.get("abstain_reason")

        media_bounds = media_bounds or media_bounds_from_metadata(event.metadata)
        analysis_window = time_window_from_payload(event.metadata.get("window"))
        if analysis_window is None and media_bounds is not None:
            analysis_window = TimeWindow(start=media_bounds.start, end=media_bounds.end)
        requested_seconds = (
            analysis_window.duration_seconds if analysis_window is not None else None
        )

        capability_ok, _capability_reason, _capability = self._audio_capability()
        if not capability_ok or self._camera_audio_opt_out(event.camera_id):
            # Nothing may classify the bytes, so never run ffmpeg extraction.
            await self._apply_audio_classification(
                event.metadata,
                audio_bytes=None,
                span=None,
                window=analysis_window,
                media_bounds=media_bounds,
                requested_duration_seconds=requested_seconds,
                camera_id=event.camera_id,
            )
        else:
            extract_offset = 0.0
            extract_duration = requested_seconds
            if audio_bytes is not None:
                measured = wav_duration_seconds(audio_bytes)
                audio_started_at = (
                    media_bounds.start if media_bounds is not None else event.timestamp
                )
                sample = MediaAudioSample(audio_bytes, measured, True)
                audio_span = resolve_audio_span(
                    window=analysis_window,
                    media_bounds=media_bounds,
                    audio_started_at=audio_started_at,
                    audio_duration_seconds=measured,
                    requested_duration_seconds=requested_seconds,
                    duration_unbounded=measured is None,
                )
            else:
                if self.media_audio is not None and event.media_uri:
                    if media_bounds is not None:
                        window_start = (
                            analysis_window.start
                            if analysis_window is not None
                            else media_bounds.start
                        )
                        extract_offset = max(
                            0.0, (window_start - media_bounds.start).total_seconds()
                        )
                        extract_duration = min(
                            requested_seconds or media_bounds.duration_seconds,
                            max(0.0, media_bounds.duration_seconds - extract_offset),
                        )
                    sample = await self.media_audio.extract(
                        event.media_uri,
                        camera_id=event.camera_id,
                        start_offset=extract_offset,
                        duration=extract_duration,
                    )
                else:
                    sample = MediaAudioSample(b"", 0.0, False, "media_unavailable")

                if sample.has_audio:
                    audio_started_at = (
                        media_bounds.start + timedelta(seconds=extract_offset)
                        if media_bounds is not None
                        else event.timestamp
                    )
                    audio_span = resolve_audio_span(
                        window=analysis_window,
                        media_bounds=media_bounds,
                        audio_started_at=audio_started_at,
                        audio_duration_seconds=sample.duration_seconds,
                        requested_duration_seconds=requested_seconds,
                    )
                else:
                    unavailable = sample.reason or "media_unavailable"
                    if unavailable == "record_audio_disabled":
                        audio_span = resolve_audio_span(
                            window=analysis_window,
                            media_bounds=media_bounds,
                            audio_started_at=None,
                            audio_duration_seconds=None,
                            requested_duration_seconds=requested_seconds,
                            record_audio=False,
                        )
                    else:
                        audio_span = resolve_audio_span(
                            window=analysis_window,
                            media_bounds=media_bounds,
                            audio_started_at=None,
                            audio_duration_seconds=None,
                            requested_duration_seconds=requested_seconds,
                            unavailable_reason=unavailable,
                        )

            provider_had_audio = bool(sample.has_audio and sample.audio_bytes)
            audio_category, audio_reason = await self._apply_audio_classification(
                event.metadata,
                audio_bytes=sample.audio_bytes if sample.has_audio else None,
                span=audio_span,
                window=analysis_window,
                media_bounds=media_bounds,
                requested_duration_seconds=requested_seconds,
                provenance=event.provenance,
                camera_id=event.camera_id,
            )
            classification = event.metadata.get("audio_classification")
            label = classification.get("label") if isinstance(classification, dict) else None
            source = "provider_clip"
            fallback_attempted = False
            fallback_reason: str | None = None

            continuous_source = self._continuous_audio_source
            provider_silent = (not provider_had_audio) or label in (None, "", "silence")
            if continuous_source is not None and analysis_window is not None and provider_silent:
                fallback_attempted = True
                fallback_reason = (
                    sample.reason or "no_audio_track" if not provider_had_audio else "silence"
                )
                try:
                    fallback_sample = await continuous_source(
                        event.camera_id,
                        analysis_window,
                        requested_seconds,
                    )
                except Exception:  # noqa: BLE001 - fallback is best effort
                    fallback_sample = None
                if (
                    fallback_sample is not None
                    and fallback_sample.has_audio
                    and fallback_sample.audio_bytes
                ):
                    fallback_span = resolve_audio_span(
                        window=analysis_window,
                        media_bounds=media_bounds,
                        audio_started_at=analysis_window.start,
                        audio_duration_seconds=fallback_sample.duration_seconds,
                        requested_duration_seconds=requested_seconds,
                    )
                    audio_category, audio_reason = await self._apply_audio_classification(
                        event.metadata,
                        audio_bytes=fallback_sample.audio_bytes,
                        span=fallback_span,
                        window=analysis_window,
                        media_bounds=media_bounds,
                        requested_duration_seconds=requested_seconds,
                        provenance=event.provenance,
                        camera_id=event.camera_id,
                    )
                    source = "continuous_segment"
                    classification = event.metadata.get("audio_classification")
                    label = (
                        classification.get("label") if isinstance(classification, dict) else None
                    )

            if isinstance(classification, dict):
                classification["source"] = source
                classification["fallback_attempted"] = fallback_attempted
                classification["fallback_reason"] = fallback_reason
            logger.debug(
                "event_id=%s camera_id=%s source=%s fallback_attempted=%s reason=%s",
                event.id,
                event.camera_id,
                source,
                fallback_attempted,
                fallback_reason,
            )
            if audio_category is not None and self._is_unresolved(event.category):
                event.category = audio_category
                event.threat_level = self._evaluate_threat_level(event.category)
                event.summary = f"Acoustic anomaly ({label}) detected on camera {event.camera_id}"
            elif audio_reason and self._is_unresolved(event.category):
                abstain_reason = audio_reason

        detector = self.light_ml_detector
        analysis: Any = None
        analyze_clip = getattr(detector, "analyze_clip_frames", None)
        if callable(analyze_clip) and frame_samples:
            analysis = analyze_clip(
                frame_samples,
                camera_id=event.camera_id,
                pet_classifier=self.pet_classifier,
                zone_evaluator=self.zone_evaluator,
                entity_matcher=self.entity_matcher,
            )
            if inspect.isawaitable(analysis):
                analysis = await analysis

            # Update matched entities
            if analysis.tracked_entities:
                for entity in analysis.tracked_entities:
                    if entity not in event.matched_entities:
                        event.matched_entities.append(entity)
                if event.metrics is not None:
                    event.metrics.tracked_entities = list(event.matched_entities)

            # Update zone
            if analysis.traversed_zones:
                event.zone_id = analysis.traversed_zones[-1]
                if event.metrics is not None:
                    event.metrics.zone_id = event.zone_id

            # Update metadata only when the legacy analyzer actually examined
            # frames through a real backend; a zero-frame/byte-cue pass must not
            # look like a successful ONNX pass. ``require_onnx=False`` restores
            # the legacy best-effort behaviour explicitly.
            if event.metadata is None:
                event.metadata = {}
            legacy_backend = str(getattr(analysis, "backend", "unknown") or "unknown")
            legacy_ran = legacy_backend in ("onnx", "npu") or not require_onnx
            if analysis.frames_analyzed > 0 and legacy_ran:
                event.metadata["trajectory"] = list(analysis.traversed_zones)
                event.metadata["sustained_elimination"] = analysis.sustained_elimination
                event.metadata["clip_enrichment"] = analysis.telemetry
            if analysis.best_confidence > 0.0:
                event.metadata["best_confidence"] = analysis.best_confidence
                if (
                    event.metrics is not None
                    and analysis.best_confidence > event.metrics.confidence
                ):
                    event.metrics.confidence = analysis.best_confidence

            # Promote a pet to PET_ELIMINATION only on sustained, consecutive,
            # confirmed multi-frame evidence. Otherwise a prior elimination is
            # downgraded; a known pet stays a known pet. Abstained events are
            # promoted only when a pet identity is already present.
            has_pet_identity = bool(
                event.pet_id
                or event.matched_entities
                or (
                    event.metrics
                    and any(b.label in ("dog", "cat", "pet") for b in event.metrics.bounding_boxes)
                )
            )
            participates = event.category in (
                EventCategory.PET_ELIMINATION,
                EventCategory.KNOWN_PET,
            ) or (event.category == EventCategory.ABSTAINED and has_pet_identity)

            if participates:
                promoted = analysis.sustained_elimination and (
                    has_pet_identity
                    or event.category in (EventCategory.PET_ELIMINATION, EventCategory.KNOWN_PET)
                )
                if promoted:
                    event.category = EventCategory.PET_ELIMINATION
                elif event.category == EventCategory.PET_ELIMINATION:
                    event.category = EventCategory.KNOWN_PET

                if event.category == EventCategory.PET_ELIMINATION:
                    event.threat_level = self._evaluate_threat_level(event.category)
                    pet_name = self._event_pet_name(event)
                    event_zone_name = resolve_zone_name(self.config, event.zone_id)
                    if event_zone_name is not None:
                        event.metadata["zone_name"] = event_zone_name
                    if pet_name:
                        event.metadata["pet_name"] = pet_name
                    event.summary = describe_pet_elimination(pet_name, event_zone_name)
                elif event.category == EventCategory.KNOWN_PET:
                    event.threat_level = self._evaluate_threat_level(event.category)
                    pet_name = self._event_pet_name(event)
                    if pet_name:
                        event.summary = f"Detected {pet_name} on camera {event.camera_id}"
                    else:
                        event.summary = f"Detected unknown pet on camera {event.camera_id}"

                max_consecutive = int(
                    analysis.telemetry.get("max_consecutive_elimination_frames", 0)
                )
                min_frames = int(
                    analysis.telemetry.get("min_consecutive_frames", self._posture_min_frames())
                )
                confirmed = event.category == EventCategory.PET_ELIMINATION
                decision_reason = "confirmed" if confirmed else "insufficient_consecutive_frames"
                event.metadata["sustained_elimination"] = bool(analysis.sustained_elimination)
                if event.metrics is not None:
                    event.metrics.posture_telemetry = {
                        "source": analysis.telemetry.get("evidence_source", "none"),
                        "reason": decision_reason,
                        "confirmed": confirmed,
                        "frames_analyzed": analysis.frames_analyzed,
                        "max_consecutive_elimination_frames": max_consecutive,
                        "min_consecutive_frames": min_frames,
                    }
                event.provenance.append(
                    InferenceProvenance(
                        provider="local_edge",
                        model_name="pet-posture",
                        latency_ms=0.0,
                        confidence=1.0 if confirmed else 0.0,
                        raw_output=(
                            f"posture={event.category.value}:source=multiframe:"
                            f"frames={analysis.frames_analyzed}:consecutive={max_consecutive}:"
                            f"min_consecutive={min_frames}:reason={decision_reason}"
                        ),
                    )
                )

        # Pass 2 temporal story: analyze timestamped frames with the real
        # backend, derive tracks/timeline/summary, reconcile with Pass 1 and
        # always record an auditable pass2 block (success or skip).
        story_enabled = bool(getattr(story_cfg, "enabled", True))
        effective_timed: list[TimedFrame] = list(timed_frames or [])
        if not effective_timed and frame_samples:
            base_window = self._resolve_story_window(window, [], event.timestamp)
            synthetic_times = evenly_spaced_times(
                base_window.start, base_window.end, len(frame_samples)
            )
            effective_timed = [
                TimedFrame(at=at, data=data)
                for at, data in zip(synthetic_times, frame_samples, strict=False)
            ]

        # The persisted clip is the source of truth: never analyse a sampled
        # frame outside the saved media. Keep in-bounds frames as-is; clamp
        # explicit/clip frames whose timestamp overshot a clamped window back
        # onto the nearest media edge when the skew is plausible; drop only
        # genuinely out-of-media frames.
        # Skew limit for the clamped-window case: tolerate provider/event-clock
        # skew and window-vs-clip overhang up to 2x clip duration, with a 120s
        # floor for short clips; anything farther from the saved media edge is
        # treated as genuinely out-of-media and rejected.
        if media_bounds is not None and effective_timed:
            bounded: list[TimedFrame] = []
            clamp_skew_floor_seconds = 120.0
            max_clamp_skew_seconds = max(
                clamp_skew_floor_seconds, media_bounds.duration_seconds * 2.0
            )
            for timed_frame in effective_timed:
                if media_bounds.contains(timed_frame.at, tolerance=0.05):
                    bounded.append(timed_frame)
                    continue
                clamped_at = media_bounds.clamp_moment(timed_frame.at)
                moment = (
                    timed_frame.at.replace(tzinfo=UTC)
                    if timed_frame.at.tzinfo is None
                    else timed_frame.at.astimezone(UTC)
                )
                distance = abs((moment - clamped_at).total_seconds())
                if distance <= max_clamp_skew_seconds:
                    bounded.append(TimedFrame(at=clamped_at, data=timed_frame.data))
                # else: genuinely out-of-media; drop it.
            effective_timed = bounded

        timed_result: Any = None
        if effective_timed and story_enabled:
            # Story identity evidence is bounded by the sampled frame count and is
            # best effort: no provider/face gallery means class-noun-only prose.
            story_frame_limit = int(getattr(story_cfg, "frames_per_clip", 12) or 12)
            evidence_by_frame: list[list[EntityIdentityEvidence]] = [
                await self._identity_evidence(frame.data)
                for frame in effective_timed[:story_frame_limit]
            ]
            story_threshold = self._story_detector_confidence_threshold(event.camera_id)
            story_tile = self._story_detector_tile_inference(event.camera_id)
            timed_fn = getattr(detector, "analyze_timed_frames", None)
            if callable(timed_fn):
                try:
                    try:
                        timed_result = timed_fn(
                            effective_timed,
                            camera_id=event.camera_id,
                            pet_classifier=self.pet_classifier,
                            zone_evaluator=self.zone_evaluator,
                            entity_matcher=self.entity_matcher,
                            evidence_by_frame=evidence_by_frame,
                            confidence_threshold=story_threshold,
                            tile_inference=story_tile,
                        )
                    except TypeError:
                        try:
                            timed_result = timed_fn(
                                effective_timed,
                                camera_id=event.camera_id,
                                pet_classifier=self.pet_classifier,
                                zone_evaluator=self.zone_evaluator,
                                entity_matcher=self.entity_matcher,
                                evidence_by_frame=evidence_by_frame,
                                confidence_threshold=story_threshold,
                            )
                        except TypeError:
                            timed_result = timed_fn(
                                effective_timed,
                                camera_id=event.camera_id,
                                pet_classifier=self.pet_classifier,
                                zone_evaluator=self.zone_evaluator,
                                entity_matcher=self.entity_matcher,
                                evidence_by_frame=evidence_by_frame,
                            )
                    if inspect.isawaitable(timed_result):
                        timed_result = await timed_result
                except Exception as timed_err:  # noqa: BLE001 - story pass is best effort
                    logger.warning("Timed story analysis failed for %s: %s", event.id, timed_err)
                    timed_result = None

        observations: list[FrameObservation] = []
        if timed_result is not None:
            observations = list(getattr(timed_result, "observations", []) or [])
        if observations and event.metrics is not None and not event.metrics.bounding_boxes:
            best_by_label: dict[str, FrameObservation] = {}
            for obs in observations:
                current = best_by_label.get(obs.label)
                if current is None or obs.confidence > current.confidence:
                    best_by_label[obs.label] = obs
            event.metrics.bounding_boxes = [
                BoundingBox(
                    label=obs.label,
                    confidence=obs.confidence,
                    x_min=obs.bbox[0],
                    y_min=obs.bbox[1],
                    x_max=obs.bbox[2],
                    y_max=obs.bbox[3],
                )
                for obs in best_by_label.values()
            ]
        backend = str(getattr(timed_result, "backend", "unknown") or "unknown")
        frames_analyzed = int(getattr(timed_result, "frames_analyzed", 0) or 0)
        skip_reason: str | None = None
        if not story_enabled:
            skip_reason = "story_disabled"
        elif not effective_timed:
            skip_reason = "no_frames"
        elif timed_result is None:
            skip_reason = "onnx_unavailable"
        elif frames_analyzed <= 0 or backend not in ("onnx", "npu"):
            unavailable_reason = getattr(timed_result, "unavailable_reason", None)
            if unavailable_reason == "detector_disabled":
                skip_reason = "detector_disabled"
            elif unavailable_reason == "no_frames":
                skip_reason = "no_frames"
            else:
                skip_reason = "onnx_unavailable"
        else:
            candidate, candidate_reason = story_is_candidate(
                observations,
                category=event.category,
                min_detections=int(getattr(story_cfg, "candidate_min_detections", 1) or 0),
                min_confidence=float(getattr(story_cfg, "min_track_confidence", 0.35) or 0.0),
                review_ignored=bool(getattr(story_cfg, "review_ignored_events", True)),
            )
            if not candidate:
                skip_reason = candidate_reason

        story_window = self._resolve_story_window(window, effective_timed, event.timestamp)
        story_window, partial, partial_reason = fit_window_to_media(story_window, media_bounds)
        story: Story | None = None
        tracks: list[Any] = []
        actions: tuple[Any, ...] = ()
        scene_id: str | None = None
        suppress_stationary = self._stationary_suppression_enabled(event.camera_id)
        if skip_reason is None and timed_result is not None:
            tracks = build_tracks(observations, bounds=media_bounds)
            parked_tracks = [track for track in tracks if getattr(track, "parked", False)]
            if parked_tracks:
                event.metadata["stationary_objects"] = [
                    {
                        "track_id": track.track_id,
                        "label": track.label,
                        "stationary": True,
                        "parked": True,
                        "last_bbox": [round(float(v), 4) for v in track.last_bbox],
                    }
                    for track in parked_tracks
                ]
                vehicle_tracks = [
                    track for track in tracks if is_vehicle_label(str(getattr(track, "label", "")))
                ]
                if vehicle_tracks and all(
                    getattr(track, "parked", False) for track in vehicle_tracks
                ):
                    event.metadata["motion_state"] = "parked"
                    event.metadata["stationary_vehicle"] = True
            relationships = build_story_relationships(tracks)
            actions = build_timeline(
                tracks,
                anchor=event.timestamp,
                window_start=story_window.start,
                window_end=story_window.end,
                sample_times=[frame.at for frame in effective_timed],
                relationships=relationships,
                suppress_stationary=suppress_stationary,
            )
            summary = summarize_story(actions, tracks)
            merge_seconds = float(getattr(story_cfg, "scene_merge_seconds", 120.0) or 120.0)
            scene_id = scene_id_for(event.camera_id, event.timestamp, window_seconds=merge_seconds)
            story = Story(
                summary=summary,
                timeline=actions,
                tracks=tuple(tracks),
                relationships=relationships,
                window=story_window,
                backend=backend,
                frames_analyzed=frames_analyzed,
                scene_id=scene_id,
                partial=partial,
                partial_reason=partial_reason,
            )
            story_payload = story.to_dict()
            event.metadata["story"] = story_payload
            event.metadata["window"] = story_payload.get("window")
            event.metadata["scene_id"] = scene_id
            member_ids: list[str] = []
            try:
                merge_delta = timedelta(seconds=merge_seconds)
                nearby = await self.repository.find(
                    camera_id=event.camera_id,
                    start_time=event.timestamp - merge_delta,
                    end_time=event.timestamp + merge_delta,
                    limit=50,
                )
                member_ids = [
                    member.id
                    for member in nearby
                    if member.id != event.id
                    and isinstance(member.metadata, dict)
                    and isinstance(member.metadata.get("story"), dict)
                ]
            except Exception as merge_err:  # noqa: BLE001 - merge is best effort
                logger.debug("Story scene merge lookup failed for %s: %s", event.id, merge_err)
            event.metadata["scene"] = {
                "id": scene_id,
                "member_event_ids": member_ids,
            }

        corrected = bool(event.metadata.get("corrected", False))
        # An aggressive-fallback Pass 1 unknown_visitor row has no provider person
        # signal and no Pass 1 boxes. Story observations may already have populated
        # event.metrics.bounding_boxes, so decide from the stored Pass 1 snapshot
        # and metadata rather than re-evaluating is_unverified_person_fallback.
        pass1_unverified_fallback = (
            stored_pass1.get("category") == EventCategory.UNKNOWN_VISITOR.value
            and event.metadata.get("unverified_reason") == "no_person_signal_no_detections"
            and not has_provider_person_signal(event.metadata)
        )
        if skip_reason is None and timed_result is not None and story is not None:
            correction = decide_correction(
                stored_pass1.get("category", pass1_state["category"]),
                observations,
                tracks,
                actions,
                posture_min_frames=self._posture_min_frames(),
                sustained_elimination=bool(
                    getattr(timed_result, "sustained_elimination", False)
                    or (getattr(analysis, "sustained_elimination", False) if analysis else False)
                ),
                backend=backend,
                unverified_fallback=pass1_unverified_fallback,
                suppress_stationary=suppress_stationary,
            )
            if correction is not None:
                correction_payload = correction.to_dict()
                # The audit "original" is always the immutable Pass 1 snapshot,
                # never the in-flight (possibly already mutated) event state.
                correction_payload["original"] = {
                    "category": stored_pass1.get("category"),
                    "threat": stored_pass1.get("threat"),
                    "summary": stored_pass1.get("summary"),
                }
                correction_payload["at"] = datetime.now(UTC).isoformat()
                history = event.metadata.get("pass2_corrections")
                history = list(history) if isinstance(history, list) else []
                history.append(correction_payload)
                event.metadata["pass2_corrections"] = history
                event.metadata["pass2_correction"] = correction_payload
                event.metadata["corrected"] = True
                corrected = True
                try:
                    corrected_category = EventCategory(correction.category)
                except ValueError:
                    corrected_category = event.category
                if corrected_category != event.category:
                    event.category = corrected_category
                    event.threat_level = self._evaluate_threat_level(event.category)
                    event.summary = correction.summary
                elif pass1_unverified_fallback:
                    event.threat_level = self._evaluate_threat_level(event.category)
                    event.summary = correction.summary
                if pass1_unverified_fallback:
                    # A repaired fallback row must not retain stale person-fallback
                    # markers or the aggressive-fallback abstain reason.
                    event.metadata.pop("unverified", None)
                    event.metadata.pop("unverified_reason", None)
                    event.metadata.pop("abstain_reason", None)

        # The enrolled catalog is authoritative in Pass 2 as well: annotate the event
        # from sampled frames and resolve its category before any VLM re-classification.
        if self.entity_matcher is not None and frame_samples:
            pass2_evidence = await self._identity_evidence(frame_samples[0])
            self.entity_matcher.annotate_event(
                event,
                frame_bytes=frame_samples[0],
                evidence=pass2_evidence,
            )
            if self._is_unresolved(event.category):
                if event.resident_id:
                    event.category = EventCategory.VERIFIED_RESIDENT
                elif event.pet_id:
                    event.category = EventCategory.KNOWN_PET
                elif event.vehicle_id:
                    evidence_threshold = self._evidence_confidence_threshold()
                    boxes = event.metrics.bounding_boxes if event.metrics else []
                    if has_qualifying_person(boxes, threshold=evidence_threshold):
                        self._record_pass2_conflict(
                            event,
                            source="entity_matcher",
                            proposed_category=EventCategory.VEHICLE,
                            kept_category=event.category,
                            reason="person_subject_precedence",
                            person_box_confidence_max=self._person_box_confidence_max(boxes),
                            threshold=evidence_threshold,
                        )
                    else:
                        event.category = EventCategory.VEHICLE
                if not self._is_unresolved(event.category):
                    event.threat_level = self._evaluate_threat_level(event.category)

        # VLM cascade on sampled key frames (best-effort, raises confidence/summary).
        if (
            self.vision_inference is not None
            and frame_samples
            and self._is_unresolved(event.category)
            and not event.matched_entities
        ):
            evidence_threshold = self._evidence_confidence_threshold()
            key_frames: list[bytes] = []
            if len(frame_samples) <= 3:
                key_frames = list(frame_samples)
            else:
                key_frames = [
                    frame_samples[0],
                    frame_samples[len(frame_samples) // 2],
                    frame_samples[-1],
                ]
            # de-dupe preserving order
            seen: set[bytes] = set()
            unique_keys: list[bytes] = []
            for f in key_frames:
                if f not in seen:
                    seen.add(f)
                    unique_keys.append(f)
            for frame in unique_keys:
                try:
                    vis_cat, vis_metrics, vis_prov = await self.vision_inference.analyze_scene(
                        frame
                    )
                except Exception:  # pragma: no cover - best effort
                    continue
                frame_vision_summary = _safe_vision_summary(getattr(vis_prov, "summary", None))
                if vis_prov is not None and hasattr(vis_prov, "provider"):
                    if event.provenance is None:
                        event.provenance = []
                    event.provenance.append(vis_prov)
                if (
                    vis_cat == EventCategory.VEHICLE
                    and self._is_unresolved(event.category)
                    and has_qualifying_person(
                        event.metrics.bounding_boxes if event.metrics else [],
                        threshold=evidence_threshold,
                    )
                ):
                    self._record_pass2_conflict(
                        event,
                        source="vision_cascade",
                        proposed_category=EventCategory.VEHICLE,
                        kept_category=event.category,
                        reason="person_subject_precedence",
                        person_box_confidence_max=self._person_box_confidence_max(
                            event.metrics.bounding_boxes if event.metrics else []
                        ),
                        threshold=evidence_threshold,
                    )
                    continue
                if event.metrics is None:
                    event.metrics = DetectionMetrics()
                if (
                    vis_metrics is not None
                    and getattr(vis_metrics, "confidence", 0.0) > event.metrics.confidence
                ):
                    event.metrics.confidence = vis_metrics.confidence
                    if getattr(vis_metrics, "bounding_boxes", None):
                        event.metrics.bounding_boxes = vis_metrics.bounding_boxes
                if (
                    vis_cat is not None
                    and vis_cat != event.category
                    and self._is_unresolved(event.category)
                ):
                    event.category = vis_cat
                    if vis_prov is not None and getattr(vis_prov, "abstain_reason", None):
                        abstain_reason = vis_prov.abstain_reason
                        event.metadata["abstain_reason"] = abstain_reason
                    event.threat_level = self._evaluate_threat_level(event.category)
                    unverified_fallback = is_unverified_person_fallback(
                        event.category,
                        abstain_reason=event.metadata.get("abstain_reason"),
                        metrics=event.metrics,
                        metadata=event.metadata,
                    )
                    if unverified_fallback:
                        event.metadata["unverified"] = True
                        event.metadata["unverified_reason"] = "no_person_signal_no_detections"
                        event.summary = unverified_motion_summary(event.camera_id)
                    elif frame_vision_summary:
                        event.summary = frame_vision_summary
                    elif event.matched_entities:
                        event.summary = (
                            f"Detected {', '.join(event.matched_entities)} "
                            f"on camera {event.camera_id}"
                        )
                    else:
                        # The VLM supplies a class, not an identity. Reuse the
                        # same subject-aware copy as Stage 1 so re-classifying an
                        # unnamed detection never claims it is "known".
                        boxes = event.metrics.bounding_boxes if event.metrics is not None else []
                        subject_names = event_subject_names(boxes, event.category)
                        subject_phrase = unknown_subject_phrase(boxes, event.category)
                        sublabel = subject_sublabel(boxes, event.category)
                        if subject_names:
                            subject = ", ".join(subject_names)
                        elif subject_phrase is not None:
                            subject = (
                                f"{subject_phrase} ({sublabel})"
                                if sublabel is not None
                                else subject_phrase
                            )
                        elif sublabel is not None:
                            subject = sublabel
                        else:
                            subject = neutral_subject_phrase_for_category(
                                event.category
                            ) or event.category.value.replace("_", " ")
                        event.summary = f"Detected {subject} on camera {event.camera_id}"

        # An ignored row gets an additive review record: corrected when the
        # story supplied sustained evidence, retained (still hidden) otherwise.
        # The row itself is never deleted or rewritten.
        if stored_pass1.get("category") == EventCategory.FALSE_POSITIVE.value:
            review_reason: str | None = None
            if corrected:
                last_correction = event.metadata.get("pass2_correction")
                if isinstance(last_correction, dict):
                    raw_reason = last_correction.get("reason")
                    review_reason = raw_reason if isinstance(raw_reason, str) else None
            if review_reason is None:
                review_reason = skip_reason or "no_sustained_evidence"
            event.metadata["ignored_review"] = {
                "reviewed_at": datetime.now(UTC).isoformat(),
                "source": "pass2_story",
                "backend": backend,
                "frames_analyzed": frames_analyzed,
                "outcome": "corrected" if corrected else "retained",
                "reason": review_reason,
            }

        # Build the audit block last so category/threat/summary mutations from
        # the entity matcher and VLM cascade are reflected in the digest that
        # gates notifications and replay idempotence.
        effective_story_summary = story.summary if story is not None else existing_story_summary
        changes: list[str] = []
        if pass1_state["category"] != event.category.value:
            changes.append("category")
        if int(pass1_state["threat"]) != int(event.threat_level):
            changes.append("threat")
        if pass1_state["summary"] != event.summary:
            changes.append("summary")
        if story is not None and story.summary != existing_story_summary:
            changes.append("story")
        changed = bool(changes)
        digest = fingerprint(
            event.category,
            event.threat_level,
            event.summary,
            effective_story_summary,
        )
        pass2_payload: dict[str, Any] = {
            "version": STORY_VERSION,
            "analyzed": skip_reason is None,
            "skip_reason": skip_reason,
            "frames": len(effective_timed),
            "backend": backend,
            "frames_source": frames_source,
            "changed": changed,
            "changes": changes,
            "digest": digest,
            "notified_digest": previous_pass2.get("notified_digest"),
            "scene_id": scene_id or event.metadata.get("scene_id"),
            "corrected": corrected,
            "partial": partial,
            "partial_reason": partial_reason,
        }
        conflicts = event.metadata.get("pass2_conflicts")
        if isinstance(conflicts, list) and conflicts:
            pass2_payload["conflicts"] = list(conflicts)
        event.metadata["pass2"] = pass2_payload

        unverified_fallback = is_unverified_person_fallback(
            event.category,
            abstain_reason=event.metadata.get("abstain_reason"),
            metrics=event.metrics,
            metadata=event.metadata,
        )
        was_unverified_fallback = (
            event.metadata.get("unverified_reason") == "no_person_signal_no_detections"
        )
        if unverified_fallback:
            event.metadata["unverified"] = True
            event.metadata["unverified_reason"] = "no_person_signal_no_detections"
            if "unknown person" in (event.summary or "").lower():
                event.summary = unverified_motion_summary(event.camera_id)
        elif was_unverified_fallback and not unverified_fallback:
            # Person/provider evidence arrived without a category change; clear stale
            # fallback markers and restore a normal subject-aware summary.
            event.metadata.pop("unverified", None)
            event.metadata.pop("unverified_reason", None)
            if (event.summary or "").startswith(UNVERIFIED_MOTION_SUMMARY_PREFIX):
                event.summary = self._subject_summary(event)

        if event.category == EventCategory.ABSTAINED:
            reason = abstain_reason or "no_classification_signal"
            event.metadata["abstain_reason"] = reason
            logger.info("Abstained enrichment for event %s: %s", event.id, reason)

        await self.repository.save(event)
        return event
