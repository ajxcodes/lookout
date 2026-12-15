"""Pass 2 temporal story: window policy, tracking, reconciliation and skips."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lookout.adapters.clip_frames import ClipFrameExtractor, split_jpeg_stream
from lookout.adapters.continuous_recorder import ClipWindowInfo
from lookout.adapters.light_ml import ClipAnalysisResult
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, CascadeConfig, LookoutConfig
from lookout.domain.frame_window import MediaBounds, TimeWindow, WindowPolicy, resolve_window
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.story import (
    FrameObservation,
    Story,
    StoryAction,
    TimedFrame,
    Track,
    activity_times,
    build_timeline,
    build_tracks,
    decide_correction,
    evenly_spaced_times,
    fingerprint,
    scene_id_for,
    story_is_candidate,
    summarize_story,
)

ANCHOR = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _person_observations(frames: list[TimedFrame]) -> list[FrameObservation]:
    return [
        FrameObservation(
            at=frame.at,
            entity="person",
            label="person",
            confidence=0.9,
            bbox=(0.1 + 0.01 * index, 0.2, 0.3 + 0.01 * index, 0.8),
        )
        for index, frame in enumerate(frames)
    ]


class StoryDetector:
    posture_min_frames = 3

    def __init__(self, factory: Any = None, *, sustained: bool = False) -> None:
        self.factory = factory or _person_observations
        self.sustained = sustained

    def detect_objects(self, frame_bytes: bytes) -> tuple[list[Any], float]:
        return [], 0.0

    def analyze_timed_frames(self, frames: list[TimedFrame], **_kwargs: Any) -> ClipAnalysisResult:
        observations = self.factory(frames)
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=sorted({observation.entity for observation in observations}),
            traversed_zones=[],
            sustained_elimination=self.sustained,
            best_confidence=0.9,
            telemetry={"frames_analyzed": len(frames)},
            observations=observations,
            backend="onnx",
        )

    def analyze_clip_frames(self, frames: list[bytes], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=["person"],
            traversed_zones=[],
            sustained_elimination=False,
            best_confidence=0.9,
            telemetry={"frames_analyzed": len(frames)},
        )


class OfflineDetector:
    posture_min_frames = 3

    def analyze_timed_frames(self, frames: list[TimedFrame], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=0,
            tracked_entities=[],
            traversed_zones=[],
            sustained_elimination=False,
            backend="unavailable",
            unavailable_reason="model_not_found",
        )

    def analyze_clip_frames(self, frames: list[bytes], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=0,
            tracked_entities=[],
            traversed_zones=[],
            sustained_elimination=False,
            telemetry={"frames_analyzed": 0},
        )


class EmptyDetector(StoryDetector):
    def analyze_timed_frames(self, frames: list[TimedFrame], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=[],
            traversed_zones=[],
            sustained_elimination=False,
            telemetry={"frames_analyzed": len(frames)},
            observations=[],
            backend="onnx",
        )


def _standing_pet(frames: list[TimedFrame]) -> list[FrameObservation]:
    return [
        FrameObservation(
            at=frame.at,
            entity="Mochi",
            label="dog",
            confidence=0.8,
            bbox=(0.2, 0.45, 0.45, 0.8),
            posture="standing",
        )
        for frame in frames
    ]


def _elimination_pet(frames: list[TimedFrame]) -> list[FrameObservation]:
    return [
        FrameObservation(
            at=frame.at,
            entity="Mochi",
            label="dog",
            confidence=0.8,
            bbox=(0.2, 0.45, 0.45, 0.8),
            posture="elimination",
        )
        for frame in frames
    ]


class Recorder:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.clip_calls: list[list[datetime]] = []

    async def send_notification(self, *, event: Any, target: str, message: str) -> None:
        self.sent.append(message)

    def window_samples(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Any = (),
        max_samples: int | None = None,
    ) -> list[Any]:
        return []

    def clip_window(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        duration: float | None = None,
        activity: Any = (),
        wait_for_post: bool = True,
    ) -> None:
        self.clip_calls.append(list(activity))
        return None

    def effective_window_policy(self, duration: float | None = None) -> WindowPolicy:
        return WindowPolicy()


class _Sample:
    def __init__(self, at: datetime, data: bytes) -> None:
        self.at = at
        self.data = data


class BoundedBufferRecorder(Recorder):
    """A recorder double that honours the resolved window bounds."""

    def __init__(self, times: list[datetime], policy: WindowPolicy | None = None) -> None:
        super().__init__()
        self.policy = policy or WindowPolicy()
        self.samples = [_Sample(moment, b"\xff\xd8f\xff\xd9") for moment in times]
        self.requested: list[tuple[datetime, datetime]] = []
        self.clip_durations: list[float] = []
        self.clip_path: Path | None = None

    def has_buffer(self, camera_id: str) -> bool:
        return True

    def window_samples(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Any = (),
        max_samples: int | None = None,
    ) -> list[Any]:
        window = resolve_window(anchor, activity, self.policy)
        self.requested.append((window.start, window.end))
        return [sample for sample in self.samples if window.start <= sample.at <= window.end]

    def clip_window(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        duration: float | None = None,
        activity: Any = (),
        wait_for_post: bool = True,
    ) -> Any:
        self.clip_calls.append(list(activity))
        self.clip_durations.append(float(duration or 0.0))
        return self.clip_path


def _event_without_frames(event_id: str, *, anchor: datetime = ANCHOR) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=anchor,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion detected on camera cam1",
    )


def _app_with(
    detector: Any, *, fallback_category: EventCategory = EventCategory.ABSTAINED
) -> tuple[Any, InMemoryEventRepository, Recorder]:
    config = LookoutConfig(
        cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://127.0.0.1/cam1")],
        cascade=CascadeConfig(fallback_category=fallback_category),
    )
    repo = InMemoryEventRepository()
    app = create_app(config=config, repository=repo)
    recorder = Recorder()
    app.state.event_service.notification = recorder
    app.state.event_service.light_ml_detector = detector
    app.state.event_service.vision_inference = None
    app.state.continuous_recorder = recorder
    return app, repo, recorder


def _event(
    event_id: str = "evt-1",
    *,
    anchor: datetime = ANCHOR,
    category: EventCategory = EventCategory.UNKNOWN_VISITOR,
    summary: str = "Motion detected on camera cam1",
    frame_count: int = 10,
) -> CameraEvent:
    event = CameraEvent(
        id=event_id,
        camera_id="cam1",
        timestamp=anchor,
        category=category,
        threat_level=ThreatLevel.MEDIUM,
        summary=summary,
    )
    frames = [b"\xff\xd8frame-%d\xff\xd9" % index for index in range(frame_count)]
    times = [anchor + timedelta(seconds=offset) for offset in range(-4, 6)]
    event.metadata["clip_frame_samples"] = frames
    event.metadata["clip_frame_times"] = [moment.isoformat() for moment in times[:frame_count]]
    return event


async def _run(app: Any, repo: InMemoryEventRepository, event: CameraEvent) -> CameraEvent:
    await repo.save(event)
    await app.state.on_clip_ready(event)
    stored = await repo.get_by_id(event.id)
    assert stored is not None
    return stored


def test_default_window_is_five_before_and_five_after() -> None:
    window = resolve_window(ANCHOR, [], WindowPolicy())
    assert window.duration_seconds == 10.0
    assert window.start == ANCHOR - timedelta(seconds=5)
    assert window.end == ANCHOR + timedelta(seconds=5)


def test_window_extends_in_five_second_steps_while_activity_continues() -> None:
    dense = [ANCHOR + timedelta(seconds=second) for second in range(6, 41)]
    window = resolve_window(ANCHOR, dense, WindowPolicy())
    assert round((window.end - ANCHOR).total_seconds(), 1) == 30.0
    assert window.extended_after == 25.0


def test_window_stops_after_five_seconds_of_quiet() -> None:
    quiet = [ANCHOR + timedelta(seconds=second) for second in (6, 7, 8)]
    window = resolve_window(ANCHOR, quiet, WindowPolicy())
    assert window.extended_after == 5.0
    assert window.end == ANCHOR + timedelta(seconds=10)


def test_activity_times_excludes_low_confidence_and_non_entity_labels() -> None:
    observations = [
        FrameObservation(ANCHOR, "noise", "package", 0.99, (0.0, 0.0, 0.1, 0.1)),
        FrameObservation(ANCHOR, "dim", "person", 0.1, (0.0, 0.0, 0.1, 0.1)),
        FrameObservation(
            ANCHOR + timedelta(seconds=1), "car", "vehicle", 0.7, (0.0, 0.0, 0.1, 0.1)
        ),
    ]
    assert activity_times(observations) == [ANCHOR + timedelta(seconds=1)]


def test_build_tracks_splits_on_gap_and_keeps_bbox_path() -> None:
    observations = [
        FrameObservation(ANCHOR, "person", "person", 0.9, (0.1, 0.1, 0.2, 0.5)),
        FrameObservation(
            ANCHOR + timedelta(seconds=1), "person", "person", 0.8, (0.15, 0.1, 0.3, 0.5)
        ),
        FrameObservation(
            ANCHOR + timedelta(seconds=10), "person", "person", 0.7, (0.2, 0.1, 0.4, 0.5)
        ),
        FrameObservation(
            ANCHOR + timedelta(seconds=11), "person", "person", 0.6, (0.25, 0.1, 0.5, 0.5)
        ),
    ]
    tracks = build_tracks(observations, gap_seconds=5.0)
    assert len(tracks) == 2
    assert [track.frame_count for track in tracks] == [2, 2]
    assert tracks[0].first_bbox == (0.1, 0.1, 0.2, 0.5)
    assert tracks[0].last_bbox == (0.15, 0.1, 0.3, 0.5)


def test_timeline_records_enter_approach_pause_and_leave() -> None:
    start = ANCHOR
    end = ANCHOR + timedelta(seconds=8)
    samples = [start + timedelta(seconds=0.5 * index) for index in range(17)]
    observations = [
        FrameObservation(samples[2], "person", "person", 0.9, (0.1, 0.2, 0.2, 0.8)),
        FrameObservation(samples[3], "person", "person", 0.9, (0.1, 0.2, 0.3, 0.8)),
        FrameObservation(samples[4], "person", "person", 0.9, (0.1, 0.2, 0.4, 0.8)),
        *[
            FrameObservation(samples[index], "person", "person", 0.9, (0.1, 0.2, 0.4, 0.8))
            for index in range(5, 11)
        ],
    ]
    tracks = build_tracks(observations)
    actions = build_timeline(
        tracks, anchor=start, window_start=start, window_end=end, sample_times=samples
    )
    assert [action.action for action in actions] == [
        "enters",
        "approaches",
        "pauses",
        "leaves",
    ]
    timestamps = [action.at for action in actions]
    assert timestamps == sorted(timestamps)


def test_timeline_does_not_report_leaving_when_entity_is_present_at_clip_end() -> None:
    end = ANCHOR + timedelta(seconds=12)
    samples = [ANCHOR + timedelta(seconds=0.5 * index) for index in range(25)]
    vehicle = [
        FrameObservation(samples[index], "vehicle", "vehicle", 0.9, (0.1, 0.2, 0.4, 0.8))
        for index in range(24)  # last observed at 11.5 s, final sample at 12.0 s
    ]
    track = build_tracks(vehicle)[0]
    actions = build_timeline(
        [track],
        anchor=ANCHOR + timedelta(seconds=6),
        window_start=ANCHOR,
        window_end=end,
        sample_times=samples,
    )
    assert "leaves" not in [action.action for action in actions]


def test_timeline_reports_leaving_only_after_observed_absence_to_clip_end() -> None:
    end = ANCHOR + timedelta(seconds=12)
    samples = [ANCHOR + timedelta(seconds=0.5 * index) for index in range(25)]
    person = [
        FrameObservation(samples[index], "person", "person", 0.9, (0.1, 0.2, 0.4, 0.8))
        for index in range(17)  # last observed at 8.0 s
    ]
    track = build_tracks(person)[0]
    actions = build_timeline(
        [track],
        anchor=ANCHOR + timedelta(seconds=6),
        window_start=ANCHOR,
        window_end=end,
        sample_times=samples,
    )
    leaves = [action for action in actions if action.action == "leaves"]
    assert leaves
    assert leaves[0].at <= end


def test_story_dict_drops_timeline_and_track_timestamps_outside_media_window() -> None:
    window = TimeWindow(start=ANCHOR, end=ANCHOR + timedelta(seconds=8))
    out_of_bounds = StoryAction(
        at=ANCHOR + timedelta(seconds=10),
        action="enters",
        entity="person",
        confidence=0.9,
    )
    observations = [
        FrameObservation(
            ANCHOR + timedelta(seconds=offset), "person", "person", 0.9, (0.1, 0.2, 0.4, 0.8)
        )
        for offset in (0, 4, 8)
    ]
    story = Story(
        summary="A person entered.",
        timeline=(out_of_bounds,),
        tracks=tuple(build_tracks(observations)),
        window=window,
        backend="onnx",
        frames_analyzed=10,
    )
    payload = story.to_dict()
    assert payload["timeline"] == []
    for track in payload["tracks"]:
        assert datetime.fromisoformat(track["first_at"]) >= window.start
        assert datetime.fromisoformat(track["last_at"]) <= window.end


def test_story_summary_names_every_salient_entity() -> None:
    pet = [
        FrameObservation(
            ANCHOR + timedelta(seconds=index), "Mochi", "dog", 0.8, (0.2, 0.4, 0.5, 0.8)
        )
        for index in range(3)
    ]
    person = [
        FrameObservation(
            ANCHOR + timedelta(seconds=index), "person", "person", 0.9, (0.1, 0.2, 0.4, 0.8)
        )
        for index in range(5)
    ]
    tracks = build_tracks(person + pet)
    actions = build_timeline(
        tracks,
        anchor=ANCHOR + timedelta(seconds=2),
        window_start=ANCHOR,
        window_end=ANCHOR + timedelta(seconds=12),
        sample_times=[ANCHOR + timedelta(seconds=index) for index in range(13)],
    )
    summary = summarize_story(actions, tracks).lower()
    assert "person" in summary and "pet" in summary


def test_story_dict_is_json_safe() -> None:
    observations = _person_observations(
        [TimedFrame(ANCHOR + timedelta(seconds=i), b"f") for i in (-2, 0, 2)]
    )
    tracks = build_tracks(observations)
    actions = build_timeline(tracks, anchor=ANCHOR, window_end=ANCHOR + timedelta(seconds=5))
    story = Story(
        summary=summarize_story(actions, tracks),
        timeline=actions,
        tracks=tuple(tracks),
        window=resolve_window(ANCHOR, [], WindowPolicy()),
        backend="onnx",
        frames_analyzed=3,
    )
    payload = story.to_dict()
    json.dumps(payload)
    assert isinstance(payload["window"]["start"], str)
    assert isinstance(payload["window"]["end"], str)

    def _no_bytes(value: Any) -> bool:
        if isinstance(value, bytes):
            return False
        if isinstance(value, dict):
            return all(_no_bytes(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return all(_no_bytes(item) for item in value)
        return True

    assert _no_bytes(payload)


async def test_story_is_skipped_when_onnx_is_unavailable() -> None:
    app, repo, recorder = _app_with(OfflineDetector())
    stored = await _run(app, repo, _event())
    assert stored.metadata["pass2"]["analyzed"] is False
    assert stored.metadata["pass2"]["skip_reason"] == "onnx_unavailable"
    assert "story" not in stored.metadata
    assert recorder.sent == []


async def test_frameless_clip_ready_is_a_skip_not_a_success() -> None:
    app, repo, recorder = _app_with(StoryDetector())
    event = CameraEvent(
        id="evt-frameless",
        camera_id="cam1",
        timestamp=ANCHOR,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion detected",
        media_uri="/media/events/does-not-exist.mp4",
    )
    stored = await _run(app, repo, event)
    assert stored.metadata["pass2"]["analyzed"] is False
    assert stored.metadata["pass2"]["skip_reason"] == "no_frames"
    assert "clip_enrichment" not in stored.metadata
    assert recorder.sent == []


async def test_pass2_notifies_only_on_a_meaningful_change() -> None:
    app, repo, recorder = _app_with(StoryDetector())
    event = _event()
    frames = list(event.metadata["clip_frame_samples"])
    times = list(event.metadata["clip_frame_times"])
    stored = await _run(app, repo, event)
    assert len(recorder.sent) == 1
    first = dict(stored.metadata["pass2"])
    assert first["notified_digest"] == first["digest"]

    replay = stored
    replay.metadata["clip_frame_samples"] = frames
    replay.metadata["clip_frame_times"] = times
    await app.state.on_clip_ready(replay)
    assert len(recorder.sent) == 1

    app.state.event_service.config.pet_elimination_notifications = True
    app.state.event_service.notification_threshold = ThreatLevel.INFO
    app.state.event_service.config.cameras[0].notification_event_types.append("pet_elimination")
    app.state.event_service.light_ml_detector = StoryDetector(
        factory=_elimination_pet, sustained=True
    )
    corrected = _event(
        "evt-corrected",
        category=EventCategory.KNOWN_PET,
        summary="Detected known pet on camera cam1",
    )
    stored_corrected = await _run(app, repo, corrected)
    assert stored_corrected.metadata["corrected"] is True
    assert len(recorder.sent) == 2
    second = stored_corrected.metadata["pass2"]
    assert second["notified_digest"] == second["digest"]


async def test_reclassification_keeps_original_values_for_audit() -> None:
    app, repo, _recorder = _app_with(StoryDetector(factory=_standing_pet))
    event = _event(category=EventCategory.PET_ELIMINATION, summary="Pet elimination posture")
    stored = await _run(app, repo, event)
    assert stored.metadata["pass1_state"]["category"] == EventCategory.PET_ELIMINATION.value
    assert stored.metadata["corrected"] is True
    assert stored.category == EventCategory.KNOWN_PET
    assert (
        stored.metadata["pass2_correction"]["original"]["category"]
        == EventCategory.PET_ELIMINATION.value
    )
    history = stored.metadata["pass2_corrections"]
    assert isinstance(history, list) and len(history) == 1
    assert history[0]["original"] == stored.metadata["pass1_state"]


async def test_standing_pet_is_not_reclassified_as_elimination() -> None:
    app, repo, _recorder = _app_with(StoryDetector(factory=_standing_pet))
    event = _event(category=EventCategory.KNOWN_PET, summary="Detected known pet")
    stored = await _run(app, repo, event)
    assert stored.category == EventCategory.KNOWN_PET
    assert stored.metadata["sustained_elimination"] is False


async def test_empty_scene_is_skipped() -> None:
    app, repo, recorder = _app_with(EmptyDetector())
    empty = await _run(app, repo, _event("evt-empty"))
    assert empty.metadata["pass2"]["skip_reason"] == "empty_scene"
    assert recorder.sent == []


async def test_saved_clip_and_analysis_window_share_one_resolved_window() -> None:
    class BufferedRecorder(Recorder):
        def __init__(self) -> None:
            super().__init__()
            self.samples = [
                type(
                    "Sample",
                    (),
                    {"at": ANCHOR + timedelta(seconds=second), "data": b"\xff\xd8f\xff\xd9"},
                )()
                for second in (-2, 0, 6, 7, 8)
            ]

        def window_samples(
            self,
            camera_id: str,
            anchor: datetime,
            *,
            activity: Any = (),
            max_samples: int | None = None,
        ) -> list[Any]:
            return list(self.samples)

    app, repo, _recorder = _app_with(StoryDetector())
    buffered = BufferedRecorder()
    app.state.continuous_recorder = buffered

    class Candidate:
        camera_id = "cam1"
        at = ANCHOR
        frame = b"\xff\xd8f\xff\xd9"
        candidate_id = "cand-1"
        motion_score = 0.5
        provider = "local"

    await app.state.on_local_candidate(Candidate())

    expected_activity = [ANCHOR + timedelta(seconds=second) for second in (-2, 0, 6, 7, 8)]
    expected_end = resolve_window(ANCHOR, expected_activity, WindowPolicy()).end
    assert buffered.clip_calls
    assert buffered.clip_calls[0] == expected_activity
    stored = await repo.find(camera_id="cam1")
    exercised = [event for event in stored if event.metadata.get("window")]
    assert exercised
    assert datetime.fromisoformat(exercised[-1].metadata["window"]["end"]) == expected_end


def test_scene_ids_merge_adjacent_event_windows() -> None:
    base = datetime(1970, 1, 1, 0, 16, 40, tzinfo=UTC)
    first = scene_id_for("cam1", base, window_seconds=120.0)
    adjacent = scene_id_for("cam1", base + timedelta(seconds=30), window_seconds=120.0)
    later = scene_id_for("cam1", base + timedelta(seconds=300), window_seconds=120.0)
    assert first == adjacent
    assert later != first


def test_clip_frame_extractor_splits_jpeg_stream(tmp_path: Path) -> None:
    payload = b"\xff\xd8a\xff\xd9\xff\xd8b\xff\xd9"
    assert split_jpeg_stream(payload) == [b"\xff\xd8a\xff\xd9", b"\xff\xd8b\xff\xd9"]
    extractor = ClipFrameExtractor(ffmpeg_path="definitely-not-ffmpeg")
    assert extractor.extract(tmp_path / "missing.mp4") == []


def test_evenly_spaced_times_and_candidate_gate() -> None:
    times = evenly_spaced_times(ANCHOR, ANCHOR + timedelta(seconds=10), 5)
    assert len(times) == 5
    assert times[0] == ANCHOR and times[-1] == ANCHOR + timedelta(seconds=10)
    assert story_is_candidate([], category="unknown_visitor") == (False, "empty_scene")
    assert story_is_candidate(
        [FrameObservation(ANCHOR, "p", "person", 0.9, (0.0, 0.0, 1.0, 1.0))],
        category="false_positive",
    ) == (False, "false_positive")


def test_decide_correction_requires_sustained_posture() -> None:
    standing = [
        FrameObservation(
            ANCHOR + timedelta(seconds=index),
            "Mochi",
            "dog",
            0.8,
            (0.2 + 0.05 * min(index, 2), 0.45, 0.45 + 0.05 * min(index, 2), 0.8),
            posture="standing",
        )
        for index in range(4)
    ]
    tracks = build_tracks(standing)
    actions = build_timeline(tracks, anchor=ANCHOR, window_end=ANCHOR + timedelta(seconds=30))
    assert (
        decide_correction(
            "known_pet",
            standing,
            tracks,
            actions,
            posture_min_frames=3,
            sustained_elimination=False,
        )
        is None
    )
    # Sanity: the pure helpers compose into a non-empty summary.
    assert summarize_story(actions, tracks)
    assert isinstance(actions, tuple)
    assert isinstance(actions[0], StoryAction)


async def test_buffer_probe_extends_analysis_window_to_the_cap() -> None:
    """The first pass probes the max side so adaptive extension is reachable."""
    app, repo, _recorder = _app_with(StoryDetector())
    recorder = BoundedBufferRecorder(
        [ANCHOR + timedelta(seconds=second) for second in range(-30, 31, 5)]
    )
    app.state.continuous_recorder = recorder

    stored = await _run(app, repo, _event_without_frames("evt-extend"))

    window = stored.metadata["window"]
    assert window is not None
    assert round(window["extended_after"], 1) == 25.0
    assert round(window["extended_before"], 1) == 25.0
    assert datetime.fromisoformat(window["end"]) == ANCHOR + timedelta(seconds=30)
    assert datetime.fromisoformat(window["start"]) == ANCHOR - timedelta(seconds=30)
    # The probe asked the recorder for the full max-side window, not ±5 s.
    assert recorder.requested
    assert recorder.requested[0] == (
        ANCHOR - timedelta(seconds=30),
        ANCHOR + timedelta(seconds=30),
    )
    assert stored.metadata["pass2"]["analyzed"] is True


async def test_story_marks_partial_when_window_is_clamped_to_media() -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    event = _event("evt-clamped", frame_count=10)
    await repo.save(event)
    frames = list(event.metadata["clip_frame_samples"])
    timed = [
        TimedFrame(at=ANCHOR + timedelta(seconds=0.9 * index), data=b"f") for index in range(10)
    ]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        frames,
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=10)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=4)).isoformat(),
        },
        media_bounds=MediaBounds(ANCHOR, ANCHOR + timedelta(seconds=8)),
    )

    assert enriched is not None
    story = enriched.metadata["story"]
    assert story["partial"] is True
    assert story["partial_reason"] == "clamped_to_media"
    assert story["window"]["start"] == ANCHOR.isoformat()
    assert story["window"]["end"] == (ANCHOR + timedelta(seconds=4)).isoformat()


async def test_story_marks_partial_when_analysis_window_is_a_media_subset() -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    event = _event("evt-subset", frame_count=5)
    await repo.save(event)
    frames = list(event.metadata["clip_frame_samples"])
    timed = [TimedFrame(at=ANCHOR + timedelta(seconds=index), data=b"f") for index in range(5)]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        frames,
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=2)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=2)).isoformat(),
        },
        media_bounds=MediaBounds(ANCHOR - timedelta(seconds=5), ANCHOR + timedelta(seconds=5)),
    )

    assert enriched is not None
    story = enriched.metadata["story"]
    assert story["partial"] is True
    assert story["partial_reason"] == "analysis_window_subset"


async def test_provider_story_window_covers_probed_clip_and_stays_inside_media(
    tmp_path: Path,
) -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    media_file = tmp_path / "provider.mp4"
    media_file.write_bytes(b"fake-mp4")
    app.state.media_dir = tmp_path
    app.state.clip_duration_probe = lambda _path: 8.45
    event = CameraEvent(
        id="evt-provider-probed",
        camera_id="cam1",
        timestamp=ANCHOR,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Provider motion",
        media_uri="/media/events/provider.mp4",
        metadata={
            "clip_started_at": ANCHOR.isoformat(),
            "clip_duration_seconds": 8.45,
            "clip_source": "provider",
        },
    )
    times = [ANCHOR + timedelta(seconds=8.45 * index / 9) for index in range(10)]
    event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in times]
    event.metadata["clip_frame_times"] = [moment.isoformat() for moment in times]

    stored = await _run(app, repo, event)

    media_end = ANCHOR + timedelta(seconds=8.45)
    window = stored.metadata["window"]
    assert window["end"] == media_end.isoformat()
    for action in stored.metadata["story"]["timeline"]:
        assert datetime.fromisoformat(action["at"]) <= media_end
    assert stored.metadata["story"]["partial"] is False


async def test_local_candidate_clip_and_analysis_share_one_extended_window(
    tmp_path: Path,
) -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    recorder = BoundedBufferRecorder(
        [ANCHOR + timedelta(seconds=second) for second in range(-30, 31, 5)]
    )
    clip_file = tmp_path / "buffered.mp4"
    clip_file.write_bytes(b"clip-bytes")
    recorder.clip_path = clip_file
    app.state.continuous_recorder = recorder

    class Candidate:
        camera_id = "cam1"
        at = ANCHOR
        frame = b"\xff\xd8f\xff\xd9"
        candidate_id = "cand-extended"
        motion_score = 0.5
        provider = "local"

    await app.state.on_local_candidate(Candidate())

    assert recorder.clip_calls
    clip_activity = recorder.clip_calls[0]
    assert ANCHOR + timedelta(seconds=30) in clip_activity
    assert recorder.clip_durations[0] == 60.0

    stored = await repo.find(camera_id="cam1")
    exercised = [event for event in stored if event.metadata.get("window")]
    assert exercised
    window = exercised[-1].metadata["window"]
    # The stored clip span and the analysed span are derived from one window.
    assert exercised[-1].metadata["clip_started_at"] == window["start"]
    assert exercised[-1].metadata["clip_duration_seconds"] == 60.0
    assert datetime.fromisoformat(window["end"]) == ANCHOR + timedelta(seconds=30)
    assert round(window["extended_after"], 1) == 25.0


async def test_local_candidate_persists_probed_clip_window(tmp_path: Path) -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    clip_window = TimeWindow(start=ANCHOR, end=ANCHOR + timedelta(seconds=10))
    clip_file = tmp_path / "buffered.mp4"
    clip_file.write_bytes(b"fake-mp4")

    class InfoRecorder(Recorder):
        def has_buffer(self, camera_id: str) -> bool:
            return True

        def window_samples(
            self,
            camera_id: str,
            anchor: datetime,
            *,
            activity: Any = (),
            max_samples: int | None = None,
        ) -> list[Any]:
            return [
                _Sample(ANCHOR + timedelta(seconds=index), b"\xff\xd8f\xff\xd9")
                for index in range(11)
            ]

        def clip_window_info(
            self,
            camera_id: str,
            anchor: datetime,
            *,
            duration: float | None = None,
            activity: Any = (),
            wait_for_post: bool = True,
        ) -> ClipWindowInfo:
            return ClipWindowInfo(path=clip_file, window=clip_window)

    app.state.continuous_recorder = InfoRecorder()
    app.state.clip_duration_probe = lambda _path: 10.0

    class Candidate:
        camera_id = "cam1"
        at = ANCHOR
        frame = b"\xff\xd8f\xff\xd9"
        candidate_id = "cand-probed"
        motion_score = 0.5
        provider = "local"

    await app.state.on_local_candidate(Candidate())

    stored = await repo.find(camera_id="cam1")
    exercised = [event for event in stored if isinstance(event.metadata.get("story_window"), dict)]
    assert exercised
    metadata = exercised[-1].metadata
    assert metadata["clip_started_at"] == ANCHOR.isoformat()
    assert metadata["clip_duration_seconds"] == 10.0
    assert metadata["story_window"]["duration_seconds"] == 10.0


async def test_pass2_digest_reflects_final_reclassification() -> None:
    class ResidentMatcher:
        def annotate_event(
            self, event: Any, frame_bytes: Any = None, *, evidence: Any = None
        ) -> None:
            event.resident_id = "resident-1"

    app, repo, _recorder = _app_with(StoryDetector())
    app.state.event_service.entity_matcher = ResidentMatcher()

    stored = await _run(app, repo, _event("evt-reclassified"))

    assert stored.category == EventCategory.VERIFIED_RESIDENT
    pass2 = stored.metadata["pass2"]
    assert "category" in pass2["changes"]
    expected = fingerprint(
        stored.category,
        stored.threat_level,
        stored.summary,
        stored.metadata["story"]["summary"],
    )
    assert pass2["digest"] == expected


async def test_legacy_backendless_pass_does_not_write_clip_enrichment() -> None:
    class ByteCueDetector:
        posture_min_frames = 3

        def analyze_clip_frames(self, frames: list[bytes], **_kwargs: Any) -> ClipAnalysisResult:
            return ClipAnalysisResult(
                frames_analyzed=len(frames),
                tracked_entities=["person"],
                traversed_zones=["lawn"],
                sustained_elimination=False,
                best_confidence=0.9,
                telemetry={"frames_analyzed": len(frames)},
                backend="unavailable",
            )

    app, repo, _recorder = _app_with(ByteCueDetector())
    stored = await _run(app, repo, _event("evt-byte-cue"))

    assert stored.metadata["pass2"]["skip_reason"] == "onnx_unavailable"
    assert "clip_enrichment" not in stored.metadata
    assert "trajectory" not in stored.metadata


def test_candidate_gate_applies_the_confidence_threshold() -> None:
    low_confidence = [
        FrameObservation(ANCHOR, "noise", "person", 0.1, (0.0, 0.0, 0.1, 0.1)),
    ]
    assert story_is_candidate(
        low_confidence,
        category="unknown_visitor",
        min_detections=1,
        min_confidence=0.35,
    ) == (False, "below_candidate_threshold")
    strong = [
        FrameObservation(ANCHOR, "person", "person", 0.9, (0.0, 0.0, 0.1, 0.1)),
    ]
    assert story_is_candidate(
        strong,
        category="unknown_visitor",
        min_detections=1,
        min_confidence=0.35,
    ) == (True, None)


async def test_provider_clip_window_is_clamped_and_marked_when_it_exceeds_source() -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    event = CameraEvent(
        id="evt-provider-clip",
        camera_id="cam1",
        timestamp=ANCHOR,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Provider motion",
        metadata={
            "clip_started_at": (ANCHOR - timedelta(seconds=5)).isoformat(),
            "clip_duration_seconds": 10.0,
            "clip_source": "provider",
        },
    )
    times = [ANCHOR + timedelta(seconds=offset) for offset in range(-4, 9)]
    event.metadata["clip_frame_samples"] = [b"\xff\xd8f\xff\xd9" for _ in times]
    event.metadata["clip_frame_times"] = [moment.isoformat() for moment in times]

    stored = await _run(app, repo, event)

    window = stored.metadata["window"]
    assert datetime.fromisoformat(window["end"]) == ANCHOR + timedelta(seconds=5)
    assert window["capped_by_source"] is True
    assert stored.metadata["pass2"]["frames_source"] == "event"


async def test_false_positive_with_sustained_track_is_corrected_with_provenance() -> None:
    """TR-10 (AC4): sustained multi-frame evidence repairs an ignored row."""
    app, repo, recorder = _app_with(StoryDetector())
    stored = await _run(
        app,
        repo,
        _event(
            "evt-fp-corrected",
            category=EventCategory.FALSE_POSITIVE,
            summary="False positive",
            frame_count=4,
        ),
    )

    assert stored.category == EventCategory.UNKNOWN_VISITOR
    assert stored.metadata["corrected"] is True
    correction = stored.metadata["pass2_correction"]
    assert correction["original"]["category"] == EventCategory.FALSE_POSITIVE.value
    assert correction["provenance"]["backend"] == "onnx"
    assert correction["provenance"]["frames"] == 4
    assert stored.metadata["ignored_review"]["outcome"] == "corrected"
    assert recorder.sent == [], "a corrected ignored row keeps its Pass 1 silence"


async def test_false_positive_without_evidence_is_retained_and_marked_reviewed() -> None:
    """TR-11 (AC4): an empty scene keeps the row hidden and records the review."""
    app, repo, recorder = _app_with(EmptyDetector())
    event = _event(
        "evt-fp-retained",
        category=EventCategory.FALSE_POSITIVE,
        summary="False positive",
    )

    stored = await _run(app, repo, event)

    assert stored.category == EventCategory.FALSE_POSITIVE
    assert await repo.get_by_id(event.id) is not None
    assert stored.metadata["ignored_review"]["outcome"] == "retained"
    assert stored.metadata["pass2"]["skip_reason"] == "empty_scene"
    assert recorder.sent == []


class _PetBoxDetector:
    posture_min_frames = 3

    def analyze_timed_frames(self, frames: list[TimedFrame], **_kwargs: Any) -> ClipAnalysisResult:
        observations = [
            FrameObservation(
                at=frame.at,
                entity="dog",
                label="dog",
                confidence=0.95,
                bbox=(0.1, 0.1, 0.4, 0.7),
            )
            for frame in frames
        ]
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=["dog"],
            traversed_zones=[],
            sustained_elimination=False,
            best_confidence=0.95,
            telemetry={"frames_analyzed": len(frames)},
            observations=observations,
            backend="onnx",
        )

    def analyze_clip_frames(self, frames: list[bytes], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=["dog"],
            traversed_zones=[],
            sustained_elimination=False,
            best_confidence=0.95,
            telemetry={"frames_analyzed": len(frames)},
        )


class _RecordingMatcher:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def annotate_event(
        self,
        event: Any,
        *,
        frame_bytes: bytes,
        evidence: list[Any] | None = None,
    ) -> None:
        self.calls.append(
            {
                "frame_bytes": frame_bytes,
                "evidence": evidence,
                "bounding_boxes": list(event.metrics.bounding_boxes) if event.metrics else [],
            }
        )
        event.metadata["match_explanation"] = [
            {
                "status": "matched",
                "source": "photo",
                "threshold": 0.85,
                "score": 0.96,
                "entity_id": "mochi",
                "entity_name": "Mochi",
                "reference_photo": "mochi-ref.jpg",
            }
        ]


async def test_clamped_window_with_explicit_frames_survives() -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    event = _event("evt-clamped-survives", frame_count=3)
    await repo.save(event)
    frames = list(event.metadata["clip_frame_samples"])[:3]
    timed = [
        TimedFrame(at=ANCHOR - timedelta(seconds=2), data=b"f0"),
        TimedFrame(at=ANCHOR + timedelta(seconds=1), data=b"f1"),
        TimedFrame(at=ANCHOR + timedelta(seconds=9), data=b"f2"),
    ]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        frames,
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=10)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=4)).isoformat(),
        },
        frames_source="event",
        media_bounds=MediaBounds(ANCHOR, ANCHOR + timedelta(seconds=8)),
    )

    assert enriched is not None
    assert enriched.metadata["pass2"]["analyzed"] is True
    assert enriched.metadata["pass2"]["frames"] > 0
    assert enriched.metadata["pass2"]["skip_reason"] is None
    assert enriched.metadata["story"]["partial_reason"] == "clamped_to_media"


async def test_genuinely_out_of_media_frame_rejected() -> None:
    app, repo, _recorder = _app_with(StoryDetector())
    event = _event("evt-far-out", frame_count=2)
    await repo.save(event)
    frames = list(event.metadata["clip_frame_samples"])[:2]
    timed = [
        TimedFrame(at=ANCHOR + timedelta(seconds=1), data=b"in-bounds"),
        TimedFrame(at=ANCHOR + timedelta(hours=1), data=b"far-out"),
    ]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        frames,
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=10)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=10)).isoformat(),
        },
        frames_source="event",
        media_bounds=MediaBounds(ANCHOR, ANCHOR + timedelta(seconds=8)),
    )

    assert enriched is not None
    assert enriched.metadata["pass2"]["analyzed"] is True
    assert enriched.metadata["pass2"]["frames"] == 1
    assert enriched.metadata["pass2"]["skip_reason"] is None


async def test_clamped_window_story_observations_surface_pet_box_for_identity_match() -> None:
    app, repo, _recorder = _app_with(_PetBoxDetector())
    matcher = _RecordingMatcher()
    app.state.event_service.entity_matcher = matcher
    event = _event("evt-clamped-pet", frame_count=3)
    await repo.save(event)
    frames = list(event.metadata["clip_frame_samples"])[:3]
    timed = [
        TimedFrame(at=ANCHOR - timedelta(seconds=2), data=b"f0"),
        TimedFrame(at=ANCHOR + timedelta(seconds=1), data=b"f1"),
        TimedFrame(at=ANCHOR + timedelta(seconds=9), data=b"f2"),
    ]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        frames,
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=10)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=10)).isoformat(),
        },
        frames_source="event",
        media_bounds=MediaBounds(ANCHOR, ANCHOR + timedelta(seconds=8)),
    )

    assert enriched is not None
    assert enriched.metadata["pass2"]["analyzed"] is True
    assert enriched.metadata["pass2"]["frames"] > 0
    assert enriched.metadata["pass2"]["skip_reason"] is None
    assert any(box.label in ("dog", "cat", "pet") for box in enriched.metrics.bounding_boxes)
    assert enriched.metadata["match_explanation"][0]["status"] in (
        "matched",
        "candidate",
        "no_match",
    )
    assert "source" in enriched.metadata["match_explanation"][0]
    # AC2/AC3 mechanism evidence (review remediation): matcher ran on the
    # clamped-window story path, observed the surfaced pet box, and recorded a
    # match explanation with the required identity/score/threshold/reference
    # fields (deterministic crate-cam-like clamped clip + real enrich pipeline).
    assert matcher.calls
    observed_boxes = matcher.calls[-1]["bounding_boxes"]
    assert any(box.label in ("dog", "cat", "pet") for box in observed_boxes)
    explanation = enriched.metadata["match_explanation"][0]
    assert explanation["status"] == "matched"
    assert explanation["entity_id"] == "mochi"
    assert explanation["entity_name"] == "Mochi"
    assert explanation["score"] == 0.96
    assert explanation["source"] == "photo"
    assert explanation["threshold"] == 0.85
    assert explanation["reference_photo"] == "mochi-ref.jpg"


def _make_mochi_reference_jpeg() -> bytes:
    """Create a distinctive (non-flat) JPEG for deterministic photo matching."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (128, 128), (40, 40, 40))
    draw = ImageDraw.Draw(image)
    for index in range(0, 128, 8):
        color = (30 + index, 90 + (index % 60), 180 - (index % 80))
        draw.rectangle((index, 0, index + 4, 128), fill=color)
    draw.rectangle((20, 30, 108, 110), outline=(220, 180, 60), width=4)
    draw.ellipse((36, 44, 92, 96), fill=(160, 110, 70))
    buf = BytesIO()
    image.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


