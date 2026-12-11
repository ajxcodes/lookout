"""Same-class instance tracking regressions (issue #256).

Two physical objects of one class must stay separate tracks and separate story
clauses: a parked vehicle must never inherit a passing vehicle's motion, two
people or two pets must be described as distinct instances, a matcher-supplied
name must survive dropout, and a short occlusion must not fork one instance.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest

from lookout.domain.story import (
    _MAX_TRACKS,
    FrameObservation,
    Story,
    StoryAction,
    Track,
    build_timeline,
    build_tracks,
    summarize_story,
)

ANCHOR = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _samples(count: int, *, step: float = 1.0) -> list[datetime]:
    return [ANCHOR + timedelta(seconds=step * index) for index in range(count)]


def _stream(
    moments: Sequence[datetime],
    entity: str,
    label: str,
    bbox: tuple[float, float, float, float],
    *,
    confidence: float = 0.9,
) -> list[FrameObservation]:
    return [FrameObservation(moment, entity, label, confidence, bbox) for moment in moments]


def _actions(tracks: Sequence[Track], moments: Sequence[datetime]) -> tuple[StoryAction, ...]:
    return build_timeline(
        tracks,
        anchor=moments[0],
        window_start=moments[0],
        window_end=moments[-1],
        sample_times=moments,
    )


def _iou(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> float:
    overlap_width = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    overlap_height = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    intersection = overlap_width * overlap_height
    union = (
        (first[2] - first[0]) * (first[3] - first[1])
        + (second[2] - second[0]) * (second[3] - second[1])
        - intersection
    )
    return intersection / union if union > 0 else 0.0


def test_parked_and_moving_vehicle_keep_separate_identities() -> None:
    """TR-6 (AC1): the mover's entry and departure never touch the parked car."""
    moments = _samples(13)
    parked_bbox = (0.05, 0.10, 0.25, 0.45)
    observations = _stream(moments, "vehicle", "vehicle", parked_bbox)
    for index, moment in enumerate(moments[2:9], start=2):
        x = 0.85 - 0.06 * index
        observations.append(
            FrameObservation(moment, "vehicle", "vehicle", 0.9, (x, 0.10, x + 0.20, 0.45))
        )

    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert len(tracks) == 2
    parked = next(track for track in tracks if track.first_bbox[0] < 0.30)
    mover = next(track for track in tracks if track.first_bbox[0] > 0.50)
    assert parked.track_id != mover.track_id
    assert parked.frame_count == len(moments)
    assert parked.last_bbox == parked_bbox
    assert [action.action for action in timeline if action.track_id == parked.track_id] == []
    mover_verbs = {action.action for action in timeline if action.track_id == mover.track_id}
    assert {"enters", "leaves"} <= mover_verbs

    summary = summarize_story(timeline, tracks)
    parked_clause = next(clause for clause in summary.split(". ") if "tracked" in clause)
    assert not any(verb in parked_clause for verb in ("entered", "approached", "stopped", "left"))


def test_nms_dropped_overlap_does_not_bleed_parked_track() -> None:
    """TR-7 (AC1): a per-class NMS gap must not transfer the mover onto the parked box."""
    moments = _samples(20)
    parked_bbox = (0.30, 0.30, 0.50, 0.62)
    observations: list[FrameObservation] = []
    for index, moment in enumerate(moments):
        boxes = [(parked_bbox, 0.75)]
        if 2 <= index <= 15:
            x = 0.95 - 0.075 * (index - 2)
            boxes.append(((x, 0.30, x + 0.20, 0.62), 0.70))
        kept: list[tuple[tuple[float, float, float, float], float]] = []
        for bbox, confidence in sorted(boxes, key=lambda item: -item[1]):
            if any(_iou(bbox, existing[0]) >= 0.45 for existing in kept):
                continue
            kept.append((bbox, confidence))
        observations.extend(
            FrameObservation(moment, "vehicle", "vehicle", confidence, bbox)
            for bbox, confidence in kept
        )

    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert len(tracks) == 2
    parked = next(track for track in tracks if track.first_bbox[0] < 0.35)
    mover = next(track for track in tracks if track.first_bbox[0] > 0.60)
    assert parked.track_id != mover.track_id
    assert parked.frame_count == len(moments)
    assert parked.last_bbox == parked_bbox
    assert "leaves" not in {
        action.action for action in timeline if action.track_id == parked.track_id
    }
    mover_verbs = {action.action for action in timeline if action.track_id == mover.track_id}
    assert {"enters", "leaves"} <= mover_verbs


def test_two_people_are_described_as_two_instances() -> None:
    """TR-8 (AC2): two people in one clip are counted separately."""
    moments = _samples(12)
    observations = _stream(moments, "person", "person", (0.10, 0.30, 0.20, 0.85)) + _stream(
        moments, "person", "person", (0.70, 0.30, 0.80, 0.85)
    )

    tracks = build_tracks(observations)

    assert len(tracks) == 2
    assert len({track.track_id for track in tracks}) == 2
    assert "2 people" in summarize_story(_actions(tracks, moments), tracks)


def test_two_pets_are_described_as_two_instances() -> None:
    """TR-9 (AC2): a dog and a cat are counted separately, not merged."""
    moments = _samples(12)
    observations = _stream(moments, "pet", "dog", (0.10, 0.40, 0.25, 0.60)) + _stream(
        moments, "pet", "cat", (0.65, 0.40, 0.80, 0.60)
    )

    tracks = build_tracks(observations)

    assert len(tracks) == 2
    assert len({track.track_id for track in tracks}) == 2
    assert "2 pets" in summarize_story(_actions(tracks, moments), tracks)


