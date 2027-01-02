"""Pure domain model for the Pass 2 temporal story.

This module deliberately depends only on the standard library and the leaf
``lookout.domain.frame_window`` helpers so the architecture fitness guards keep
the domain layer free of adapter/config imports.

Media-bounds rules
------------------
When a media span is known, observations outside it are ignored
(:func:`build_tracks`) and :meth:`Story.to_dict` is the final guard: timeline
actions outside the story window are dropped and track edges are clamped. A
``leaves`` action requires sustained absence after the last observation: at
least two consecutive absent samples spanning at least two seconds, and the
entity must not be detected in the final sampled frame. The action is
timestamped at the absence onset, not at the last sighting.

A parked object that is present from the first sampled frame is simply present:
it produces no ``enters``, ``approaches``, ``pauses``/``vehicle_stops`` or
``leaves`` action and falls back to a neutral presence summary.

Instance identity
-----------------
:func:`build_tracks` associates detections frame by frame with a one-to-one
assignment over same-class tracks: each track predicts its next bbox from its
constant velocity and a detection beyond the spatial gate starts a new track.
A short occlusion is coasted silently while the time gap is under
``gap_seconds``, so a few missed frames never fork one instance. A
matcher-supplied name is a strong key: different names never share a track, an
unnamed detection may join a named track, and a named detection promotes its
name onto the track (so matcher dropout cannot fork one object).

Salience rule
-------------
A track is salient when ``frame_count >= 2`` or ``max_confidence >= 0.5``; if
no track qualifies every track is used. :func:`summarize_story` groups salient
tracks by subject noun and action signature and names every group, so a person
can never be dropped in favour of a pet (or the other way around) and one
object's actions can never be attributed to another. Identical unnamed
instances collapse to an explicit count; differently acting or named instances
get one clause each.

Vehicle relationships
---------------------
:func:`build_story_relationships` derives a best-effort ``exits_vehicle``
association from bbox geometry only. A person or pet is associated with a
vehicle when its **first** observation overlaps that vehicle (at least half of
the subject's own box, or its centre inside the vehicle box) and the subject
then separates from it for two consecutive samples while the vehicle is still
observed and stationary. A subject that merely walks past a parked car has no
first-frame occupancy and never matches, and a vehicle that drives away before
the separation cannot prove an exit.

The only supported vehicle-interaction action is ``exits_vehicle``. The model
has **no door class and no action head**, so no ``door``/``door_opens`` action
is ever fabricated: the relationship is inferred from emergence geometry, not
from a door observation. Subjects associated with the same vehicle render as
one grouped clause (``2 people and a pet exited a vehicle.``); subjects
associated with different vehicles are never merged. A matcher-supplied name is
used only when the matcher actually supplied one, otherwise the narrative says
``A person`` / ``a vehicle``.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from lookout.domain.frame_window import MediaBounds, TimeWindow
from lookout.domain.object_labels import (
    ENTITY_LABELS,
    PACKAGE_LABELS,
    PERSON_LABELS,
    PET_LABELS,
    VEHICLE_LABELS,
    coarse_class,
    specific_sublabel,
)
from lookout.domain.stationary import assess_stationary

STORY_VERSION = 1

# Entity strings that name a class rather than a physical instance.
_GENERIC_ENTITY_NAMES = frozenset(ENTITY_LABELS)

_MAX_TIMELINE_ACTIONS = 24
_MAX_TRACKS = 8
_DEFAULT_MIN_CONFIDENCE = 0.35
# A timestamp this close to a window edge is clamped to the edge, not dropped.
_WINDOW_EDGE_TOLERANCE_SECONDS = 0.001
# A sampled time this close to the window end counts as reaching the end.
_SAMPLE_EDGE_TOLERANCE_SECONDS = 0.05
# Sustained sampled absence after the last sighting must span at least this long.
_MIN_ABSENCE_SECONDS = 2.0
# Number of consecutive absent samples needed to confirm a departure.
_MIN_ABSENT_SAMPLES = 2
# A centre displacement this large between consecutive samples counts as motion.
_MOTION_CENTRE_THRESHOLD = 0.01
# A relative bbox-area change this large between consecutive samples counts as motion.
_MOTION_AREA_RATIO = 0.10
# A pause episode needs at least this many observations and this much wall time.
_MIN_PAUSE_SAMPLES = 2
_MIN_PAUSE_SECONDS = 1.0
# Cumulative centre displacement that proves real motion before a pause.
_PRIOR_MOTION_DISPLACEMENT = 0.04
# An approach needs this much cumulative area growth over this centre displacement.
_APPROACH_AREA_RATIO = 1.2
_APPROACH_MIN_DISPLACEMENT = 0.02
# Two detections may join one track only when their predicted boxes overlap or
# their centres stay within this many track scales of each other.
_TRACK_ASSOCIATION_IOU = 0.1
_TRACK_ASSOCIATION_NORM_DISTANCE = 0.6
# A vehicle observation may stand in for the subject's first sample only within
# this many seconds.
_VEHICLE_ASSOCIATION_TIME_TOLERANCE_SECONDS = 1.5
# Intersection divided by the subject's bbox area at its first observation:
# a small person box inside a large vehicle box is almost 1.0 here while IoU
# would be tiny.
_VEHICLE_OCCUPANCY_OVERLAP_RATIO = 0.5
# Below this overlap, plus a subject centre outside the vehicle bbox, the
# subject counts as separated from the vehicle.
_VEHICLE_SEPARATION_OVERLAP_RATIO = 0.2
# No exit is claimed in the first second after the subject appears.
_VEHICLE_EXIT_MIN_SECONDS = 1.0
# The vehicle centre may move no more than this between the emergence and
# separation samples; a vehicle that drives away cannot prove an exit.
_VEHICLE_STATIONARY_DISPLACEMENT = 0.05
# Serialization cap for derived relationships, matching ``_MAX_TRACKS``.
_MAX_RELATIONSHIPS = 8

_ACTION_ORDER = {
    "enters": 0,
    "exits_vehicle": 1,
    "vehicle_stops": 2,
    "package_placed": 3,
    "pet_squats": 4,
    "approaches": 5,
    "pauses": 6,
    "leaves": 7,
}

#: Public action vocabulary shared with the operator-correction overlay and UI.
STORY_ACTION_KEYS: tuple[str, ...] = tuple(_ACTION_ORDER)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _clamp_to_window(moment: datetime, start: datetime, end: datetime) -> datetime | None:
    """Return ``moment`` clamped to the window, or ``None`` when it is outside."""
    value = _utc(moment)
    if value < start - timedelta(seconds=_WINDOW_EDGE_TOLERANCE_SECONDS):
        return None
    if value > end + timedelta(seconds=_WINDOW_EDGE_TOLERANCE_SECONDS):
        return None
    if value < start:
        return start
    if value > end:
        return end
    return value


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    x_min, y_min, x_max, y_max = bbox
    return max(0.0, x_max - x_min) * max(0.0, y_max - y_min)


def _bbox_centre(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    x_min, y_min, x_max, y_max = bbox
    return ((x_min + x_max) / 2.0, (y_min + y_max) / 2.0)


def _bbox_centre_distance(
    first: tuple[float, float, float, float], second: tuple[float, float, float, float]
) -> float:
    """Return the Euclidean distance between two bbox centres."""
    first_x, first_y = _bbox_centre(first)
    second_x, second_y = _bbox_centre(second)
    return math.hypot(second_x - first_x, second_y - first_y)


def _bbox_iou(
    first: tuple[float, float, float, float], second: tuple[float, float, float, float]
) -> float:
    """Return the intersection-over-union of two bboxes."""
    first_x_min, first_y_min, first_x_max, first_y_max = first
    second_x_min, second_y_min, second_x_max, second_y_max = second
    overlap_width = max(0.0, min(first_x_max, second_x_max) - max(first_x_min, second_x_min))
    overlap_height = max(0.0, min(first_y_max, second_y_max) - max(first_y_min, second_y_min))
    intersection = overlap_width * overlap_height
    union = _bbox_area(first) + _bbox_area(second) - intersection
    if union <= 0:
        return 0.0
    return intersection / union


def _bbox_overlap_over_subject(
    subject_bbox: tuple[float, float, float, float],
    vehicle_bbox: tuple[float, float, float, float],
) -> float:
    """Return intersection divided by the subject bbox area (0.0 when empty)."""
    subject_area = _bbox_area(subject_bbox)
    if subject_area <= 0:
        return 0.0
    subject_x_min, subject_y_min, subject_x_max, subject_y_max = subject_bbox
    vehicle_x_min, vehicle_y_min, vehicle_x_max, vehicle_y_max = vehicle_bbox
    overlap_width = max(0.0, min(subject_x_max, vehicle_x_max) - max(subject_x_min, vehicle_x_min))
    overlap_height = max(0.0, min(subject_y_max, vehicle_y_max) - max(subject_y_min, vehicle_y_min))
    return (overlap_width * overlap_height) / subject_area


def _bbox_contains_centre(
    subject_bbox: tuple[float, float, float, float],
    vehicle_bbox: tuple[float, float, float, float],
) -> bool:
    """Return whether the subject bbox centre lies inside the vehicle bbox."""
    centre_x, centre_y = _bbox_centre(subject_bbox)
    vehicle_x_min, vehicle_y_min, vehicle_x_max, vehicle_y_max = vehicle_bbox
    return vehicle_x_min <= centre_x <= vehicle_x_max and vehicle_y_min <= centre_y <= vehicle_y_max


def _is_salient(track: Track) -> bool:
    """Return the documented salience rule used by relationships and summaries."""
    return track.frame_count >= 2 or track.max_confidence >= 0.5


def _observation_near(track: Track, moment: datetime) -> FrameObservation | None:
    """Return the observation nearest ``moment`` within the association tolerance."""
    tolerance = timedelta(seconds=_VEHICLE_ASSOCIATION_TIME_TOLERANCE_SECONDS)
    target = _utc(moment)
    best: FrameObservation | None = None
    best_distance = tolerance
    for observation in track.observations:
        distance = abs(_utc(observation.at) - target)
        if distance <= best_distance and (best is None or distance < best_distance):
            best = observation
            best_distance = distance
    return best


def _category_value(category: Any) -> str:
    value = getattr(category, "value", category)
    return str(value)


def _class_for_label(label: str) -> str:
    """Map one detection label to its coarse association class."""
    return coarse_class(label)


def _name_or_none(entity: object, label: object) -> str | None:
    """Return a semantic name, or ``None`` for a class noun / raw label."""
    text = str(entity).strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered == str(label).strip().lower():
        return None
    if lowered in _GENERIC_ENTITY_NAMES:
        return None
    base, separator, suffix = lowered.rpartition("-")
    if separator and suffix.isdigit() and base in _GENERIC_ENTITY_NAMES:
        return None
    return text


def _observation_name(observation: FrameObservation) -> str | None:
    """Return the matcher-supplied name of one observation, if it has one."""
    return _name_or_none(observation.entity, observation.label)


def _preferred_entity(observations: Sequence[FrameObservation]) -> str:
    """Return the first named entity, else the first observation's entity."""
    for observation in observations:
        name = _observation_name(observation)
        if name is not None:
            return name
    if observations:
        return str(observations[0].entity)
    return ""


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
    motion_overlap: float | None = None


