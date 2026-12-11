"""End-to-end cross-source dedupe for buffered local candidates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from lookout.adapters.continuous_recorder import LocalCandidate
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig

_DEDUPE_WINDOW_SECONDS = 60.0


def _config() -> LookoutConfig:
    return LookoutConfig(cameras=[CameraConfig(id="cam1", name="Cam", stream_url="rtsp://x")])


class _RecorderStub:
    """Minimal recorder double that records suppression accounting."""

    def __init__(self) -> None:
        self.suppressed: list[tuple[str, str | None]] = []

    def note_candidate_suppressed(self, camera_id: str, reason: str | None = None) -> None:
        self.suppressed.append((camera_id, reason))


def _candidate(at: datetime, candidate_id: str = "local-abc") -> LocalCandidate:
    return LocalCandidate(
        camera_id="cam1",
        candidate_id=candidate_id,
        at=at,
        frame=b"",
        motion_score=0.5,
    )


async def test_local_candidate_skips_when_provider_event_in_window() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    recorder = _RecorderStub()
    app.state.continuous_recorder = recorder
    now = datetime.now(UTC)
    provider_event = await app.state.event_service.ingest_raw_event(
        "cam1",
        {
            "metadata": {
                "timestamp": now.isoformat(),
                "provider": "wyze",
                "event_id": "native-1",
            }
        },
    )
    await app.state.on_local_candidate(_candidate(now))

    rows = await repo.find(camera_id="cam1")
    assert len(await repo.find(camera_id="cam1")) == 1
    assert rows[0].id == provider_event.id
    assert await repo.get_by_id("local-abc") is None
    assert recorder.suppressed == [("cam1", "provider_event_in_window")]


async def test_local_candidate_outside_dedupe_window_is_not_suppressed() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    recorder = _RecorderStub()
    app.state.continuous_recorder = recorder
    now = datetime.now(UTC)
    earlier = now - timedelta(seconds=_DEDUPE_WINDOW_SECONDS * 2)
    await app.state.event_service.ingest_raw_event(
        "cam1",
        {
            "metadata": {
                "timestamp": earlier.isoformat(),
                "provider": "wyze",
                "event_id": "native-1",
            }
        },
    )
    await app.state.on_local_candidate(_candidate(now))

    rows = await repo.find(camera_id="cam1")
    assert len(rows) == 2
    assert await repo.get_by_id("local-abc") is not None
    assert recorder.suppressed == []


async def test_provider_event_adopts_recent_local_event_id() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    now = datetime.now(UTC)
    candidate = _candidate(now)
    await app.state.on_local_candidate(candidate)
    local_id = candidate.candidate_id
    saved = await repo.get_by_id(local_id)
    assert saved is not None

    returned = await app.state.ingest_native_event(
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
    assert returned.id == local_id
    assert returned.native_event_id == "native-2"
    assert saved.id == local_id
    assert len(await repo.find(camera_id="cam1")) == 1


async def test_provider_event_outside_dedupe_window_does_not_adopt() -> None:
    repo = InMemoryEventRepository()
    app = create_app(config=_config(), repository=repo)
    now = datetime.now(UTC)
    candidate = _candidate(now)
    await app.state.on_local_candidate(candidate)
    local_id = candidate.candidate_id
    assert await repo.get_by_id(local_id) is not None

    later = now + timedelta(seconds=_DEDUPE_WINDOW_SECONDS * 2)
    returned = await app.state.ingest_native_event(
        "cam1",
        {
            "metadata": {
                "kind": "motion",
                "timestamp": later.isoformat(),
                "provider": "wyze",
                "event_id": "native-2",
            }
        },
    )

    assert returned.id != local_id
    assert await repo.get_by_id(local_id) is not None
    assert len(await repo.find(camera_id="cam1")) == 2
