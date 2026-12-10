"""Pure domain model for the Pass 2 temporal story.

This module deliberately depends only on the standard library and the leaf
``lookout.domain.frame_window`` helpers so the architecture fitness guards keep
the domain layer free of adapter/config imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from lookout.domain.frame_window import TimeWindow

STORY_VERSION = 1

ENTITY_LABELS = frozenset({"person", "vehicle", "pet", "dog", "cat"})
PET_LABELS = frozenset({"pet", "dog", "cat"})
VEHICLE_LABELS = frozenset({"vehicle", "car", "truck", "bus", "motorcycle"})
PACKAGE_LABELS = frozenset({"package", "box", "parcel"})

_MAX_TIMELINE_ACTIONS = 24
_MAX_TRACKS = 8
_DEFAULT_MIN_CONFIDENCE = 0.35

_ACTION_ORDER = {
    "enters": 0,
    "vehicle_stops": 1,
    "package_placed": 2,
    "pet_squats": 3,
    "approaches": 4,
    "pauses": 5,
    "leaves": 6,
}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    x_min, y_min, x_max, y_max = bbox
    return max(0.0, x_max - x_min) * max(0.0, y_max - y_min)


def _bbox_centre(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    x_min, y_min, x_max, y_max = bbox
    return ((x_min + x_max) / 2.0, (y_min + y_max) / 2.0)


def _category_value(category: Any) -> str:
    value = getattr(category, "value", category)
    return str(value)


@dataclass(frozen=True)
class TimedFrame:
    """One sampled frame and the absolute wall-clock time it was captured."""

    at: datetime
    data: bytes


@dataclass(frozen=True)
class FrameObservation:
    """One detected entity in one sampled frame."""

    at: datetime
    entity: str
    label: str
    confidence: float
    bbox: tuple[float, float, float, float]
    zone_id: str | None = None
    posture: str | None = None


@dataclass(frozen=True)
class Track:
    """A contiguous run of observations for one entity."""

    entity: str
    label: str
    first_at: datetime
    last_at: datetime
    frame_count: int
    max_confidence: float
    zones: tuple[str, ...]
    first_bbox: tuple[float, float, float, float]
    last_bbox: tuple[float, float, float, float]
    observations: tuple[FrameObservation, ...] = ()


@dataclass(frozen=True)
class StoryAction:
    """One rule-derived event in a story timeline."""

    at: datetime
    action: str
    entity: str
    zone_id: str | None = None
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        return {
            "at": _utc(self.at).isoformat(),
            "action": self.action,
            "entity": self.entity,
            "zone_id": self.zone_id,
            "confidence": round(float(self.confidence), 3),
        }


@dataclass(frozen=True)
class Story:
    """Structured temporal story built from per-frame ONNX observations."""

    summary: str
    timeline: tuple[StoryAction, ...]
    tracks: tuple[Track, ...]
    window: TimeWindow | None
    backend: str
    frames_analyzed: int
    scene_id: str | None = None
    version: int = STORY_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation with no raw frames or arrays."""
        window: dict[str, Any] | None = None
        if self.window is not None:
            window = {
                "start": _utc(self.window.start).isoformat(),
                "end": _utc(self.window.end).isoformat(),
                "extended_before": round(float(self.window.extended_before), 3),
                "extended_after": round(float(self.window.extended_after), 3),
                "duration_seconds": round(float(self.window.duration_seconds), 3),
            }
        return {
            "version": self.version,
            "summary": self.summary,
            "timeline": [action.to_dict() for action in self.timeline[:_MAX_TIMELINE_ACTIONS]],
            "tracks": [
                {
                    "entity": track.entity,
                    "label": track.label,
                    "first_at": _utc(track.first_at).isoformat(),
                    "last_at": _utc(track.last_at).isoformat(),
                    "frame_count": track.frame_count,
                    "max_confidence": round(float(track.max_confidence), 3),
                    "zones": list(track.zones),
                    "first_bbox": [round(float(v), 4) for v in track.first_bbox],
                    "last_bbox": [round(float(v), 4) for v in track.last_bbox],
                }
                for track in self.tracks[:_MAX_TRACKS]
            ],
            "window": window,
            "backend": self.backend,
            "frames_analyzed": self.frames_analyzed,
            "scene_id": self.scene_id,
        }


