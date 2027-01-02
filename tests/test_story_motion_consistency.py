"""Pure-domain regressions for story motion consistency (issue #255).

A parked object present from the first sampled frame must stay a neutral
presence story: no invented entry, stop, approach or departure. Genuine
approaches and sustained departures must keep working.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from lookout.domain.story import (
    FrameObservation,
    StoryAction,
    build_timeline,
    build_tracks,
    summarize_story,
)

ANCHOR = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _samples(count: int, *, step: float = 1.0) -> list[datetime]:
    return [ANCHOR + timedelta(seconds=step * index) for index in range(count)]


def _stream(
    moments: list[datetime],
    entity: str,
    label: str,
    bbox: tuple[float, float, float, float],
    *,
    confidence: float = 0.9,
) -> list[FrameObservation]:
    return [FrameObservation(moment, entity, label, confidence, bbox) for moment in moments]


def test_parked_vehicle_present_from_first_to_last_sample_has_no_motion_actions() -> None:
    start = ANCHOR
    end = start + timedelta(seconds=11)
    samples = _samples(23, step=0.5)
    bbox = (0.4945, 0.1113, 0.6035, 0.3052)
    tracks = build_tracks(_stream(samples, "vehicle", "vehicle", bbox, confidence=0.58))
    actions = build_timeline(
        tracks, anchor=start, window_start=start, window_end=end, sample_times=samples
    )
    assert [action.action for action in actions] == []
    assert summarize_story(actions, tracks) == "A vehicle was tracked for 11 s."


def test_stationary_pet_and_person_have_no_motion_actions() -> None:
    start = ANCHOR
    end = start + timedelta(seconds=11)
    samples = _samples(23, step=0.5)
    tracks = build_tracks(
        _stream(samples, "person", "person", (0.1, 0.2, 0.2, 0.8))
        + _stream(samples, "Mochi", "dog", (0.3, 0.4, 0.5, 0.7), confidence=0.8)
    )
    actions = build_timeline(
        tracks, anchor=start, window_start=start, window_end=end, sample_times=samples
    )
    assert [action.action for action in actions] == []
    summary = summarize_story(actions, tracks)
    assert "person" in summary and "pet" in summary
    assert not any(
        verb in summary.lower() for verb in ("entered", "approached", "paused", "stopped", "left")
    )


def test_leaves_requires_sustained_tail_absence_and_final_sample_absence() -> None:
    start = ANCHOR
    samples = _samples(20)
    end = samples[-1]
    bbox = (0.1, 0.2, 0.3, 0.8)

    one_absent_tracks = build_tracks(_stream(samples[:19], "person", "person", bbox))
    one_absent_actions = build_timeline(
        one_absent_tracks,
        anchor=start,
        window_start=start,
        window_end=end,
        sample_times=samples,
    )
    assert "leaves" not in [action.action for action in one_absent_actions]

    final_present_tracks = build_tracks(
        _stream(samples[:16], "person", "person", bbox)
        + _stream(samples[-1:], "person", "person", bbox)
    )
    final_present_actions = build_timeline(
        final_present_tracks,
        anchor=start,
        window_start=start,
        window_end=end,
        sample_times=samples,
    )
    assert "leaves" not in [action.action for action in final_present_actions]

    sustained_tracks = build_tracks(_stream(samples[:16], "person", "person", bbox))
    sustained_actions = build_timeline(
        sustained_tracks,
        anchor=start,
        window_start=start,
        window_end=end,
        sample_times=samples,
    )
    sustained_leaves = [action for action in sustained_actions if action.action == "leaves"]
    assert [action.action for action in sustained_actions].count("leaves") == 1
    assert sustained_leaves[0].at == samples[16]


def test_approaches_requires_persistent_displacement_not_single_frame_jitter() -> None:
    start = ANCHOR
    samples = _samples(13)
    end = samples[-1]
    baseline = (0.1, 0.1, 0.2, 0.3)
    jitter_bboxes = [baseline] * 13
    jitter_bboxes[10] = (0.1, 0.1, 0.3, 0.3)
    jitter_tracks = build_tracks(
        [
            FrameObservation(moment, "person", "person", 0.9, bbox)
            for moment, bbox in zip(samples, jitter_bboxes, strict=True)
        ]
    )
    jitter_actions = build_timeline(
        jitter_tracks,
        anchor=start,
        window_start=start,
        window_end=end,
        sample_times=samples,
    )
    assert "approaches" not in [action.action for action in jitter_actions]

    genuine_observations = []
    for index, moment in enumerate(samples):
        width = 0.1 + 0.2 * (index / 12)
        genuine_observations.append(
            FrameObservation(moment, "person", "person", 0.9, (0.1, 0.1, 0.1 + width, 0.3))
        )
    genuine_tracks = build_tracks(genuine_observations)
    genuine_actions = build_timeline(
        genuine_tracks,
        anchor=start,
        window_start=start,
        window_end=end,
        sample_times=samples,
    )
    assert [action.action for action in genuine_actions].count("approaches") == 1
    assert "approached" in summarize_story(genuine_actions, genuine_tracks).lower()


def test_genuine_front_door_approach_is_retained() -> None:
    start = ANCHOR
    samples = _samples(25, step=0.5)
    first = (0.4344, 0.5188, 0.5076, 0.5609)
    last = (0.5455, 0.5276, 0.6429, 0.5760)
    observations = []
    for index in range(24):
        fraction = index / 23
        bbox = tuple(first[axis] + (last[axis] - first[axis]) * fraction for axis in range(4))
        observations.append(FrameObservation(samples[index], "vehicle", "vehicle", 0.9, bbox))
    tracks = build_tracks(observations)
    actions = build_timeline(
        tracks,
        anchor=start,
        window_start=start,
        window_end=samples[-1],
        sample_times=samples,
    )
    verbs = [action.action for action in actions]
    assert verbs.count("approaches") == 1
    assert "leaves" not in verbs
    assert "approached" in summarize_story(actions, tracks).lower()


def test_genuine_leave_after_sustained_absence_is_retained() -> None:
    start = ANCHOR
    samples = _samples(13)
    observations = _stream(samples[:7], "person", "person", (0.1, 0.2, 0.3, 0.8))
    tracks = build_tracks(observations)
    actions = build_timeline(
        tracks,
        anchor=start,
        window_start=start,
        window_end=samples[-1],
        sample_times=samples,
    )
    leaves = [action for action in actions if action.action == "leaves"]
    assert [action.action for action in actions].count("leaves") == 1
    assert leaves[0].at == samples[7]
    assert "enters" not in [action.action for action in actions]


def test_two_same_label_objects_are_tracked_separately() -> None:
    samples = _samples(13)
    parked = _stream(samples, "vehicle", "vehicle", (0.05, 0.1, 0.2, 0.35))
    other = _stream(samples[:6], "vehicle", "vehicle", (0.6, 0.4, 0.75, 0.7))
    tracks = build_tracks(parked + other)
    assert len(tracks) == 2
    assert len({track.track_id for track in tracks}) == 2
    assert sorted(track.frame_count for track in tracks) == [6, 13]


def test_one_object_leaves_while_another_remains() -> None:
    start = ANCHOR
    samples = _samples(13)
    stay = _stream(samples, "vehicle", "vehicle", (0.6, 0.4, 0.75, 0.7))
    leave = _stream(samples[:6], "vehicle", "vehicle", (0.05, 0.1, 0.2, 0.35))
    tracks = build_tracks(stay + leave)
    assert len(tracks) == 2
    actions = build_timeline(
        tracks,
        anchor=start,
        window_start=start,
        window_end=samples[-1],
        sample_times=samples,
        suppress_stationary=False,
    )
    assert [action.action for action in actions].count("leaves") == 1
    leaving = next(track for track in tracks if track.frame_count == 6)
    remaining = next(track for track in tracks if track.frame_count == 13)
    assert [action.track_id for action in actions if action.action == "leaves"] == [
        leaving.track_id
    ]
    assert not [action for action in actions if action.track_id == remaining.track_id]


def test_two_vehicle_objects_with_different_motion_are_described_separately() -> None:
    start = ANCHOR
    samples = _samples(13)
    parked = _stream(samples, "vehicle", "vehicle", (0.05, 0.1, 0.2, 0.35))
    mover = []
    for index, moment in enumerate(samples[2:]):
        width = 0.10 + 0.02 * index
        mover.append(
            FrameObservation(moment, "vehicle", "vehicle", 0.9, (0.55, 0.45, 0.55 + width, 0.75))
        )
    tracks = build_tracks(parked + mover)
    assert len(tracks) == 2
    actions = build_timeline(
        tracks,
        anchor=start,
        window_start=start,
        window_end=samples[-1],
        sample_times=samples,
    )
    summary = summarize_story(actions, tracks)
    assert summary.count("A vehicle") == 2
    clauses = [clause for clause in summary.split(". ") if clause]
    parked_clause = next(clause for clause in clauses if "tracked" in clause)
    assert "entered" not in parked_clause and "approached" not in parked_clause
    assert not any("left" in clause for clause in clauses)
    moving_clause = next(clause for clause in clauses if "tracked" not in clause)
    assert "entered" in moving_clause or "approached" in moving_clause


def test_multi_subject_summary_names_person_pet_and_vehicle() -> None:
    start = ANCHOR
    samples = _samples(13)
    tracks = build_tracks(
        _stream(samples, "vehicle", "vehicle", (0.05, 0.1, 0.2, 0.35))
        + _stream(samples, "person", "person", (0.3, 0.3, 0.4, 0.8))
        + _stream(samples, "Mochi", "dog", (0.4, 0.45, 0.55, 0.7), confidence=0.8)
    )
    actions = build_timeline(
        tracks,
        anchor=start,
        window_start=start,
        window_end=samples[-1],
        sample_times=samples,
    )
    summary = summarize_story(actions, tracks)
    assert "person" in summary.lower()
    assert "pet" in summary.lower()
    assert "vehicle" in summary.lower()
    assert not any(
        verb in summary.lower() for verb in ("entered", "approached", "paused", "stopped", "left")
    )


@pytest.mark.parametrize("label", ["vehicle", "car", "truck", "bus", "motorcycle"])
def test_vehicle_labels_share_pause_semantics(label: str) -> None:
    samples = _samples(4)
    moving_observations = [
        FrameObservation(
            moment,
            "vehicle",
            label,
            0.9,
            (0.2 + 0.05 * min(index, 2), 0.45, 0.45 + 0.05 * min(index, 2), 0.8),
        )
        for index, moment in enumerate(samples)
    ]
    tracks = build_tracks(moving_observations)
    actions = build_timeline(tracks, anchor=ANCHOR, window_end=samples[-1])
    assert [action.action for action in actions] == ["vehicle_stops"]

    parked_tracks = build_tracks(_stream(samples, "vehicle", label, (0.2, 0.45, 0.45, 0.8)))
    parked_actions = build_timeline(parked_tracks, anchor=ANCHOR, window_end=samples[-1])
    assert [action.action for action in parked_actions] == []


def test_summary_drops_an_approach_that_follows_a_stop() -> None:
    samples = _samples(3)
    tracks = build_tracks(_stream(samples, "vehicle", "vehicle", (0.2, 0.45, 0.45, 0.8)))
    track = tracks[0]
    actions = [
        StoryAction(
            at=samples[1],
            action="vehicle_stops",
            entity="vehicle",
            confidence=0.9,
            track_id=track.track_id,
        ),
        StoryAction(
            at=samples[2],
            action="approaches",
            entity="vehicle",
            confidence=0.9,
            track_id=track.track_id,
        ),
    ]
    summary = summarize_story(actions, tracks)
    assert "approached" not in summary.lower()
    assert "stopped" in summary.lower()


def test_timeline_drops_an_approach_that_follows_a_stop() -> None:
    start = ANCHOR
    samples = _samples(11)
    bboxes = [
        (0.2, 0.4, 0.4, 0.6),
        (0.25, 0.4, 0.45, 0.6),
        (0.3, 0.4, 0.5, 0.6),
        (0.3, 0.4, 0.5, 0.6),
        (0.3, 0.4, 0.5, 0.6),
        (0.3, 0.4, 0.5, 0.6),
        (0.3, 0.4, 0.6, 0.6),
        (0.3, 0.4, 0.7, 0.6),
        (0.3, 0.4, 0.8, 0.6),
        (0.3, 0.4, 0.9, 0.6),
        (0.3, 0.4, 1.0, 0.6),
    ]
    observations = [
        FrameObservation(moment, "vehicle", "vehicle", 0.9, bbox)
        for moment, bbox in zip(samples, bboxes, strict=True)
    ]
    tracks = build_tracks(observations)
    actions = build_timeline(
        tracks, anchor=start, window_start=start, window_end=samples[-1], sample_times=samples
    )
    assert "approaches" not in [action.action for action in actions]
    assert [action.action for action in actions] == ["vehicle_stops"]
