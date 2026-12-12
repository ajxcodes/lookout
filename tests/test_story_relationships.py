"""Regressions for relationship-aware story narratives (issue #257).

The story derives a best-effort ``exits_vehicle`` association from emergence
geometry only. A parked car stays neutral, a pass-by is never an exit, subjects
sharing a vehicle render as one grouped clause, and no door action is invented
because the detector has no door class.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from lookout.domain.frame_window import MediaBounds, TimeWindow
from lookout.domain.story import (
    ENTITY_LABELS,
    FrameObservation,
    Story,
    build_story_relationships,
    build_timeline,
    build_tracks,
    summarize_story,
)
from lookout.domain.story_bounds import clamp_story_to_media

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


def _actions(tracks: list, moments: list[datetime]) -> tuple:
    return build_timeline(
        tracks,
        anchor=moments[0],
        window_start=moments[0],
        window_end=moments[-1],
        sample_times=moments,
    )


def _exit_scene() -> tuple[list, list[datetime]]:
    """One parked SUV and one person whose first bbox is inside it."""
    moments = _samples(10)
    suv = (0.35, 0.30, 0.65, 0.70)
    observations = _stream(moments, "vehicle", "vehicle", suv)
    for index, moment in enumerate(moments):
        x = 0.44 - 0.035 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (x, 0.32, x + 0.10, 0.68))
        )
    return build_tracks(observations), moments


def test_person_emerging_from_parked_vehicle_exits() -> None:
    """TR-1 (AC1): emergence geometry yields one exit and the car stays neutral."""
    tracks, moments = _exit_scene()
    timeline = _actions(tracks, moments)
    relationships = build_story_relationships(tracks)

    person = next(track for track in tracks if track.label == "person")
    vehicle = next(track for track in tracks if track.label == "vehicle")

    assert len(relationships) == 1
    assert relationships[0].kind == "exits_vehicle"
    assert relationships[0].subject_track_id == person.track_id
    assert relationships[0].vehicle_track_id == vehicle.track_id

    exit_actions = [action for action in timeline if action.action == "exits_vehicle"]
    assert len(exit_actions) == 1
    assert exit_actions[0].related_track_id == vehicle.track_id
    assert [action.action for action in timeline if action.track_id == vehicle.track_id] == []
    assert (
        summarize_story(timeline, tracks)
        == "A person exited a vehicle. A vehicle was tracked for 9 s."
    )


def test_person_walking_past_parked_vehicle_has_no_exit() -> None:
    """TR-2 (AC2): no first-frame occupancy means no exit and no car motion."""
    moments = _samples(10)
    observations = _stream(moments, "vehicle", "vehicle", (0.30, 0.30, 0.60, 0.70))
    for index, moment in enumerate(moments):
        x = 0.05 + 0.06 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (x, 0.35, x + 0.10, 0.68))
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert build_story_relationships(tracks) == ()
    assert "exits_vehicle" not in [action.action for action in timeline]
    summary = summarize_story(timeline, tracks)
    assert "exited" not in summary
    assert summary == "A person was tracked for 9 s. A vehicle was tracked for 9 s."


def test_two_people_and_pet_exit_one_vehicle_grouped() -> None:
    """TR-3 (AC3): three subjects leaving one SUV render as one clause."""
    moments = _samples(12)
    suv = (0.30, 0.28, 0.70, 0.72)
    observations = _stream(moments, "vehicle", "vehicle", suv)
    for index, moment in enumerate(moments):
        first_x = 0.31 - 0.02 * index
        second_x = 0.62 + 0.02 * index
        dog_x = 0.47 - 0.04 * index
        dog_y = 0.50 + 0.018 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (first_x, 0.30, first_x + 0.06, 0.65))
        )
        observations.append(
            FrameObservation(
                moment, "person", "person", 0.9, (second_x, 0.30, second_x + 0.06, 0.65)
            )
        )
        observations.append(
            FrameObservation(moment, "dog", "dog", 0.9, (dog_x, dog_y, dog_x + 0.07, dog_y + 0.12))
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)
    relationships = build_story_relationships(tracks)

    assert len(relationships) == 3
    assert len({relationship.vehicle_track_id for relationship in relationships}) == 1
    for track in tracks:
        if track.label in ("person", "dog"):
            owned = [action for action in timeline if action.track_id == track.track_id]
            assert [action.action for action in owned] == ["exits_vehicle"]
    assert summarize_story(timeline, tracks) == (
        "2 people and a pet exited a vehicle. A vehicle was tracked for 11 s."
    )


def test_single_person_and_pet_exit_grouped() -> None:
    """TR-4 (AC5): a person and a pet leaving one vehicle share one clause."""
    moments = _samples(12)
    suv = (0.30, 0.28, 0.70, 0.72)
    observations = _stream(moments, "vehicle", "vehicle", suv)
    for index, moment in enumerate(moments):
        x = 0.32 - 0.02 * index
        pet_x = 0.60 + 0.02 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (x, 0.30, x + 0.06, 0.65))
        )
        observations.append(
            FrameObservation(moment, "pet", "dog", 0.9, (pet_x, 0.55, pet_x + 0.07, 0.67))
        )
    tracks = build_tracks(observations)

    relationships = build_story_relationships(tracks)
    assert len(relationships) == 2
    assert len({relationship.vehicle_track_id for relationship in relationships}) == 1
    assert summarize_story(_actions(tracks, moments), tracks) == (
        "A person and a pet exited a vehicle. A vehicle was tracked for 11 s."
    )


def test_vehicle_leaving_before_people_does_not_associate() -> None:
    """TR-5 (AC5): a car already driving away cannot prove an exit."""
    moments = _samples(10)
    observations = [
        FrameObservation(moment, "person", "person", 0.9, (0.35, 0.35, 0.45, 0.65))
        for moment in moments
    ]
    observations += _stream(moments[:3], "vehicle", "vehicle", (0.30, 0.30, 0.60, 0.70))
    for index, moment in enumerate(moments[3:7], start=3):
        x = 0.30 + 0.12 * (index - 2)
        observations.append(
            FrameObservation(moment, "vehicle", "vehicle", 0.9, (x, 0.30, x + 0.30, 0.70))
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert build_story_relationships(tracks) == ()
    assert "exits_vehicle" not in [action.action for action in timeline]
    assert "exited" not in summarize_story(timeline, tracks)


def test_single_frame_inside_vehicle_is_not_an_exit() -> None:
    """TR-6 (AC5): one inside sample and one outside sample prove nothing."""
    moments = _samples(2)
    observations = _stream(moments, "vehicle", "vehicle", (0.30, 0.30, 0.60, 0.70))
    observations.append(
        FrameObservation(moments[0], "person", "person", 0.9, (0.35, 0.32, 0.45, 0.68))
    )
    observations.append(
        FrameObservation(moments[1], "person", "person", 0.9, (0.10, 0.32, 0.20, 0.68))
    )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert build_story_relationships(tracks) == ()
    assert "exits_vehicle" not in [action.action for action in timeline]


def test_named_exit_uses_confident_name_and_unknown_stays_generic() -> None:
    """TR-7 (AC6): only matcher-supplied names are rendered."""
    moments = _samples(10)
    suv = (0.35, 0.30, 0.65, 0.70)
    named = _stream(moments, "Blue SUV", "vehicle", suv)
    for index, moment in enumerate(moments):
        x = 0.44 - 0.035 * index
        named.append(FrameObservation(moment, "Alvin", "person", 0.9, (x, 0.32, x + 0.10, 0.68)))
    named_tracks = build_tracks(named)
    named_summary = summarize_story(_actions(named_tracks, moments), named_tracks)
    assert "Alvin exited the Blue SUV." in named_summary
    assert "the person" not in named_summary

    generic = _stream(moments, "vehicle", "vehicle", suv)
    for index, moment in enumerate(moments):
        x = 0.44 - 0.035 * index
        generic.append(FrameObservation(moment, "person", "person", 0.9, (x, 0.32, x + 0.10, 0.68)))
    generic_tracks = build_tracks(generic)
    generic_summary = summarize_story(_actions(generic_tracks, moments), generic_tracks)
    assert generic_summary == "A person exited a vehicle. A vehicle was tracked for 9 s."
    assert "Alvin" not in generic_summary
    assert "Blue SUV" not in generic_summary


def test_no_door_action_is_ever_emitted() -> None:
    """TR-8 (AC4): the model has no door class, so no door action is invented."""
    tracks, moments = _exit_scene()
    timeline = _actions(tracks, moments)
    summary = summarize_story(timeline, tracks)
    relationships = build_story_relationships(tracks)

    allowed = {
        "enters",
        "exits_vehicle",
        "vehicle_stops",
        "package_placed",
        "pet_squats",
        "approaches",
        "pauses",
        "leaves",
    }
    for action in timeline:
        assert action.action in allowed
    assert "door" not in summary.lower()
    assert "door" not in ENTITY_LABELS
    assert all("door" not in relationship.kind for relationship in relationships)


def test_read_projection_bounds_relationships() -> None:
    """TR-9 (AC1): serialization and the read clamp bound relationship timestamps."""
    tracks, moments = _exit_scene()
    relationships = build_story_relationships(tracks)
    timeline = build_timeline(
        tracks,
        anchor=moments[0],
        window_start=moments[0],
        window_end=moments[-1],
        sample_times=moments,
        relationships=relationships,
    )
    story = Story(
        summary=summarize_story(timeline, tracks),
        timeline=timeline,
        tracks=tuple(tracks),
        relationships=relationships,
        window=TimeWindow(start=moments[0], end=moments[-1]),
        backend="onnx",
        frames_analyzed=len(moments),
    )

    payload = story.to_dict()
    assert len(payload["relationships"]) == 1
    entry = payload["relationships"][0]
    assert entry["kind"] == "exits_vehicle"
    assert entry["subject_track_id"] and entry["vehicle_track_id"]
    assert datetime.fromisoformat(entry["at"]) <= moments[-1]

    late = (replace(relationships[0], at=moments[-1] + timedelta(seconds=30)),)
    late_story = Story(
        summary="A person exited a vehicle.",
        timeline=(),
        tracks=(),
        relationships=late,
        window=TimeWindow(start=moments[0], end=moments[-1]),
        backend="onnx",
        frames_analyzed=len(moments),
    )
    assert late_story.to_dict()["relationships"] == []

    projected = clamp_story_to_media(
        payload, MediaBounds(start=moments[0], end=moments[0] + timedelta(seconds=3))
    )
    assert projected["relationships"] == []
    assert projected["partial"] is True
    assert payload["relationships"], "projection must not mutate the input payload"


def test_two_people_exiting_different_vehicles_are_not_merged() -> None:
    """TR-10 (AC1/AC3): different vehicles never share a counted clause."""
    moments = _samples(10)
    observations = _stream(moments, "vehicle", "vehicle", (0.10, 0.30, 0.35, 0.70))
    observations += _stream(moments, "vehicle", "vehicle", (0.65, 0.30, 0.90, 0.70))
    for index, moment in enumerate(moments):
        left_x = 0.12 - 0.02 * index
        right_x = 0.83 + 0.02 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (left_x, 0.32, left_x + 0.06, 0.68))
        )
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (right_x, 0.32, right_x + 0.06, 0.68))
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)
    relationships = build_story_relationships(tracks)
    summary = summarize_story(timeline, tracks)

    assert len(relationships) == 2
    assert len({relationship.vehicle_track_id for relationship in relationships}) == 2
    assert summary.count("exited") == 2
    assert "2 people" not in summary


def test_vehicle_absent_at_separation_does_not_associate() -> None:
    """TR-11 (AC5): a car gone before the separation cannot prove an exit."""
    moments = _samples(10)
    observations = _stream(moments[:3], "vehicle", "vehicle", (0.30, 0.30, 0.60, 0.70))
    for index, moment in enumerate(moments[:6]):
        x = 0.36 - 0.04 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (x, 0.32, x + 0.10, 0.68))
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)

    assert build_story_relationships(tracks) == ()
    assert "exits_vehicle" not in [action.action for action in timeline]


def test_grouped_exit_keeps_residual_actions_on_their_own_track() -> None:
    """TR-12 (AC3): a later departure keeps its own clause instead of blending."""
    moments = _samples(12)
    suv = (0.30, 0.28, 0.70, 0.72)
    observations = _stream(moments, "vehicle", "vehicle", suv)
    for index, moment in enumerate(moments):
        first_x = 0.31 - 0.02 * index
        observations.append(
            FrameObservation(moment, "person", "person", 0.9, (first_x, 0.30, first_x + 0.06, 0.65))
        )
    for index, moment in enumerate(moments[:8]):
        second_x = 0.62 + 0.02 * index
        observations.append(
            FrameObservation(
                moment, "person", "person", 0.9, (second_x, 0.30, second_x + 0.06, 0.65)
            )
        )
    tracks = build_tracks(observations)
    timeline = _actions(tracks, moments)
    summary = summarize_story(timeline, tracks)

    grouped_clause = next(clause for clause in summary.split(". ") if "exited" in clause)
    assert grouped_clause.startswith("2 people")
    assert "left" not in grouped_clause
    assert summary.count(" left.") == 1