class _MochiFullFrameDetector:
    """Detector that returns a dog observation covering the full frame (for real photo match)."""

    posture_min_frames = 3

    def analyze_timed_frames(self, frames: list[TimedFrame], **_kwargs: Any) -> ClipAnalysisResult:
        observations = [
            FrameObservation(
                at=frame.at,
                entity="dog",
                label="dog",
                confidence=0.96,
                bbox=(0.0, 0.0, 1.0, 1.0),
            )
            for frame in frames
        ]
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=["dog"],
            traversed_zones=[],
            sustained_elimination=False,
            best_confidence=0.96,
            telemetry={"frames_analyzed": len(frames)},
            observations=observations,
            backend="onnx",
        )

    def analyze_clip_frames(self, frames: list[bytes], **_kwargs: Any) -> ClipAnalysisResult:
        return ClipAnalysisResult(
            frames_analyzed=len(frames),
            tracked_entities=["dog"],
            traversed_zones=[],
            sustained_elimination=False,
            best_confidence=0.96,
            telemetry={"frames_analyzed": len(frames)},
        )


async def test_clamped_window_real_matcher_identifies_mochi_end_to_end(tmp_path: Path) -> None:
    """AC3 mechanism evidence (review remediation): clamped-window crate-cam-like
    clip flows through the real enrich_event_from_media pipeline with a real
    EntityCatalogMatcher + PhotoReferenceMatcher and produces a matched/candidate
    Mochi match_explanation (score/source/threshold/exact reference photo)."""
    from lookout.adapters.entity_matcher import EntityCatalogMatcher
    from lookout.adapters.photo_recognition import PhotoRecognitionAdapter
    from lookout.config.schema import PetConfig

    # Real reference photo on disk (resolved by the real photo matcher).
    media_root = tmp_path
    ref_dir = media_root / "entities" / "mochi"
    ref_dir.mkdir(parents=True)
    ref_bytes = _make_mochi_reference_jpeg()
    (ref_dir / "mochi-ref.jpg").write_bytes(ref_bytes)

    photo_matcher = PhotoRecognitionAdapter(media_root, min_similarity=0.85)
    entity_matcher = EntityCatalogMatcher(
        pets=[
            PetConfig(
                id="mochi",
                name="Mochi",
                species="dog",
                enrolled_photos=["mochi-ref.jpg"],
            )
        ],
        photo_matcher=photo_matcher,
    )

    app, repo, _recorder = _app_with(_MochiFullFrameDetector())
    app.state.event_service.entity_matcher = entity_matcher

    # Frame bytes are the same distinctive image so the real photo matcher
    # scores the bbox crop against the enrolled Mochi reference.
    frame_bytes = ref_bytes
    event = _event("evt-clamped-mochi-real", frame_count=3)
    event.metadata["clip_frame_samples"] = [frame_bytes, frame_bytes, frame_bytes]
    await repo.save(event)

    # Clamped-window crate-cam shape: explicit timed frames overshoot the saved
    # media bounds (would have been dropped before the fix) but are within the
    # clamp-skew limit, so they must be clamped and analyzed.
    timed = [
        TimedFrame(at=ANCHOR - timedelta(seconds=2), data=frame_bytes),
        TimedFrame(at=ANCHOR + timedelta(seconds=1), data=frame_bytes),
        TimedFrame(at=ANCHOR + timedelta(seconds=9), data=frame_bytes),
    ]

    enriched = await app.state.event_service.enrich_event_from_media(
        event.id,
        [frame_bytes, frame_bytes, frame_bytes],
        timed_frames=timed,
        window={
            "start": (ANCHOR - timedelta(seconds=10)).isoformat(),
            "end": (ANCHOR + timedelta(seconds=10)).isoformat(),
        },
        frames_source="event",
        media_bounds=MediaBounds(ANCHOR, ANCHOR + timedelta(seconds=8)),
    )

    assert enriched is not None
    # AC1 mechanism: clamped window still produces a Pass 2 story.
    assert enriched.metadata["pass2"]["analyzed"] is True
    assert enriched.metadata["pass2"]["frames"] > 0
    assert enriched.metadata["pass2"]["skip_reason"] is None

    # AC2 mechanism: pet box surfaced for identity matching.
    assert enriched.metrics is not None
    assert any(box.label in ("dog", "cat", "pet") for box in enriched.metrics.bounding_boxes)

    # AC3 mechanism: real matcher/photo reference yields a Mochi match
    # explanation through the normal enrich pipeline (no manual enrich shortcut).
    identity_match = enriched.metadata.get("identity_match")
    assert isinstance(identity_match, dict)
    assert identity_match["status"] in ("matched", "candidate")
    boxes = identity_match.get("boxes", [])
    mochi = next((b for b in boxes if b.get("entity_id") == "mochi"), None)
    assert mochi is not None
    assert mochi["status"] in ("matched", "candidate")
    assert mochi["entity_id"] == "mochi"
    assert mochi["entity_name"] == "Mochi"
    assert isinstance(mochi["score"], float) and mochi["score"] >= 0.85
    assert mochi["source"] == "reference_photo"
    assert mochi["threshold"] == 0.85
    assert mochi["reference"] == "/media/entities/mochi/mochi-ref.jpg"