@dataclass
class _TrackState:
    """Mutable per-instance association state used only inside ``build_tracks``."""

    observations: list[FrameObservation]
    cls: str
    name: str | None = None

    @property
    def last(self) -> FrameObservation:
        return self.observations[-1]

    @property
    def velocity(self) -> tuple[float, float]:
        """Return the last centre displacement per second."""
        if len(self.observations) < 2:
            return (0.0, 0.0)
        last = self.observations[-1]
        previous = self.observations[-2]
        dt = (_utc(last.at) - _utc(previous.at)).total_seconds()
        if dt <= 0:
            return (0.0, 0.0)
        last_x, last_y = _bbox_centre(last.bbox)
        previous_x, previous_y = _bbox_centre(previous.bbox)
        return ((last_x - previous_x) / dt, (last_y - previous_y) / dt)

    def predict(self, dt: float) -> tuple[float, float, float, float]:
        """Return the constant-velocity prediction of the last bbox ``dt`` later."""
        velocity_x, velocity_y = self.velocity
        shift_x = velocity_x * dt
        shift_y = velocity_y * dt
        x_min, y_min, x_max, y_max = self.last.bbox
        return (x_min + shift_x, y_min + shift_y, x_max + shift_x, y_max + shift_y)

    def add(self, observation: FrameObservation) -> None:
        """Append one detection and promote a matcher-supplied name."""
        self.observations.append(observation)
        name = _observation_name(observation)
        if name is not None and self.name is None:
            self.name = name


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
    track_id: str = ""
    stationary: bool = False
    parked: bool = False