def test_named_vehicle_and_unknown_vehicle_stay_separate_and_named() -> None:
    """TR-10 (AC3): a matcher name stays on its own track and clause."""
    moments = _samples(12)
    observations = _stream(moments, "Blue Honda", "vehicle", (0.08, 0.30, 0.28, 0.62))
    for index, moment in enumerate(moments[3:], start=3):
        x = 0.50 + 0.03 * index
        observations.append(
            FrameObservation(moment, "vehicle", "vehicle", 0.85, (x, 0.30, x + 0.20, 0.62))
        )

    tracks = build_tracks(observations)
    summary = summarize_story(_actions(tracks, moments), tracks)

    assert len(tracks) == 2
    assert len({track.track_id for track in tracks}) == 2
    assert "Blue Honda" in summary
    assert "A vehicle" in summary


def test_named_entity_survives_matcher_dropout() -> None:
    """TR-11 (AC3): a name that drops out for a frame must not fork one car."""
    moments = _samples(12)
    observations = [
        FrameObservation(
            moment,
            "Blue Honda" if index % 2 == 0 else "vehicle",
            "vehicle",
            0.85,
            (0.10, 0.30, 0.30, 0.62),
        )
        for index, moment in enumerate(moments)
    ]

    tracks = build_tracks(observations)
    summary = summarize_story(_actions(tracks, moments), tracks)

    assert len(tracks) == 1
    assert "Blue Honda" in summary
    assert "entered" not in summary


def test_brief_occlusion_keeps_one_track() -> None:
    """TR-12 (AC4): two missed frames coast; they do not start a second track."""
    moments = _samples(12)
    keep = [index for index in range(12) if index not in (6, 7)]
    observations = [
        FrameObservation(moments[index], "person", "person", 0.9, (0.10, 0.25, 0.20, 0.80))
        for index in keep
    ]

    tracks = build_tracks(observations)

    assert len(tracks) == 1
    assert tracks[0].frame_count == 10


def test_occlusion_with_nearby_second_person_does_not_swap() -> None:
    """TR-13 (AC4): the stationary instance keeps its box after a two-frame gap."""
    moments = _samples(12)
    keep = [index for index in range(12) if index not in (5, 6)]
    observations = [
        FrameObservation(moments[index], "person", "person", 0.9, (0.10, 0.25, 0.20, 0.80))
        for index in keep
    ]
    for index, moment in enumerate(moments):
        x = 0.35 + 0.03 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (x, 0.25, x + 0.10, 0.80))
        )

    tracks = build_tracks(observations)

    assert len(tracks) == 2
    stationary = next(track for track in tracks if track.first_bbox[0] == pytest.approx(0.10))
    walker = next(track for track in tracks if track is not stationary)
    assert stationary.track_id != walker.track_id
    assert stationary.first_bbox[0] == pytest.approx(0.10)
    assert stationary.last_bbox[0] == pytest.approx(0.10)
    assert walker.first_bbox[0] == pytest.approx(0.35)
    assert walker.last_bbox[0] == pytest.approx(0.68)


def test_crossing_walkers_keep_their_own_path() -> None:
    """TR-14 (AC4): constant-velocity prediction prevents a crossing identity swap."""
    moments = _samples(14)
    observations = []
    for index, moment in enumerate(moments):
        first_x = 0.10 + 0.05 * index
        second_x = 0.80 - 0.05 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (first_x, 0.30, first_x + 0.08, 0.80))
        )
        observations.append(
            FrameObservation(
                moment, "person", "person", 0.9, (second_x, 0.30, second_x + 0.08, 0.80)
            )
        )

    tracks = build_tracks(observations)
    by_id = {track.track_id: track for track in tracks}

    assert len(tracks) == 2
    assert by_id["person#1"].first_bbox[0] == pytest.approx(0.10)
    assert by_id["person#1"].last_bbox[0] == pytest.approx(0.75)
    assert by_id["person#2"].first_bbox[0] == pytest.approx(0.80)
    assert by_id["person#2"].last_bbox[0] == pytest.approx(0.15)


def test_track_id_is_serialized() -> None:
    """TR-15 (AC6): track_id is persisted on every track and timeline action."""
    moments = _samples(12)
    observations = _stream(moments, "person", "person", (0.10, 0.30, 0.20, 0.85))
    observations += _stream(moments[3:], "person", "person", (0.70, 0.30, 0.80, 0.85))
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    story = Story(
        summary=summarize_story(timeline, tracks),
        timeline=timeline,
        tracks=tuple(tracks),
        window=None,
        backend="onnx",
        frames_analyzed=len(moments),
    )
    payload = story.to_dict()

    assert timeline
    assert all("track_id" in entry for entry in payload["tracks"])
    track_ids = {entry["track_id"] for entry in payload["tracks"]}
    assert len(track_ids) == len(payload["tracks"])
    assert payload["timeline"]
    assert all(action["track_id"] in track_ids for action in payload["timeline"])


def test_build_tracks_caps_track_count() -> None:
    """TR-16 (AC6): the salience cap keeps at most _MAX_TRACKS instances."""
    moments = _samples(2)
    observations: list[FrameObservation] = []
    for index in range(10):
        x = 0.01 + 0.098 * index
        observations.extend(_stream(moments, "person", "person", (x, 0.40, x + 0.06, 0.50)))

    tracks = build_tracks(observations)

    assert len(tracks) == _MAX_TRACKS
    assert len({track.track_id for track in tracks}) == _MAX_TRACKS
