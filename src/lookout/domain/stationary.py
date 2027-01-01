"""Pure-domain stationary / parked object assessment for Pass 2 tracks."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from lookout.domain.object_labels import is_vehicle_label

#: Minimum observations before a track can be called stationary/parked.
STATIONARY_MIN_OBSERVATIONS = 4
#: Minimum observation span in seconds before a track can be called stationary.
STATIONARY_MIN_SPAN_SECONDS = 2.0
#: Maximum allowed centre displacement from the first observation.
STATIONARY_MAX_CENTRE_DISPLACEMENT = 0.02
#: Maximum allowed relative bbox-area change from the first observation.
STATIONARY_MAX_AREA_RATIO_CHANGE = 0.25
#: Maximum allowed mean frame-difference motion overlap over the bbox.
STATIONARY_MAX_MOTION_OVERLAP = 0.05


@dataclass(frozen=True)
class StationaryAssessment:
    """Outcome of stationary/parked assessment for one observation run."""

    stationary: bool
    parked: bool
    max_displacement: float
    max_area_change: float
    mean_motion_overlap: float | None
    reason: str


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _bbox_centre(bbox: Sequence[float]) -> tuple[float, float]:
    x_min, y_min, x_max, y_max = bbox
    return ((float(x_min) + float(x_max)) / 2.0, (float(y_min) + float(y_max)) / 2.0)


def _bbox_area(bbox: Sequence[float]) -> float:
    x_min, y_min, x_max, y_max = bbox
    return max(0.0, float(x_max) - float(x_min)) * max(0.0, float(y_max) - float(y_min))


def assess_stationary(observations: Sequence[Any], label: str) -> StationaryAssessment:
    """Assess whether one track's observations describe a stationary object.

    Requires at least :data:`STATIONARY_MIN_OBSERVATIONS` observations spanning
    at least :data:`STATIONARY_MIN_SPAN_SECONDS`. Geometry (centre displacement
    and bbox area change) and available frame-difference motion overlap must all
    remain within their thresholds. A stationary vehicle label is tagged
    ``parked``; other stationary labels stay ``stationary`` only.
    """
    ordered = sorted(
        (
            observation
            for observation in observations
            if getattr(observation, "at", None) is not None
        ),
        key=lambda observation: _utc(observation.at),
    )
    if not ordered:
        return StationaryAssessment(
            stationary=False,
            parked=False,
            max_displacement=0.0,
            max_area_change=0.0,
            mean_motion_overlap=None,
            reason="insufficient_observations",
        )

    first = ordered[0]
    first_centre = _bbox_centre(first.bbox)
    first_area = _bbox_area(first.bbox)
    max_displacement = 0.0
    max_area_change = 0.0
    overlaps: list[float] = []
    for observation in ordered:
        centre = _bbox_centre(observation.bbox)
        distance = math.hypot(centre[0] - first_centre[0], centre[1] - first_centre[1])
        max_displacement = max(max_displacement, distance)
        area = _bbox_area(observation.bbox)
        if first_area > 0.0:
            area_change = abs(area - first_area) / first_area
        else:
            area_change = 0.0 if area <= 0.0 else 1.0
        max_area_change = max(max_area_change, area_change)
        overlap = getattr(observation, "motion_overlap", None)
        if overlap is not None:
            overlaps.append(abs(float(overlap)))
    mean_motion_overlap = (sum(overlaps) / len(overlaps)) if overlaps else None

    span_seconds = (_utc(ordered[-1].at) - _utc(ordered[0].at)).total_seconds()

    def _result(stationary: bool, reason: str) -> StationaryAssessment:
        parked = stationary and is_vehicle_label(label)
        return StationaryAssessment(
            stationary=stationary,
            parked=parked,
            max_displacement=max_displacement,
            max_area_change=max_area_change,
            mean_motion_overlap=mean_motion_overlap,
            reason=reason,
        )

    if len(ordered) < STATIONARY_MIN_OBSERVATIONS:
        return _result(False, "insufficient_observations")
    if span_seconds < STATIONARY_MIN_SPAN_SECONDS:
        return _result(False, "insufficient_span")
    if max_displacement > STATIONARY_MAX_CENTRE_DISPLACEMENT:
        return _result(False, "displacement_exceeded")
    if max_area_change > STATIONARY_MAX_AREA_RATIO_CHANGE:
        return _result(False, "area_change_exceeded")
    if mean_motion_overlap is not None and mean_motion_overlap > STATIONARY_MAX_MOTION_OVERLAP:
        return _result(False, "motion_overlap_exceeded")
    if is_vehicle_label(label):
        return _result(True, "stationary_vehicle")
    return _result(True, "stationary_object")
