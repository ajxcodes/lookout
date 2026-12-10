"""End-to-end local candidate persistence: snapshot, AI event, clip, dedupe."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

from lookout.adapters.continuous_recorder import ContinuousRecorderService, LocalCandidate
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig
from lookout.domain.models import (
    BoundingBox,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
)
from lookout.domain.service import EventProcessingService
from lookout.media_paths import media_path_candidates


def _jpeg(seed: int = 40) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 36), (seed % 255, 40, 90)).save(buf, format="JPEG")
    return buf.getvalue()


def _config(
    tmp_path: Path,
    *,
    mode: str = "local",
    ai_enabled: bool = True,
    provider: str | None = None,
) -> LookoutConfig:
    stream_url = "ring://1" if provider == "ring" else "rtsp://camera.local/front"
    return LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "media")),
        continuous_recording={
            "motion_min_frames": 1,
            "candidate_cooldown_seconds": 0.0,
        },
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url=stream_url,
                provider=provider,
                native_provider=provider,
                detection_mode=mode,  # type: ignore[arg-type]
                detection_ai_enabled=ai_enabled,
            )
        ],
    )


class _FakeVision:
    def __init__(
        self,
        category: EventCategory = EventCategory.UNKNOWN_VISITOR,
        *,
        abstain_reason: str | None = None,
        boxes: list[BoundingBox] | None = None,
    ) -> None:
        self.category = category
        self.abstain_reason = abstain_reason
        self.boxes = list(boxes or [])
        self.calls: list[bytes] = []

    async def analyze_scene(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        self.calls.append(image_bytes)
        return (
            self.category,
            DetectionMetrics(confidence=0.9, bounding_boxes=list(self.boxes)),
            InferenceProvenance(
                provider="fake",
                model_name="fake-vision",
                latency_ms=1.0,
                confidence=0.9,
                abstain_reason=self.abstain_reason,
            ),
        )


def _build(
    tmp_path: Path,
    *,
    vision: _FakeVision | None = None,
    mode: str = "local",
    ai_enabled: bool = True,
    provider: str | None = None,
    clip: Any = b"fake-mp4",
) -> tuple[Any, InMemoryEventRepository, ContinuousRecorderService, _FakeVision]:
    cfg = _config(tmp_path, mode=mode, ai_enabled=ai_enabled, provider=provider)
    repo = InMemoryEventRepository()
    vision = vision or _FakeVision()
    service = EventProcessingService(repository=repo, vision_inference=vision)
    app = create_app(config=cfg, repository=repo, event_service=service)
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path / "media"),
    )
    app.state.continuous_recorder = recorder
    recorder.on_local_candidate = app.state.on_local_candidate

    async def _clip_recorder(_camera_id: str, _duration: float) -> Any:
        return clip

    app.state.local_clip_recorder = _clip_recorder
    return app, repo, recorder, vision


def _media_exists(uri: str, tmp_path: Path) -> bool:
    return any(path.is_file() for path in media_path_candidates(uri, tmp_path / "media"))


async def test_local_candidate_persists_snapshot_clip_and_ai_event(tmp_path: Path) -> None:
    app, repo, _recorder, vision = _build(tmp_path)
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-1",
        at=now,
        frame=_jpeg(),
        motion_score=0.4,
    )

    await app.state.on_local_candidate(candidate)

    events = await repo.find(camera_id="cam1")
    assert len(events) == 1
    event = events[0]
    assert vision.calls, "the fake vision provider must classify the frame"
    assert event.category == EventCategory.UNKNOWN_VISITOR
    assert event.snapshot_uri is not None and event.snapshot_uri.startswith(
        "/media/snapshots/events/"
    )
    assert event.media_uri is not None and event.media_uri.startswith("/media/events/")
    assert _media_exists(event.snapshot_uri, tmp_path)
    assert _media_exists(event.media_uri, tmp_path)


async def test_local_candidate_without_ai_skips_vision_provider(tmp_path: Path) -> None:
    app, repo, recorder, vision = _build(tmp_path, ai_enabled=False)
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-1",
        at=now,
        frame=_jpeg(),
        motion_score=0.4,
    )

    await app.state.on_local_candidate(candidate)

    events = await repo.find(camera_id="cam1")
    assert len(events) == 1
    event = events[0]
    assert vision.calls == [], "AI-disabled cameras must not call the vision provider"
    assert event.metadata["abstain_reason"] == "ai_disabled_for_camera"
    assert recorder.status()["cam1"]["local_detection"]["ai_skipped"] == 1


async def test_local_clip_moves_buffered_file_without_orphan(tmp_path: Path) -> None:
    buffered = tmp_path / "media" / "events" / "cam1_buffered_20261210_000000_000000.mp4"
    buffered.parent.mkdir(parents=True, exist_ok=True)
    buffered.write_bytes(b"buffered-mp4")
    app, repo, _recorder, _vision = _build(tmp_path, clip=buffered)
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-1",
        at=now,
        frame=_jpeg(),
        motion_score=0.4,
    )

    await app.state.on_local_candidate(candidate)

    events = await repo.find(camera_id="cam1")
    assert len(events) == 1
    media_uri = events[0].media_uri
    assert media_uri is not None
    dest = tmp_path / "media" / "events" / Path(media_uri).name
    assert dest.is_file(), "the referenced local clip must exist"
    assert not buffered.exists(), "the buffered source clip must be moved, not copied"
    assert [path.name for path in dest.parent.iterdir()] == [dest.name]


async def test_provider_event_adopts_recent_local_candidate(tmp_path: Path) -> None:
    app, repo, _recorder, _vision = _build(tmp_path, provider="wyze")
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-1",
        at=now,
        frame=_jpeg(),
        motion_score=0.4,
    )
    await app.state.on_local_candidate(candidate)

    await app.state.ingest_native_event(
        "cam1",
        {
            "metadata": {
                "kind": "motion",
                "timestamp": now.isoformat(),
                "provider": "wyze",
                "event_id": "native-2",
            }
        },
    )

    events = await repo.find(camera_id="cam1")
    assert len(events) == 1
    assert events[0].id == "local-1"


async def test_doorbell_camera_local_motion_falls_back_without_ding(tmp_path: Path) -> None:
    app, repo, _recorder, _vision = _build(tmp_path, provider="ring")
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-1",
        at=now,
        frame=_jpeg(),
        motion_score=0.4,
        provider="ring",
    )

    await app.state.on_local_candidate(candidate)

    events = await repo.find(camera_id="cam1")
    assert len(events) == 1
    event = events[0]
    assert event.metadata["kind"] == "local_motion"
    assert "ding" not in event.metadata
    assert "ding" not in (event.summary or "").lower()


async def test_two_local_candidates_in_one_window_do_not_overwrite(tmp_path: Path) -> None:
    app, repo, recorder, _vision = _build(tmp_path)
    candidates: list[LocalCandidate] = []

    async def on_candidate(candidate: LocalCandidate) -> None:
        candidates.append(candidate)
        await app.state.on_local_candidate(candidate)

    recorder.on_local_candidate = on_candidate
    for seed in (10, 200, 200, 10):
        recorder.ingest_frame("cam1", _jpeg(seed), at=datetime.now(UTC))

    for _ in range(100):
        if len(candidates) >= 2 and len(await repo.find(camera_id="cam1")) >= 2:
            break
        await asyncio.sleep(0.02)

    assert len(candidates) >= 2
    assert candidates[0].candidate_id != candidates[1].candidate_id
    events = await repo.find(camera_id="cam1")
    assert len(events) >= 2
    assert {events[0].id, events[1].id} >= {
        candidates[0].candidate_id,
        candidates[1].candidate_id,
    }


class _BroadcastCapture:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def broadcast_event(self, event: Any) -> None:
        self.events.append(event)


async def test_no_detection_local_candidate_is_not_persisted(tmp_path: Path) -> None:
    """TR-8 (AC2): a no-evidence abstention leaves no row, snapshot or clip."""
    vision = _FakeVision(EventCategory.ABSTAINED, abstain_reason="no_detections")
    app, repo, recorder, _ = _build(tmp_path, vision=vision)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-nodetect",
        at=datetime.now(UTC),
        frame=_jpeg(),
        motion_score=0.4,
    )

    await app.state.on_local_candidate(candidate)

    assert await repo.find(camera_id="cam1") == []
    snapshots = tmp_path / "media" / "snapshots" / "events"
    assert not snapshots.exists() or not list(snapshots.iterdir())
    events_dir = tmp_path / "media" / "events"
    assert not events_dir.exists() or not list(events_dir.iterdir())
    detection = recorder.status()["cam1"]["local_detection"]
    assert detection["ai_runs"] == 1
    assert detection["ai_classified"] == 0
    assert vision.calls, "classification must run before the drop decision"


async def test_no_detection_local_candidate_does_not_broadcast(tmp_path: Path) -> None:
    """TR-9 (AC2): a dropped candidate is silent; an accepted one still broadcasts."""
    drop_root = tmp_path / "drop"
    drop_root.mkdir()
    vision = _FakeVision(EventCategory.ABSTAINED, abstain_reason="no_detections")
    app, repo, _recorder, _ = _build(drop_root, vision=vision)
    broadcasts = _BroadcastCapture()
    clip_ready: list[Any] = []
    app.state.broadcast_hub = broadcasts

    async def capture_clip_ready(event: Any) -> None:
        clip_ready.append(event)

    app.state.on_clip_ready = capture_clip_ready

    await app.state.on_local_candidate(
        LocalCandidate(
            camera_id="cam1",
            candidate_id="local-nodetect",
            at=datetime.now(UTC),
            frame=_jpeg(),
            motion_score=0.4,
        )
    )

    assert await repo.find(camera_id="cam1") == []
    assert broadcasts.events == []
    assert clip_ready == []

    accept_root = tmp_path / "accept"
    accept_root.mkdir()
    accepted, accepted_repo, _recorder, _ = _build(accept_root)
    accepted_broadcasts = _BroadcastCapture()
    accepted.state.broadcast_hub = accepted_broadcasts
    accepted_clip_ready: list[Any] = []

    async def capture_accepted_clip_ready(event: Any) -> None:
        accepted_clip_ready.append(event)

    accepted.state.on_clip_ready = capture_accepted_clip_ready

    await accepted.state.on_local_candidate(
        LocalCandidate(
            camera_id="cam1",
            candidate_id="local-1",
            at=datetime.now(UTC),
            frame=_jpeg(),
            motion_score=0.4,
        )
    )

    assert len(await accepted_repo.find(camera_id="cam1")) == 1
    assert len(accepted_broadcasts.events) == 1
    assert len(accepted_clip_ready) == 1