def _vehicle_track_observations(frames: list[TimedFrame]) -> list[FrameObservation]:
    return [
        FrameObservation(
            at=frame.at,
            entity="vehicle-1",
            label="car",
            confidence=0.9,
            bbox=(0.5, 0.2, 0.9, 0.7),
        )
        for frame in frames[:3]
    ]


def _person_track_observations(frames: list[TimedFrame]) -> list[FrameObservation]:
    return [
        FrameObservation(
            at=frame.at,
            entity="person-1",
            label="person",
            confidence=0.85,
            bbox=(0.1, 0.1, 0.3, 0.8),
        )
        for frame in frames[:3]
    ]


def _ring_motion_event(
    event_id: str,
    *,
    category: EventCategory,
    summary: str,
) -> CameraEvent:
    event = _event(
        event_id,
        category=category,
        summary=summary,
        frame_count=3,
    )
    event.metadata.update(
        {
            "kind": "motion",
            "detection_type": "motion",
            "cv_properties": {"person_detected": None},
            "abstain_reason": "no_detections",
        }
    )
    if category == EventCategory.UNKNOWN_VISITOR:
        event.metadata["unverified"] = True
        event.metadata["unverified_reason"] = "no_person_signal_no_detections"
    else:
        event.threat_level = ThreatLevel.INFO
    return event


