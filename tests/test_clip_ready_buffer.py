"""The story pass consumes buffered pre/post frames when the clip supplies none."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


class _Detector:
    def __init__(self) -> None:
        self.calls: list[list[bytes]] = []
        self.notification = None

    def should_notify(self, *_args: Any, **_kwargs: Any) -> bool:
        return False

    async def enrich_event_from_media(
        self,
        event_id: str,
        frame_samples: list[bytes],
        audio_bytes: bytes | None = None,
        **kwargs: Any,
    ) -> None:
        self.calls.append(list(frame_samples))
        return None


class _BufferRecorder:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames

    def window_samples(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Any = (),
        max_samples: int | None = None,
    ) -> list[Any]:
        base = datetime.now(UTC)
        return [type("Sample", (), {"at": base, "data": frame})() for frame in self._frames]

    def window_frames(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Any = (),
        max_samples: int | None = None,
    ) -> list[bytes]:
        return list(self._frames)


async def test_clip_ready_uses_buffered_frames_when_samples_missing() -> None:
    cfg = LookoutConfig(cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://x")])
    repo = InMemoryEventRepository()
    detector = _Detector()
    app = create_app(config=cfg, repository=repo, event_service=detector)  # type: ignore[arg-type]
    frames = [b"f1", b"f2", b"f3", b"f4"]
    app.state.continuous_recorder = _BufferRecorder(frames)

    event = CameraEvent(
        id="evt-1",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="motion",
    )
    await repo.save(event)
    await app.state.on_clip_ready(event)

    assert detector.calls and len(detector.calls[0]) == 4


def _ai_disabled_both_mode_app() -> tuple[Any, InMemoryEventRepository, _Detector]:
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                detection_mode="both",
                detection_ai_enabled=False,
            )
        ]
    )
    repo = InMemoryEventRepository()
    detector = _Detector()
    app = create_app(config=cfg, repository=repo, event_service=detector)  # type: ignore[arg-type]
    app.state.continuous_recorder = _BufferRecorder([b"f1", b"f2"])
    return app, repo, detector


async def test_provider_event_enriches_when_local_ai_disabled() -> None:
    app, repo, detector = _ai_disabled_both_mode_app()
    event = CameraEvent(
        id="evt-provider",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="provider motion",
        metadata={"kind": "motion", "provider": "ring"},
    )
    await repo.save(event)
    await app.state.on_clip_ready(event)

    assert detector.calls, "provider cloud events must still be enriched"


async def test_local_candidate_skips_enrichment_when_local_ai_disabled() -> None:
    app, repo, detector = _ai_disabled_both_mode_app()
    event = CameraEvent(
        id="evt-local",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="local motion",
        metadata={"kind": "local_motion", "local_candidate": True},
    )
    await repo.save(event)
    await app.state.on_clip_ready(event)

    assert detector.calls == [], "local candidates must honour the AI toggle"