@dataclass(frozen=True)
class StoryAction:
    """One rule-derived event in a story timeline."""

    at: datetime
    action: str
    entity: str
    zone_id: str | None = None
    confidence: float = 0.0
    track_id: str = ""
    related_track_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        return {
            "at": _utc(self.at).isoformat(),
            "action": self.action,
            "entity": self.entity,
            "zone_id": self.zone_id,
            "confidence": round(float(self.confidence), 3),
            "track_id": self.track_id,
            "related_track_id": self.related_track_id,
        }


@dataclass(frozen=True)
class StoryRelationship:
    """A best-effort association between a subject track and a vehicle track.

    Only ``exits_vehicle`` exists today. It is derived from emergence geometry:
    the subject's first observation overlapped the vehicle and it then
    separated while the vehicle stayed put. No door class or action head is
    involved, so this layer never claims a door opened.
    """

    kind: str
    subject_track_id: str
    vehicle_track_id: str
    at: datetime
    confidence: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        return {
            "kind": self.kind,
            "subject_track_id": self.subject_track_id,
            "vehicle_track_id": self.vehicle_track_id,
            "at": _utc(self.at).isoformat(),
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
    relationships: tuple[StoryRelationship, ...] = ()
    scene_id: str | None = None
    version: int = STORY_VERSION
    partial: bool = False
    partial_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation with no raw frames or arrays.

        When the story window is known, serialization enforces the media-bound
        invariant: actions and relationships outside the window are dropped,
        near-edge timestamps are clamped, and track edges are clamped to the
        same span.
        """
        window: dict[str, Any] | None = None
        window_start: datetime | None = None
        window_end: datetime | None = None
        if self.window is not None:
            window_start = _utc(self.window.start)
            window_end = _utc(self.window.end)
            window = {
                "start": window_start.isoformat(),
                "end": window_end.isoformat(),
                "extended_before": round(float(self.window.extended_before), 3),
                "extended_after": round(float(self.window.extended_after), 3),
                "duration_seconds": round(float(self.window.duration_seconds), 3),
            }

        bounded_actions: list[StoryAction] = []
        for action in self.timeline:
            if window_start is not None and window_end is not None:
                clamped = _clamp_to_window(action.at, window_start, window_end)
                if clamped is None:
                    continue
                if clamped != _utc(action.at):
                    action = replace(action, at=clamped)
            bounded_actions.append(action)

        bounded_relationships: list[StoryRelationship] = []
        for relationship in self.relationships:
            if window_start is not None and window_end is not None:
                clamped = _clamp_to_window(relationship.at, window_start, window_end)
                if clamped is None:
                    continue
                if clamped != _utc(relationship.at):
                    relationship = replace(relationship, at=clamped)
            bounded_relationships.append(relationship)

        bounded_tracks: list[Track] = []
        for track in self.tracks:
            first_at = _utc(track.first_at)
            last_at = _utc(track.last_at)
            if window_start is not None and window_end is not None:
                if last_at < window_start - timedelta(
                    seconds=_WINDOW_EDGE_TOLERANCE_SECONDS
                ) or first_at > window_end + timedelta(seconds=_WINDOW_EDGE_TOLERANCE_SECONDS):
                    continue
                first_at = min(max(first_at, window_start), window_end)
                last_at = min(max(last_at, window_start), window_end)
                if last_at < first_at:
                    continue
            bounded_tracks.append(replace(track, first_at=first_at, last_at=last_at))

        return {
            "version": self.version,
            "summary": self.summary,
            "timeline": [action.to_dict() for action in bounded_actions[:_MAX_TIMELINE_ACTIONS]],
            "relationships": [
                relationship.to_dict()
                for relationship in bounded_relationships[:_MAX_RELATIONSHIPS]
            ],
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
                    "track_id": track.track_id,
                    "stationary": bool(track.stationary),
                    "parked": bool(track.parked),
                }
                for track in bounded_tracks[:_MAX_TRACKS]
            ],
            "window": window,
            "backend": self.backend,
            "frames_analyzed": self.frames_analyzed,
            "scene_id": self.scene_id,
            "partial": self.partial,
            "partial_reason": self.partial_reason,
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
    observations: Sequence[FrameObservation],
    *,
    gap_seconds: float = 5.0,
    bounds: MediaBounds | None = None,
    min_confidence: float = _DEFAULT_MIN_CONFIDENCE,
) -> list[Track]:
    """Group observations into per-instance tracks.

    Detections are associated frame by frame with a one-to-one assignment:
    every open track predicts its next bbox from its constant velocity and pairs
    with at most one detection of the same coarse class, and every detection
    joins at most one track. A pair is accepted only when the predicted box
    overlaps the detection or stays within a scale-relative distance, so a
    detection beyond that gate starts a new track (the spatial discontinuity
    split). A short occlusion is coasted silently while the time gap stays under
    ``gap_seconds``, so a few missed frames never fork one instance.

    A matcher-supplied name is a strong key: two different names never share a
    track, an unnamed detection may still join a named track spatially, and a
    named detection promotes its name onto an unnamed track. ``min_confidence``
    drops weak detections before association.

    When ``bounds`` is known, observations outside the saved media span are
    ignored so a fabricated sample cannot create a track beyond the clip. At
    most ``_MAX_TRACKS`` tracks survive, kept by salience rather than by
    serialization order.
    """
    gap = max(0.0, float(gap_seconds))
    floor = float(min_confidence)
    filtered = [
        observation
        for observation in observations
        if float(observation.confidence) >= floor
        and (bounds is None or bounds.contains(observation.at, tolerance=0.05))
    ]
    frames: dict[datetime, list[FrameObservation]] = {}
    for observation in filtered:
        frames.setdefault(_utc(observation.at), []).append(observation)

    states: list[_TrackState] = []
    for moment in sorted(frames):
        detections = sorted(
            frames[moment],
            key=lambda observation: (
                tuple(float(value) for value in observation.bbox),
                str(observation.entity),
                str(observation.label),
            ),
        )
        candidates: list[tuple[tuple[float, float, float, int, int], int, int]] = []
        for track_index, state in enumerate(states):
            dt = (moment - _utc(state.last.at)).total_seconds()
            if dt < 0 or dt > gap:
                continue
            predicted = state.predict(dt)
            width = max(0.0, state.last.bbox[2] - state.last.bbox[0])
            height = max(0.0, state.last.bbox[3] - state.last.bbox[1])
            scale = max(width, height, 0.05)
            for detection_index, observation in enumerate(detections):
                if _class_for_label(observation.label) != state.cls:
                    continue
                name = _observation_name(observation)
                if state.name is not None and name is not None and name != state.name:
                    continue
                name_match = 1.0 if name is not None and name == state.name else 0.0
                iou = _bbox_iou(predicted, observation.bbox)
                distance = _bbox_centre_distance(predicted, observation.bbox) / scale
                if iou < _TRACK_ASSOCIATION_IOU and distance > _TRACK_ASSOCIATION_NORM_DISTANCE:
                    continue
                key = (-name_match, -iou, distance, track_index, detection_index)
                candidates.append((key, track_index, detection_index))

        candidates.sort(key=lambda candidate: candidate[0])
        used_tracks: set[int] = set()
        used_detections: set[int] = set()
        for _key, track_index, detection_index in candidates:
            if track_index in used_tracks or detection_index in used_detections:
                continue
            used_tracks.add(track_index)
            used_detections.add(detection_index)
            states[track_index].add(detections[detection_index])

        for detection_index, observation in enumerate(detections):
            if detection_index in used_detections:
                continue
            states.append(
                _TrackState(
                    observations=[observation],
                    cls=_class_for_label(observation.label),
                    name=_observation_name(observation),
                )
            )

    tracks = [_track_from_run(state.observations) for state in states]
    if len(tracks) > _MAX_TRACKS:
        tracks = sorted(
            tracks,
            key=lambda track: (
                track.frame_count,
                track.max_confidence,
                _track_name(track) is not None,
                -_utc(track.first_at).timestamp(),
            ),
            reverse=True,
        )[:_MAX_TRACKS]
    tracks.sort(key=lambda track: (_utc(track.first_at), track.entity, track.first_bbox))
    per_entity: dict[str, int] = {}
    for track in tracks:
        per_entity[track.entity] = per_entity.get(track.entity, 0) + 1
    numbered: dict[str, int] = {}
    identified: list[Track] = []
    for track in tracks:
        if per_entity[track.entity] > 1:
            numbered[track.entity] = numbered.get(track.entity, 0) + 1
            track_id = f"{track.entity}#{numbered[track.entity]}"
        else:
            track_id = track.entity
        identified.append(replace(track, track_id=track_id))
    identified.sort(key=lambda track: (_utc(track.first_at), track.entity, track.track_id))
    return identified


def _track_from_run(run: Sequence[FrameObservation]) -> Track:
    ordered = sorted(run, key=lambda observation: _utc(observation.at))
    zones: list[str] = []
    for observation in ordered:
        if observation.zone_id and observation.zone_id not in zones:
            zones.append(observation.zone_id)
    label = str(ordered[0].label)
    assessment = assess_stationary(ordered, label=label)
    return Track(
        entity=_preferred_entity(ordered),
        label=label,
        first_at=_utc(ordered[0].at),
        last_at=_utc(ordered[-1].at),
        frame_count=len(ordered),
        max_confidence=max(float(observation.confidence) for observation in ordered),
        zones=tuple(zones),
        first_bbox=tuple(ordered[0].bbox),  # type: ignore[arg-type]
        last_bbox=tuple(ordered[-1].bbox),  # type: ignore[arg-type]
        observations=tuple(ordered),
        stationary=assessment.stationary,
        parked=assessment.parked,
    )


def build_story_relationships(
    tracks: Sequence[Track],
) -> tuple[StoryRelationship, ...]:
    """Derive best-effort subject/vehicle relationships from track geometry.

    A subject (salient person or pet) is associated with a vehicle only when its
    first observation is inside or substantially overlapping that vehicle and
    it then separates for two consecutive samples while the vehicle is still
    observed and has not moved. A pass-by never qualifies because its first
    bbox is not occupied by the car, and a car that drives away cannot prove an
    exit. The only relationship kind is ``exits_vehicle``: no door class exists,
    so no door action is ever invented here.
    """
    vehicles = [
        track
        for track in tracks
        if _class_for_label(track.label) == "vehicle" and track.observations
    ]
    subjects = [
        track
        for track in tracks
        if _class_for_label(track.label) in ("person", "pet")
        and _is_salient(track)
        and track.observations
    ]

    candidates: list[tuple[tuple[float, int, float, str], StoryRelationship]] = []
    for subject in subjects:
        ordered = sorted(subject.observations, key=lambda observation: _utc(observation.at))
        first = ordered[0]
        best_key: tuple[float, int, float, str] | None = None
        best_relationship: StoryRelationship | None = None
        for vehicle in vehicles:
            vehicle_at_first = _observation_near(vehicle, first.at)
            if vehicle_at_first is None:
                continue
            emergence_overlap = _bbox_overlap_over_subject(first.bbox, vehicle_at_first.bbox)
            if emergence_overlap < _VEHICLE_OCCUPANCY_OVERLAP_RATIO and not _bbox_contains_centre(
                first.bbox, vehicle_at_first.bbox
            ):
                continue
            separation = _find_separation(subject, vehicle, vehicle_at_first)
            if separation is None:
                continue
            separation_index, separation_at = separation
            key = (
                emergence_overlap,
                -separation_index,
                -_utc(vehicle.first_at).timestamp(),
                vehicle.track_id,
            )
            if best_key is not None and key <= best_key:
                continue
            best_key = key
            best_relationship = StoryRelationship(
                kind="exits_vehicle",
                subject_track_id=_track_identity(subject),
                vehicle_track_id=_track_identity(vehicle),
                at=_utc(separation_at),
                confidence=float(subject.max_confidence),
            )
        if best_relationship is not None and best_key is not None:
            candidates.append((best_key, best_relationship))

    candidates.sort(key=lambda item: (_utc(item[1].at), item[1].subject_track_id))
    return tuple(relationship for _key, relationship in candidates[:_MAX_RELATIONSHIPS])


def _find_separation(
    subject: Track,
    vehicle: Track,
    vehicle_at_first: FrameObservation,
) -> tuple[int, datetime] | None:
    """Return the first confirmed separation index and instant for one pair."""
    ordered = sorted(subject.observations, key=lambda observation: _utc(observation.at))
    first_at = _utc(ordered[0].at)
    for index in range(len(ordered) - 1):
        observation = ordered[index]
        if (_utc(observation.at) - first_at).total_seconds() < _VEHICLE_EXIT_MIN_SECONDS:
            continue
        vehicle_observation = _observation_near(vehicle, observation.at)
        if vehicle_observation is None:
            continue
        if not _is_separated(observation.bbox, vehicle_observation.bbox):
            continue
        following = ordered[index + 1]
        following_vehicle = _observation_near(vehicle, following.at)
        if following_vehicle is None:
            continue
        if not _is_separated(following.bbox, following_vehicle.bbox):
            continue
        if (
            _bbox_centre_distance(vehicle_observation.bbox, vehicle_at_first.bbox)
            > _VEHICLE_STATIONARY_DISPLACEMENT
        ):
            continue
        return (index, observation.at)
    return None


def _is_separated(
    subject_bbox: tuple[float, float, float, float],
    vehicle_bbox: tuple[float, float, float, float],
) -> bool:
    """Return whether a subject bbox has left the vehicle bbox."""
    return _bbox_overlap_over_subject(
        subject_bbox, vehicle_bbox
    ) < _VEHICLE_SEPARATION_OVERLAP_RATIO and not _bbox_contains_centre(subject_bbox, vehicle_bbox)


def _pause_episodes(
    observations: Sequence[FrameObservation],
) -> list[datetime]:
    """Return pause onsets for runs of near-stationary observations.

    A run that starts at the first observation is ignored: an object that was
    stationary from the start is parked/present, not stopping. A run only
    qualifies when the track shows sustained centre motion beforehand, so a
    single jitter step cannot manufacture a stop.
    """
    if len(observations) < 2:
        return []
    centres = [_bbox_centre(observation.bbox) for observation in observations]
    areas = [_bbox_area(observation.bbox) for observation in observations]
    moving: list[bool] = []
    for index in range(len(observations) - 1):
        distance = math.hypot(
            centres[index + 1][0] - centres[index][0],
            centres[index + 1][1] - centres[index][1],
        )
        if areas[index] > 0:
            area_change = abs(areas[index + 1] - areas[index]) / areas[index]
        else:
            area_change = 0.0 if areas[index + 1] <= 0 else 1.0
        moving.append(distance >= _MOTION_CENTRE_THRESHOLD or area_change >= _MOTION_AREA_RATIO)

    episodes: list[datetime] = []
    index = 0
    while index < len(moving):
        if moving[index]:
            index += 1
            continue
        run_start = index
        run_end = index
        while run_end + 1 < len(moving) and not moving[run_end + 1]:
            run_end += 1
        if run_start > 0:
            first_observation = run_start
            last_observation = run_end + 1
            observation_count = last_observation - first_observation + 1
            sustained = (
                _utc(observations[last_observation].at) - _utc(observations[first_observation].at)
            ).total_seconds()
            has_moving_pair = any(
                moving[step] and moving[step + 1] for step in range(run_start - 1)
            )
            prior_displacement = max(
                math.hypot(
                    centres[step][0] - centres[first_observation][0],
                    centres[step][1] - centres[first_observation][1],
                )
                for step in range(first_observation)
            )
            if (
                observation_count >= _MIN_PAUSE_SAMPLES
                and sustained >= _MIN_PAUSE_SECONDS
                and has_moving_pair
                and prior_displacement >= _PRIOR_MOTION_DISPLACEMENT
            ):
                episodes.append(_utc(observations[first_observation].at))
        index = run_end + 1
    return episodes


def _normalize_sample_times(
    samples: Sequence[datetime], *, start: datetime, end: datetime
) -> list[datetime]:
    """Normalize sampled times and keep only real samples inside the window.

    The observed grid is authoritative: this never fabricates a final sample at
    the window edge, because a synthetic sample would prove an absence that was
    never observed.
    """
    moments = sorted({_utc(moment) for moment in samples if isinstance(moment, datetime)})
    tolerance = timedelta(seconds=_SAMPLE_EDGE_TOLERANCE_SECONDS)
    return [moment for moment in moments if start - tolerance <= moment <= end + tolerance]


def _approach_episodes(
    observations: Sequence[FrameObservation],
) -> list[datetime]:
    """Return at most one approach onset for a persistent bbox-area increase.

    Growth must reach ``_APPROACH_AREA_RATIO`` over ``_APPROACH_MIN_DISPLACEMENT``
    centre displacement and persist across two consecutive samples, so a
    single-frame detection jitter never counts as an approach.
    """
    if len(observations) < 3:
        return []
    centres = [_bbox_centre(observation.bbox) for observation in observations]
    areas = [_bbox_area(observation.bbox) for observation in observations]
    for baseline in range(len(observations)):
        if areas[baseline] <= 0:
            continue
        threshold = areas[baseline] * _APPROACH_AREA_RATIO
        for later in range(baseline + 1, len(observations) - 1):
            if areas[later] < threshold or areas[later + 1] < threshold:
                continue
            displacement = math.hypot(
                centres[later][0] - centres[baseline][0],
                centres[later][1] - centres[baseline][1],
            )
            if displacement < _APPROACH_MIN_DISPLACEMENT:
                continue
            return [_utc(observations[later].at)]
    return []


def _absence_onset(
    last_at: datetime,
    samples: Sequence[datetime],
    *,
    window_end: datetime,
    min_absence_seconds: float,
    min_absent_samples: int,
) -> datetime | None:
    """Return the first absent sample when a departure is proven, else ``None``.

    Sustained absence requires at least ``min_absent_samples`` consecutive
    samples after the last sighting, spanning at least ``min_absence_seconds``.
    An entity detected in the final sample never leaves, and the returned onset
    is the first absent sample rather than the last sighting.
    """
    if not samples:
        return None
    tolerance = timedelta(seconds=_SAMPLE_EDGE_TOLERANCE_SECONDS)
    final_sample = samples[-1]
    last_seen = _utc(last_at)
    if last_seen >= final_sample - tolerance:
        return None
    end_utc = _utc(window_end)
    if final_sample < end_utc - tolerance:
        deltas = [
            (later - earlier).total_seconds()
            for earlier, later in zip(samples, samples[1:], strict=False)
        ]
        median_interval = statistics.median(deltas) if deltas else 0.0
        median_interval = max(float(median_interval), _SAMPLE_EDGE_TOLERANCE_SECONDS)
        if (end_utc - final_sample).total_seconds() > median_interval:
            return None
    absent = [moment for moment in samples if moment > last_seen + tolerance]
    if len(absent) < max(1, int(min_absent_samples)):
        return None
    if (final_sample - absent[0]).total_seconds() < max(0.0, float(min_absence_seconds)):
        return None
    return absent[0]


def build_timeline(
    tracks: Sequence[Track],
    *,
    anchor: datetime,
    window_end: datetime,
    window_start: datetime | None = None,
    sample_times: Sequence[datetime] = (),
    min_absence_seconds: float = _MIN_ABSENCE_SECONDS,
    min_absent_samples: int = _MIN_ABSENT_SAMPLES,
    relationships: Sequence[StoryRelationship] | None = None,
    suppress_stationary: bool = True,
) -> tuple[StoryAction, ...]:
    """Derive a deterministic structured timeline from tracked entities.

    Actions are derived per track identity. Entry and departure need an
    observed sample grid; without caller-supplied ``sample_times`` neither is
    emitted because absence evidence is unavailable.

    ``relationships`` defaults to :func:`build_story_relationships` so direct
    callers get the derived ``exits_vehicle`` actions too; passing an explicit
    sequence (including ``()``) uses exactly that. One ``exits_vehicle`` action
    is attached to each subject track and the vehicle track receives none.
    """
    if relationships is None:
        derived_relationships = build_story_relationships(tracks)
    else:
        derived_relationships = tuple(relationships)
    relationships_by_subject: dict[str, list[StoryRelationship]] = {}
    for relationship in derived_relationships:
        relationships_by_subject.setdefault(relationship.subject_track_id, []).append(relationship)

    anchor_utc = _utc(anchor)
    end_utc = _utc(window_end)
    if window_start is not None:
        start_utc = _utc(window_start)
    else:
        start_utc = anchor_utc - timedelta(seconds=max(0.0, (end_utc - anchor_utc).total_seconds()))
    absence_evidence_available = bool(sample_times)
    if absence_evidence_available:
        raw_samples = [moment for moment in sample_times if isinstance(moment, datetime)]
    else:
        raw_samples = [observation.at for track in tracks for observation in track.observations]
    samples = _normalize_sample_times(raw_samples, start=start_utc, end=end_utc)
    actions: list[StoryAction] = []

    for track in tracks:
        if suppress_stationary and getattr(track, "parked", False):
            continue
        ordered = list(track.observations)
        label = track.label.lower()
        base_confidence = float(track.max_confidence)
        track_id = track.track_id or track.entity
        first_zone = track.zones[0] if track.zones else None
        last_zone = track.zones[-1] if track.zones else None
        track_actions: list[StoryAction] = []

        if absence_evidence_available and any(moment < _utc(track.first_at) for moment in samples):
            track_actions.append(
                StoryAction(
                    at=_utc(track.first_at),
                    action="enters",
                    entity=track.entity,
                    zone_id=first_zone,
                    confidence=base_confidence,
                    track_id=track_id,
                )
            )

        for approach_at in _approach_episodes(ordered):
            track_actions.append(
                StoryAction(
                    at=approach_at,
                    action="approaches",
                    entity=track.entity,
                    zone_id=first_zone,
                    confidence=base_confidence,
                    track_id=track_id,
                )
            )

        stop_times: list[datetime] = []
        for pause_at in _pause_episodes(ordered):
            action_name = "vehicle_stops" if label in VEHICLE_LABELS else "pauses"
            track_actions.append(
                StoryAction(
                    at=pause_at,
                    action=action_name,
                    entity=track.entity,
                    confidence=base_confidence,
                    track_id=track_id,
                )
            )
            stop_times.append(pause_at)

        if label in PACKAGE_LABELS and ordered:
            sample_gap = 0.0
            if len(ordered) >= 2:
                sample_gap = (_utc(ordered[-1].at) - _utc(ordered[-2].at)).total_seconds()
            if (end_utc - _utc(track.last_at)).total_seconds() <= max(sample_gap, 0.0):
                track_actions.append(
                    StoryAction(
                        at=_utc(track.last_at),
                        action="package_placed",
                        entity=track.entity,
                        zone_id=last_zone,
                        confidence=base_confidence,
                        track_id=track_id,
                    )
                )

        for observation in ordered:
            if observation.posture == "elimination":
                track_actions.append(
                    StoryAction(
                        at=_utc(observation.at),
                        action="pet_squats",
                        entity=track.entity,
                        zone_id=observation.zone_id,
                        confidence=float(observation.confidence),
                        track_id=track_id,
                    )
                )
                break

        if absence_evidence_available:
            onset = _absence_onset(
                _utc(track.last_at),
                samples,
                window_end=end_utc,
                min_absence_seconds=min_absence_seconds,
                min_absent_samples=min_absent_samples,
            )
            if onset is not None:
                track_actions.append(
                    StoryAction(
                        at=onset,
                        action="leaves",
                        entity=track.entity,
                        zone_id=last_zone,
                        confidence=base_confidence,
                        track_id=track_id,
                    )
                )

        for relationship in relationships_by_subject.get(track_id, []):
            separation_observation = _observation_near(track, relationship.at)
            separation_zone = (
                separation_observation.zone_id
                if separation_observation is not None and separation_observation.zone_id
                else last_zone
            )
            track_actions.append(
                StoryAction(
                    at=_utc(relationship.at),
                    action="exits_vehicle",
                    entity=track.entity,
                    zone_id=separation_zone,
                    confidence=base_confidence,
                    track_id=track_id,
                    related_track_id=relationship.vehicle_track_id,
                )
            )

        if stop_times:
            earliest_stop = min(stop_times)
            track_actions = [
                action
                for action in track_actions
                if not (action.action == "approaches" and _utc(action.at) > earliest_stop)
            ]
        actions.extend(track_actions)

    actions.sort(key=lambda action: (_utc(action.at), _ACTION_ORDER.get(action.action, 99)))
    bounded: list[StoryAction] = []
    for action in actions:
        clamped = _clamp_to_window(action.at, start_utc, end_utc)
        if clamped is None:
            continue
        if clamped != _utc(action.at):
            action = replace(action, at=clamped)
        bounded.append(action)
    return tuple(bounded[:_MAX_TIMELINE_ACTIONS])


def _subject_for_label(label: str) -> str:
    """Map one detection label to the summary's subject noun."""
    lowered = str(label).lower()
    if lowered in PET_LABELS:
        return "pet"
    if lowered in VEHICLE_LABELS:
        return "vehicle"
    if lowered in PERSON_LABELS:
        return "person"
    return lowered or "object"


def _vehicle_reference(track: Track | None) -> str:
    """Return ``the <name>`` for a matcher-named vehicle, else ``a vehicle``."""
    if track is not None:
        name = _track_name(track)
        if name is not None:
            return f"the {name}"
    return "a vehicle"


def _verbs_for_actions(
    actions: Sequence[StoryAction], tracks_by_id: Mapping[str, Track] | None = None
) -> list[str]:
    """Render verbs chronologically, deduped and free of stop/approach contradictions."""
    action_names = [action.action for action in actions]
    stop_times = [
        _utc(action.at) for action in actions if action.action in ("pauses", "vehicle_stops")
    ]
    earliest_stop = min(stop_times) if stop_times else None
    verbs: list[str] = []
    seen: set[str] = set()
    for action in sorted(actions, key=lambda item: _utc(item.at)):
        name = action.action
        if name in seen:
            continue
        if name == "approaches" and earliest_stop is not None and _utc(action.at) > earliest_stop:
            continue
        seen.add(name)
        if name == "enters":
            verbs.append("entered")
        elif name == "approaches":
            verbs.append("approached")
        elif name == "pauses":
            pause_count = action_names.count("pauses")
            verbs.append(f"paused {pause_count} time" + ("" if pause_count == 1 else "s"))
        elif name == "vehicle_stops":
            verbs.append("stopped")
        elif name == "package_placed":
            verbs.append("left a package")
        elif name == "pet_squats":
            verbs.append("squatted")
        elif name == "leaves":
            verbs.append("left")
        elif name == "exits_vehicle":
            vehicle: Track | None = None
            if tracks_by_id is not None and action.related_track_id is not None:
                vehicle = tracks_by_id.get(action.related_track_id)
            verbs.append(f"exited {_vehicle_reference(vehicle)}")
    return verbs


def _track_identity(track: Track) -> str:
    """Return the key that maps a track to its timeline actions."""
    return track.track_id or track.entity


def _track_name(track: Track) -> str | None:
    """Return the matcher-supplied name of a track, if it has one."""
    return _name_or_none(track.entity, track.label)


def _subject_phrase(track: Track) -> str:
    """Return ``A vehicle`` for an unknown entity or a ``Name the vehicle`` phrase."""
    subject = _subject_for_label(track.label)
    name = _track_name(track)
    if name is not None:
        return f"{name} the {subject}"
    sublabel = specific_sublabel(track.label)
    if sublabel is not None and subject in ("vehicle", "pet"):
        return f"A {subject} ({sublabel})"
    return f"A {subject}"


def _plural_subject(subject: str) -> str:
    """Return the plural subject noun used by a counted clause."""
    if subject == "person":
        return "people"
    return f"{subject}s"


def _describe_track(
    track: Track,
    actions: Sequence[StoryAction],
    tracks_by_id: Mapping[str, Track] | None = None,
) -> str:
    """Render one clause using only this track's actions."""
    prefix = _subject_phrase(track)
    name = _track_name(track)
    if name is not None and actions and all(action.action == "exits_vehicle" for action in actions):
        prefix = name
    verbs = _verbs_for_actions(actions, tracks_by_id)
    zone = next((action.zone_id for action in actions if action.zone_id), None)
    zone_suffix = f" in {zone}" if zone else ""
    if verbs:
        return f"{prefix} {', '.join(verbs)}{zone_suffix}."
    seconds = max(0.0, (_utc(track.last_at) - _utc(track.first_at)).total_seconds())
    return f"{prefix} was tracked for {round(seconds)} s{zone_suffix}."


def _describe_group(
    subject: str,
    group: Sequence[Track],
    per_track: dict[str, list[StoryAction]],
    tracks_by_id: Mapping[str, Track] | None = None,
) -> str:
    """Render a group of same-subject tracks without blending their actions."""
    if len(group) == 1:
        track = group[0]
        return _describe_track(track, per_track.get(_track_identity(track), []), tracks_by_id)

    verb_lists = [
        _verbs_for_actions(per_track.get(_track_identity(track), []), tracks_by_id)
        for track in group
    ]
    collapsed = all(_track_name(track) is None for track in group) and all(
        verbs == verb_lists[0] for verbs in verb_lists
    )
    if not collapsed:
        return " ".join(
            _describe_track(track, per_track.get(_track_identity(track), []), tracks_by_id)
            for track in group
        )

    prefix = f"{len(group)} {_plural_subject(subject)}"
    verbs = verb_lists[0]
    if verbs:
        actions = per_track.get(_track_identity(group[0]), [])
        zone = next((action.zone_id for action in actions if action.zone_id), None)
        zone_suffix = f" in {zone}" if zone else ""
        return f"{prefix} {', '.join(verbs)}{zone_suffix}."
    seconds = max(
        max(0.0, (_utc(track.last_at) - _utc(track.first_at)).total_seconds()) for track in group
    )
    return f"{prefix} were tracked for {round(seconds)} s."


_SUBJECT_ORDER = {"person": 0, "pet": 1}


def _join_parts(parts: Sequence[str]) -> str:
    """Join subject parts with commas and a final ``and``."""
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + f" and {parts[-1]}"


def _group_exit_parts(members: Sequence[Track]) -> list[str]:
    """Render the subject parts of one shared-vehicle exit clause.

    Named members are never folded into an anonymous count. Unnamed members are
    counted by subject noun; named members' names are appended after the counts.
    """
    names = [_track_name(track) for track in members]
    if all(name is not None for name in names):
        return [name for name in names if name is not None]
    counts: dict[str, int] = {}
    named: list[str] = []
    for track, name in zip(members, names, strict=True):
        if name is not None:
            named.append(name)
        else:
            noun = _subject_for_label(track.label)
            counts[noun] = counts.get(noun, 0) + 1
    parts: list[str] = []
    for noun in ("person", "pet"):
        count = counts.pop(noun, 0)
        if count == 1:
            parts.append(f"a {noun}")
        elif count > 1:
            parts.append(f"{count} {_plural_subject(noun)}")
    for noun in sorted(counts):
        count = counts[noun]
        parts.append(f"a {noun}" if count == 1 else f"{count} {_plural_subject(noun)}")
    parts.extend(named)
    return parts


def summarize_story(actions: Sequence[StoryAction], tracks: Sequence[Track]) -> str:
    """Build a short deterministic sentence naming every salient subject.

    A track is salient when it was seen at least twice or reached a confidence
    of ``0.5``; when nothing qualifies every track is used. This is the
    documented dominant-entity rule: no silent ``tracks[0]`` pick.

    Clauses are keyed by track identity, so two instances that share a subject
    noun but differ in motion get separate clauses and one object's actions are
    never attributed to another. A group of identical unnamed instances
    collapses to an explicit count instead of a shared-agent verb.

    Subjects that exited the same vehicle produce one grouped clause keyed by
    that vehicle's track id, so two people leaving different cars are never
    counted together. Only their ``exits_vehicle`` actions are consumed by the
    group; any residual action (such as ``leaves``) keeps its own clause.
    """
    if not tracks and not actions:
        return "No activity detected in the clip."

    salient = [track for track in tracks if _is_salient(track)]
    if not salient:
        salient = list(tracks)
    if not salient:
        return "No activity detected in the clip."

    tracks_by_id = {_track_identity(track): track for track in tracks}
    per_track: dict[str, list[StoryAction]] = {}
    for action in actions:
        per_track.setdefault(action.track_id or action.entity, []).append(action)

    exits_by_vehicle: dict[str, list[Track]] = {}
    for track in salient:
        for action in per_track.get(_track_identity(track), []):
            if action.action == "exits_vehicle" and action.related_track_id:
                members = exits_by_vehicle.setdefault(action.related_track_id, [])
                if track not in members:
                    members.append(track)

    entries: list[tuple[tuple[float, float, datetime], int, int, str]] = []
    consumed: set[str] = set()
    for vehicle_id, members in exits_by_vehicle.items():
        if len(members) < 2:
            continue
        ordered_members = sorted(
            members,
            key=lambda track: (
                _SUBJECT_ORDER.get(_subject_for_label(track.label), 2),
                _utc(track.first_at),
                track.track_id,
            ),
        )
        parts = _group_exit_parts(ordered_members)
        if not parts:
            continue
        clause = f"{_join_parts(parts)} exited {_vehicle_reference(tracks_by_id.get(vehicle_id))}."
        clause = clause[0].upper() + clause[1:]
        key = (
            -max(track.frame_count for track in ordered_members),
            -max(track.max_confidence for track in ordered_members),
            min(_utc(track.first_at) for track in ordered_members),
        )
        entries.append((key, 0, len(entries), clause))
        for track in ordered_members:
            identity = _track_identity(track)
            consumed.add(identity)
            per_track[identity] = [
                action for action in per_track.get(identity, []) if action.action != "exits_vehicle"
            ]

    groups: dict[tuple[str, frozenset[tuple[str, str]]], list[Track]] = {}
    for track in salient:
        identity = _track_identity(track)
        if identity in consumed and not per_track.get(identity):
            continue
        signature = frozenset(
            (action.action, action.related_track_id or "") for action in per_track.get(identity, [])
        )
        groups.setdefault((_subject_for_label(track.label), signature), []).append(track)

    ordered = sorted(
        groups.items(),
        key=lambda item: (
            -max(track.frame_count for track in item[1]),
            -max(track.max_confidence for track in item[1]),
            min(_utc(track.first_at) for track in item[1]),
        ),
    )

    for index, ((subject, _signature), group) in enumerate(ordered):
        clause = _describe_group(subject, group, per_track, tracks_by_id)
        key = (
            -max(track.frame_count for track in group),
            -max(track.max_confidence for track in group),
            min(_utc(track.first_at) for track in group),
        )
        entries.append((key, 1, index, clause))

    entries.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return " ".join(entry[3] for entry in entries)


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
    return [start_utc + step * index for index in range(count - 1)] + [end_utc]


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
    sublabel = specific_sublabel(label)
    detail = f" ({sublabel})" if sublabel is not None else ""
    if label in PET_LABELS:
        return (
            "known_pet",
            "INFO",
            f"Known pet activity{detail} confirmed by sustained object detection",
        )
    if label in VEHICLE_LABELS:
        return (
            "vehicle",
            "LOW",
            f"Vehicle activity{detail} confirmed by sustained object detection",
        )
    if label in PERSON_LABELS:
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
    unverified_fallback: bool = False,
    suppress_stationary: bool = True,
) -> StoryCorrection | None:
    """Decide whether temporal evidence justifies an additive correction.

    ``unverified_fallback`` marks an aggressive-fallback ``unknown_visitor`` row
    that carried no provider person signal or local person detection; only then
    may sustained local tracks repair it. A plain ``unknown_visitor`` row is
    never demoted.
    """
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

    # An ignored (false positive), abstained, or unverified aggressive-fallback
    # row is repaired only by sustained multi-frame object evidence. The row is
    # never deleted: the caller records the correction additively and keeps the
    # immutable Pass 1 snapshot. A plain unknown_visitor row is never demoted.
    repairable = category in ("false_positive", "abstained") or (
        category == "unknown_visitor" and unverified_fallback
    )
    if repairable:
        sustained_tracks = [track for track in tracks if track.frame_count >= 2]
        if suppress_stationary:
            sustained_tracks = [
                track for track in sustained_tracks if not getattr(track, "parked", False)
            ]
        if len(observations) < 2 or not sustained_tracks:
            return None

        def _precedence(label: str) -> int:
            if label in PERSON_LABELS:
                return 0
            if label in PET_LABELS:
                return 1
            if label in VEHICLE_LABELS:
                return 2
            return 3

        sustained_tracks.sort(
            key=lambda track: (
                _precedence(str(track.label).lower()),
                -track.frame_count,
                -track.max_confidence,
            )
        )
        for track in sustained_tracks:
            target = _ignored_label_target(str(track.label).lower())
            if target is None:
                continue
            corrected_category, corrected_threat, corrected_summary = target
            if category == "unknown_visitor":
                original_threat = "MEDIUM"
                original_summary = "Unverified motion"
            elif category == "false_positive":
                original_threat = "INFO"
                original_summary = "False positive"
            else:
                original_threat = "INFO"
                original_summary = "Unclassified activity"
            return StoryCorrection(
                original_category=category,
                original_threat=original_threat,
                original_summary=original_summary,
                category=corrected_category,
                threat=corrected_threat,
                summary=corrected_summary,
                reason="sustained_object_detection",
                evidence_frames=track.frame_count,
                provenance={
                    "source": "pass2_story",
                    "backend": backend or "unknown",
                    "entity": track.entity,
                    "label": track.label,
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