# TR-10 / AC4 — unverified fallback repair gate and person precedence.
def test_decide_correction_repairs_unverified_fallback_and_keeps_person_precedence() -> None:
    anchor = datetime(2026, 1, 1, tzinfo=UTC)
    vehicle = [
        FrameObservation(
            anchor + timedelta(seconds=index), "vehicle-1", "car", 0.9, (0.5, 0.2, 0.9, 0.7)
        )
        for index in range(3)
    ]
    person = [
        FrameObservation(
            anchor + timedelta(seconds=index), "person-1", "person", 0.85, (0.1, 0.1, 0.3, 0.8)
        )
        for index in range(3)
    ]
    pet = [
        FrameObservation(
            anchor + timedelta(seconds=index), "pet-1", "dog", 0.8, (0.2, 0.4, 0.4, 0.7)
        )
        for index in range(3)
    ]

    def track(entity: str, label: str, observations: list[FrameObservation]) -> Track:
        return Track(
            entity=entity,
            label=label,
            first_at=observations[0].at,
            last_at=observations[-1].at,
            frame_count=len(observations),
            max_confidence=max(observation.confidence for observation in observations),
            zones=(),
            first_bbox=observations[0].bbox,
            last_bbox=observations[-1].bbox,
            observations=tuple(observations),
            track_id=f"t-{entity}",
        )

    correction = decide_correction(
        "unknown_visitor",
        vehicle,
        [track("vehicle-1", "car", vehicle)],
        [],
        posture_min_frames=3,
        sustained_elimination=False,
        unverified_fallback=True,
    )
    assert correction is not None
    assert correction.category == "vehicle"
    assert correction.reason == "sustained_object_detection"
    assert correction.provenance is not None
    assert correction.provenance["entity"] == "vehicle-1"

    plain = decide_correction(
        "unknown_visitor",
        vehicle,
        [track("vehicle-1", "car", vehicle)],
        [],
        posture_min_frames=3,
        sustained_elimination=False,
    )
    assert plain is None

    mixed = decide_correction(
        "unknown_visitor",
        person + pet + vehicle,
        [
            track("vehicle-1", "car", vehicle),
            track("pet-1", "dog", pet),
            track("person-1", "person", person),
        ],
        [],
        posture_min_frames=3,
        sustained_elimination=False,
        unverified_fallback=True,
    )
    assert mixed is not None
    assert mixed.category == "unknown_visitor"
    assert mixed.provenance is not None
    assert mixed.provenance["entity"] == "person-1"


