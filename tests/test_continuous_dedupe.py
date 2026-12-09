"""End-to-end cross-source dedupe for buffered local candidates."""

from __future__ import annotations

from datetime import UTC, datetime

from lookout.adapters.continuous_recorder import LocalCandidate
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig


def _config() -> LookoutConfig:
    return LookoutConfig(cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://x")])


async def test_local_candidate_skips_when_provider_event_in_window() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    now = datetime.now(UTC)
    await app.state.event_service.ingest_raw_event(
        "cam1",
        {
            "metadata": {
                "timestamp": now.isoformat(),
                "provider": "wyze",
                "event_id": "native-1",
            }
        },
    )
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-abc",
        at=now,
        frame=b"",
        motion_score=0.5,
    )
    await app.state.on_local_candidate(candidate)
    assert len(await repo.find(camera_id="cam1")) == 1


async def test_provider_event_adopts_recent_local_event_id() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    now = datetime.now(UTC)
    candidate = LocalCandidate(
        camera_id="cam1",
        candidate_id="local-abc",
        at=now,
        frame=b"",
        motion_score=0.5,
    )
    await app.state.on_local_candidate(candidate)
    local_id = candidate.candidate_id
    saved = await repo.get_by_id(local_id)
    assert saved is not None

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
    saved = await repo.get_by_id(local_id)
    assert saved is not None
    assert saved.id == local_id
    assert len(await repo.find(camera_id="cam1")) == 1
