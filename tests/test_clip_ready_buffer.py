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
        self, event_id: str, frame_samples: list[bytes], audio_bytes: bytes | None = None
    ) -> None:
        self.calls.append(list(frame_samples))
        return None


class _BufferRecorder:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = frames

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