# TR-11 / AC4/AC5 — Ring-motion vehicle track repairs default and aggressive rows.
@pytest.mark.asyncio
async def test_ring_motion_vehicle_track_corrects_default_and_aggressive_rows() -> None:
    detector = StoryDetector(factory=_vehicle_track_observations)

    app, repo, _recorder = _app_with(detector)
    assert app.state.config.cascade.fallback_category == EventCategory.ABSTAINED
    default_event = _ring_motion_event(
        "evt-ring-default",
        category=EventCategory.ABSTAINED,
        summary="Unclassified activity on camera cam1",
    )
    stored_default = await _run(app, repo, default_event)
    assert stored_default.category == EventCategory.VEHICLE
    assert stored_default.metadata["corrected"] is True
    assert "unverified" not in (stored_default.summary or "").lower()
    assert "unknown person" not in (stored_default.summary or "").lower()
    correction_default = stored_default.metadata["pass2_correction"]
    assert correction_default["original"]["category"] == EventCategory.ABSTAINED.value
    assert correction_default["provenance"]["entity"] == "vehicle-1"
    assert correction_default["provenance"]["frames"] == 3
    history_default = stored_default.metadata["pass2_corrections"]
    assert isinstance(history_default, list) and len(history_default) == 1
    assert history_default[0] == correction_default

    aggressive_app, aggressive_repo, _recorder = _app_with(
        detector, fallback_category=EventCategory.UNKNOWN_VISITOR
    )
    assert aggressive_app.state.config.cascade.fallback_category == (EventCategory.UNKNOWN_VISITOR)
    aggressive_summary = "Unverified motion on camera cam1 (provider alert, no person detected)"
    aggressive_event = _ring_motion_event(
        "evt-ring-aggressive",
        category=EventCategory.UNKNOWN_VISITOR,
        summary=aggressive_summary,
    )
    stored_aggressive = await _run(aggressive_app, aggressive_repo, aggressive_event)
    assert stored_aggressive.category == EventCategory.VEHICLE
    assert stored_aggressive.metadata["corrected"] is True
    assert stored_aggressive.metadata.get("unverified") is None
    assert stored_aggressive.metadata.get("unverified_reason") is None
    assert stored_aggressive.metadata.get("abstain_reason") is None
    assert "unverified" not in (stored_aggressive.summary or "").lower()
    assert "unknown person" not in (stored_aggressive.summary or "").lower()
    correction_aggressive = stored_aggressive.metadata["pass2_correction"]
    assert correction_aggressive["original"]["category"] == EventCategory.UNKNOWN_VISITOR.value
    assert correction_aggressive["original"]["summary"] == aggressive_summary
    assert correction_aggressive["provenance"]["entity"] == "vehicle-1"
    assert stored_aggressive.metadata["pass1_state"]["category"] == (
        EventCategory.UNKNOWN_VISITOR.value
    )
    history_aggressive = stored_aggressive.metadata["pass2_corrections"]
    assert isinstance(history_aggressive, list) and len(history_aggressive) == 1
    assert history_aggressive[0] == correction_aggressive