@dataclass(frozen=True)
class StoryCorrection:
    """An additive Pass 2 correction that preserves the original Pass 1 values."""

    original_category: str
    original_threat: str
    original_summary: str
    category: str
    threat: str
    summary: str
    reason: str
    evidence_frames: int
    provenance: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe correction record."""
        return {
            "original": {
                "category": self.original_category,
                "threat": self.original_threat,
                "summary": self.original_summary,
            },
            "corrected": {
                "category": self.category,
                "threat": self.threat,
                "summary": self.summary,
            },
            "reason": self.reason,
            "evidence_frames": self.evidence_frames,
            "provenance": self.provenance or {},
        }


def build_tracks(
    observations: Sequence[FrameObservation], *, gap_seconds: float = 5.0
) -> list[Track]:
    """Group observations by entity, splitting when the inter-frame gap is large."""
    ordered = sorted(observations, key=lambda obs: _utc(obs.at))
    by_entity: dict[str, list[FrameObservation]] = {}
    for observation in ordered:
        by_entity.setdefault(str(observation.entity), []).append(observation)

    tracks: list[Track] = []
    for entity in sorted(by_entity):
        run: list[FrameObservation] = []
        for observation in by_entity[entity]:
            if run and (_utc(observation.at) - _utc(run[-1].at)).total_seconds() > max(
                0.0, float(gap_seconds)
            ):
                tracks.append(_track_from_run(run))
                run = []
            run.append(observation)
        if run:
            tracks.append(_track_from_run(run))

    tracks.sort(key=lambda track: (_utc(track.first_at), track.entity))
    return tracks


def _track_from_run(run: Sequence[FrameObservation]) -> Track:
    ordered = sorted(run, key=lambda observation: _utc(observation.at))
    zones: list[str] = []
    for observation in ordered:
        if observation.zone_id and observation.zone_id not in zones:
            zones.append(observation.zone_id)
    return Track(
        entity=str(ordered[0].entity),
        label=str(ordered[0].label),
        first_at=_utc(ordered[0].at),
        last_at=_utc(ordered[-1].at),
        frame_count=len(ordered),
        max_confidence=max(float(observation.confidence) for observation in ordered),
        zones=tuple(zones),
        first_bbox=tuple(ordered[0].bbox),  # type: ignore[arg-type]
        last_bbox=tuple(ordered[-1].bbox),  # type: ignore[arg-type]
        observations=tuple(ordered),
    )


def _pause_runs(
    observations: Sequence[FrameObservation],
) -> list[tuple[datetime, float]]:
    """Return (start, sustained_seconds) for runs of near-stationary observations."""
    runs: list[tuple[datetime, float]] = []
    index = 0
    while index < len(observations) - 1:
        centres = [_bbox_centre(observation.bbox) for observation in observations]
        pause_start = index
        last = index
        while (
            last + 1 < len(observations)
            and abs(centres[last + 1][0] - centres[last][0]) < 0.02
            and abs(centres[last + 1][1] - centres[last][1]) < 0.02
        ):
            last += 1
        if last > pause_start:
            sustained = (
                _utc(observations[last].at) - _utc(observations[pause_start].at)
            ).total_seconds()
            runs.append((_utc(observations[pause_start].at), sustained))
            index = last + 1
        else:
            index += 1
    return runs


def build_timeline(
    tracks: Sequence[Track], *, anchor: datetime, window_end: datetime
) -> tuple[StoryAction, ...]:
    """Derive a deterministic structured timeline from tracked entities."""
    anchor_utc = _utc(anchor)
    end_utc = _utc(window_end)
    window_start = anchor_utc - timedelta(seconds=max(0.0, (end_utc - anchor_utc).total_seconds()))
    actions: list[StoryAction] = []

    for track in tracks:
        ordered = list(track.observations)
        label = track.label.lower()
        base_confidence = float(track.max_confidence)

        if _utc(track.first_at) > window_start:
            actions.append(
                StoryAction(
                    at=_utc(track.first_at),
                    action="enters",
                    entity=track.entity,
                    zone_id=track.zones[0] if track.zones else None,
                    confidence=base_confidence,
                )
            )

        if len(ordered) >= 2:
            for previous, current in zip(ordered, ordered[1:], strict=False):
                previous_area = _bbox_area(previous.bbox)
                current_area = _bbox_area(current.bbox)
                if previous_area > 0 and current_area >= previous_area * 1.2:
                    actions.append(
                        StoryAction(
                            at=_utc(current.at),
                            action="approaches",
                            entity=track.entity,
                            zone_id=current.zone_id,
                            confidence=float(current.confidence),
                        )
                    )

        for pause_at, _sustained in _pause_runs(ordered):
            if label in VEHICLE_LABELS and track.frame_count >= 3:
                actions.append(
                    StoryAction(
                        at=pause_at,
                        action="vehicle_stops",
                        entity=track.entity,
                        confidence=base_confidence,
                    )
                )
            else:
                actions.append(
                    StoryAction(
                        at=pause_at,
                        action="pauses",
                        entity=track.entity,
                        confidence=base_confidence,
                    )
                )

        if label in PACKAGE_LABELS and ordered:
            sample_gap = 0.0
            if len(ordered) >= 2:
                sample_gap = (_utc(ordered[-1].at) - _utc(ordered[-2].at)).total_seconds()
            if (end_utc - _utc(track.last_at)).total_seconds() <= max(sample_gap, 0.0):
                actions.append(
                    StoryAction(
                        at=_utc(track.last_at),
                        action="package_placed",
                        entity=track.entity,
                        zone_id=track.zones[-1] if track.zones else None,
                        confidence=base_confidence,
                    )
                )

        for observation in ordered:
            if observation.posture == "elimination":
                actions.append(
                    StoryAction(
                        at=_utc(observation.at),
                        action="pet_squats",
                        entity=track.entity,
                        zone_id=observation.zone_id,
                        confidence=float(observation.confidence),
                    )
                )
                break

        if _utc(track.last_at) < end_utc:
            actions.append(
                StoryAction(
                    at=_utc(track.last_at),
                    action="leaves",
                    entity=track.entity,
                    zone_id=track.zones[-1] if track.zones else None,
                    confidence=base_confidence,
                )
            )

    actions.sort(key=lambda action: (_utc(action.at), _ACTION_ORDER.get(action.action, 99)))
    return tuple(actions[:_MAX_TIMELINE_ACTIONS])


def summarize_story(actions: Sequence[StoryAction], tracks: Sequence[Track]) -> str:
    """Build a short deterministic sentence from the timeline and tracks."""
    if not tracks and not actions:
        return "No activity detected in the clip."

    primary = tracks[0] if tracks else None
    label = (primary.label if primary is not None else "object").lower()
    if label in PET_LABELS:
        subject = "pet"
    elif label in VEHICLE_LABELS:
        subject = "vehicle"
    elif label == "person":
        subject = "person"
    else:
        subject = label or "object"

    action_names = [action.action for action in actions]
    verbs: list[str] = []
    if "enters" in action_names:
        verbs.append("entered")
    if "approaches" in action_names:
        verbs.append("approached")
    if "pauses" in action_names:
        pause_count = action_names.count("pauses")
        verbs.append(f"paused {pause_count} time" + ("" if pause_count == 1 else "s"))
    if "vehicle_stops" in action_names:
        verbs.append("stopped")
    if "package_placed" in action_names:
        verbs.append("left a package")
    if "pet_squats" in action_names:
        verbs.append("squatted")
    if "leaves" in action_names:
        verbs.append("left")

    zone = next((action.zone_id for action in actions if action.zone_id), None)
    zone_suffix = f" in {zone}" if zone else ""
    if verbs:
        return f"A {subject} {' , '.join(verbs)}{zone_suffix}.".replace(" , ", ", ")

    track = tracks[0] if tracks else None
    seconds = 0.0
    if track is not None:
        seconds = max(0.0, (_utc(track.last_at) - _utc(track.first_at)).total_seconds())
    return f"A {subject} was tracked for {round(seconds)} s{zone_suffix}."


def activity_times(
    observations: Sequence[FrameObservation], *, min_confidence: float = _DEFAULT_MIN_CONFIDENCE
) -> list[datetime]:
    """Return entity observation times eligible to extend the analysis window."""
    returned: set[datetime] = set()
    for observation in observations:
        if str(observation.label).lower() not in ENTITY_LABELS:
            continue
        if float(observation.confidence) < float(min_confidence):
            continue
        returned.add(_utc(observation.at))
    return sorted(returned)


def story_is_candidate(
    observations: Sequence[FrameObservation],
    *,
    category: Any,
    min_detections: int = 1,
    min_confidence: float = 0.0,
    review_ignored: bool = False,
) -> tuple[bool, str | None]:
    """Apply the candidate gate that skips empty scenes and known false positives.

    ``min_confidence`` and ``min_detections`` are applied to the qualifying
    observations so a scene full of low-confidence noise is still a skip.
    ``review_ignored`` lets Pass 2 analyse an ignored row instead of rejecting
    it outright; the observation checks still decide whether it is a candidate.
    """
    if _category_value(category) == "false_positive" and not review_ignored:
        return (False, "false_positive")
    if not observations:
        return (False, "empty_scene")
    qualifying = [
        observation
        for observation in observations
        if float(observation.confidence) >= float(min_confidence)
    ]
    if len(qualifying) < max(0, int(min_detections)):
        return (False, "below_candidate_threshold")
    return (True, None)


def evenly_spaced_times(start: datetime, end: datetime, count: int) -> list[datetime]:
    """Return ``count`` timestamps from ``start`` to ``end`` inclusive."""
    start_utc = _utc(start)
    end_utc = _utc(end)
    if count <= 1 or end_utc <= start_utc:
        return [start_utc]
    step = (end_utc - start_utc) / (count - 1)
    return [start_utc + step * index for index in range(count)]


def scene_id_for(camera_id: str, at: datetime, *, window_seconds: float) -> str:
    """Return a stable scene bucket id for one camera and instant."""
    span = max(1.0, float(window_seconds))
    instant = _utc(at)
    return f"{camera_id}:{int(instant.timestamp() // span)}"


def _consecutive_elimination_frames(observations: Sequence[FrameObservation]) -> int:
    longest = 0
    current = 0
    for observation in sorted(observations, key=lambda item: _utc(item.at)):
        if observation.posture == "elimination":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _ignored_label_target(label: str) -> tuple[str, str, str] | None:
    """Map one track label onto the corrected category, threat and summary."""
    if label in PET_LABELS:
        return (
            "known_pet",
            "INFO",
            "Known pet activity confirmed by sustained object detection",
        )
    if label in VEHICLE_LABELS:
        return (
            "vehicle",
            "LOW",
            "Vehicle activity confirmed by sustained object detection",
        )
    if label == "person":
        return (
            "unknown_visitor",
            "MEDIUM",
            "Person activity confirmed by sustained object detection",
        )
    return None


def decide_correction(
    event_category: Any,
    observations: Sequence[FrameObservation],
    tracks: Sequence[Track],
    actions: Sequence[StoryAction],
    *,
    posture_min_frames: int,
    sustained_elimination: bool,
    backend: str | None = None,
) -> StoryCorrection | None:
    """Decide whether temporal evidence justifies an additive correction."""
    if not observations:
        return None
    # A single frame is never enough to overturn Pass 1.
    if len(observations) < 2 and not sustained_elimination:
        return None

    category = _category_value(event_category)
    pet_observations = [
        observation for observation in observations if str(observation.label).lower() in PET_LABELS
    ]
    consecutive = _consecutive_elimination_frames(pet_observations)
    sustained_posture = bool(sustained_elimination) and consecutive >= max(
        1, int(posture_min_frames)
    )
    no_sustained = not sustained_posture

    if category == "pet_elimination" and no_sustained and pet_observations:
        return StoryCorrection(
            original_category=category,
            original_threat="INFO",
            original_summary="Pet elimination posture",
            category="known_pet",
            threat="INFO",
            summary="Known pet activity (no sustained elimination posture)",
            reason="insufficient_consecutive_posture_frames",
            evidence_frames=len(pet_observations),
        )

    if category == "known_pet" and sustained_posture:
        return StoryCorrection(
            original_category=category,
            original_threat="INFO",
            original_summary="Known pet activity",
            category="pet_elimination",
            threat="INFO",
            summary="Sustained pet elimination posture confirmed",
            reason="sustained_elimination_posture",
            evidence_frames=consecutive,
        )

    # An ignored (false positive) or abstained row is repaired only by sustained
    # multi-frame object evidence. The row is never deleted: the caller records
    # the correction additively and keeps the immutable Pass 1 snapshot.
    if category in ("false_positive", "abstained"):
        sustained_tracks = [track for track in tracks if track.frame_count >= 2]
        if len(observations) < 2 or not sustained_tracks:
            return None
        sustained_tracks.sort(
            key=lambda track: (track.frame_count, track.max_confidence), reverse=True
        )
        for track in sustained_tracks:
            target = _ignored_label_target(str(track.label).lower())
            if target is None:
                continue
            corrected_category, corrected_threat, corrected_summary = target
            return StoryCorrection(
                original_category=category,
                original_threat="INFO",
                original_summary=(
                    "False positive" if category == "false_positive" else "Unclassified activity"
                ),
                category=corrected_category,
                threat=corrected_threat,
                summary=corrected_summary,
                reason="sustained_object_detection",
                evidence_frames=track.frame_count,
                provenance={
                    "source": "pass2_story",
                    "backend": backend or "unknown",
                    "entity": track.entity,
                    "frames": track.frame_count,
                    "max_confidence": round(float(track.max_confidence), 3),
                },
            )
        return None

    return None


def fingerprint(category: Any, threat: Any, summary: str, story_summary: str) -> str:
    """Return a short stable digest used for change gating and replay idempotence."""
    raw = "|".join(
        (
            _category_value(category),
            _category_value(threat),
            str(summary or ""),
            str(story_summary or ""),
        )
    )
    return sha256(raw.encode("utf-8")).hexdigest()[:16]