# TR-12 / AC4/AC5 — no local detections never produce person copy.
@pytest.mark.asyncio
async def test_ring_motion_without_local_detections_stays_non_person() -> None:
    detector = EmptyDetector()

    app, repo, _recorder = _app_with(detector)
    default_event = _ring_motion_event(
        "evt-ring-empty-default",
        category=EventCategory.ABSTAINED,
        summary="Unclassified activity on camera cam1",
    )
    stored_default = await _run(app, repo, default_event)
    assert stored_default.category == EventCategory.ABSTAINED
    assert stored_default.metadata.get("unverified") is not True
    assert "unknown person" not in (stored_default.summary or "").lower()
    assert "detected unknown person" not in (stored_default.summary or "").lower()

    aggressive_app, aggressive_repo, _recorder = _app_with(
        detector, fallback_category=EventCategory.UNKNOWN_VISITOR
    )
    aggressive_summary = "Unverified motion on camera cam1 (provider alert, no person detected)"
    aggressive_event = _ring_motion_event(
        "evt-ring-empty-aggressive",
        category=EventCategory.UNKNOWN_VISITOR,
        summary=aggressive_summary,
    )
    stored_aggressive = await _run(aggressive_app, aggressive_repo, aggressive_event)
    assert stored_aggressive.category == EventCategory.UNKNOWN_VISITOR
    assert stored_aggressive.metadata.get("unverified") is True
    assert stored_aggressive.metadata.get("unverified_reason") == ("no_person_signal_no_detections")
    assert (stored_aggressive.summary or "").lower().startswith("unverified motion")
    assert "unknown person" not in (stored_aggressive.summary or "").lower()
    assert "detected unknown person" not in (stored_aggressive.summary or "").lower()


# TR-13 / AC4 — sustained person track keeps precedence and clears markers.
@pytest.mark.asyncio
async def test_unverified_fallback_person_track_keeps_person_precedence_and_clears_markers() -> (
    None
):
    detector = StoryDetector(factory=_person_track_observations)
    app, repo, _recorder = _app_with(detector, fallback_category=EventCategory.UNKNOWN_VISITOR)
    aggressive_summary = "Unverified motion on camera cam1 (provider alert, no person detected)"
    event = _ring_motion_event(
        "evt-ring-person",
        category=EventCategory.UNKNOWN_VISITOR,
        summary=aggressive_summary,
    )
    stored = await _run(app, repo, event)

    assert stored.category == EventCategory.UNKNOWN_VISITOR
    assert stored.metadata["corrected"] is True
    assert stored.metadata.get("unverified") is None
    assert stored.metadata.get("unverified_reason") is None
    assert stored.metadata.get("abstain_reason") is None
    assert stored.summary == "Person activity confirmed by sustained object detection"
    assert "unverified" not in (stored.summary or "").lower()
    assert "no person detected" not in (stored.summary or "").lower()
    correction = stored.metadata["pass2_correction"]
    assert correction["original"]["category"] == EventCategory.UNKNOWN_VISITOR.value
    assert correction["original"]["summary"] == aggressive_summary
    assert correction["provenance"]["entity"] == "person-1"
    assert stored.metadata["pass1_state"]["category"] == EventCategory.UNKNOWN_VISITOR.value
    assert stored.metadata["pass1_state"]["summary"] == aggressive_summary
    history = stored.metadata["pass2_corrections"]
    assert isinstance(history, list) and len(history) == 1
    assert history[0] == correction
