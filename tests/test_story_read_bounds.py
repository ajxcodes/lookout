"""TR-3..TR-9: stored stories are clamped to actual media bounds on read."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.adapters.web.media_bounds import CachedDurationProbe
from lookout.adapters.web.serialization import serialize_event_for_read
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.domain.frame_window import MediaBounds
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.story_bounds import clamp_story_to_media

ANCHOR = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
WINDOW_START = ANCHOR - timedelta(seconds=5)
WINDOW_END = ANCHOR + timedelta(seconds=5)
MEDIA_END = WINDOW_START + timedelta(seconds=8.45)


def _old_story() -> dict[str, Any]:
    """The live pre-0.10.2 shape: a 10.0 s window over an 8.45 s MP4."""
    return {
        "window": {
            "start": WINDOW_START.isoformat(),
            "end": WINDOW_END.isoformat(),
            "duration_seconds": 10.0,
        },
        "timeline": [
            {"at": (ANCHOR + timedelta(seconds=4)).isoformat(), "action": "leaves"},
            {"at": (ANCHOR + timedelta(seconds=1)).isoformat(), "action": "pauses"},
        ],
        "tracks": [
            {
                "entity": "person",
                "first_at": WINDOW_START.isoformat(),
                "last_at": WINDOW_END.isoformat(),
            }
        ],
        "partial": False,
        "partial_reason": None,
    }


def _old_event(story: dict[str, Any], *, clip_duration: float = 10.0) -> CameraEvent:
    return CameraEvent(
        id="old-251",
        camera_id="cam1",
        timestamp=ANCHOR,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="stored pre-0.10.2 story",
        media_uri="/media/events/old.mp4",
        metadata={
            "clip_started_at": WINDOW_START.isoformat(),
            "clip_duration_seconds": clip_duration,
            "story": story,
        },
    )


def _write_clip(media_dir: Path) -> Path:
    clip = media_dir / "events" / "old.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"not-a-real-mp4")
    return clip


def test_stored_story_window_is_clamped_to_media_and_marked_partial() -> None:
    media_end = WINDOW_START + timedelta(seconds=8.45)
    projected = clamp_story_to_media(_old_story(), MediaBounds(WINDOW_START, media_end))

    assert projected["window"]["end"] == (WINDOW_START + timedelta(seconds=8.45)).isoformat()
    assert projected["partial"] is True
    assert projected["partial_reason"] == "clamped_to_media"
    for item in projected["timeline"]:
        assert datetime.fromisoformat(item["at"]) <= media_end
    for track in projected["tracks"]:
        assert datetime.fromisoformat(track["last_at"]) <= media_end


def test_story_shorter_than_media_is_not_expanded_and_invents_no_actions() -> None:
    story: dict[str, Any] = {
        "window": {
            "start": WINDOW_START.isoformat(),
            "end": (WINDOW_START + timedelta(seconds=4)).isoformat(),
            "duration_seconds": 4.0,
        },
        "timeline": [
            {"at": WINDOW_START.isoformat(), "action": "enters"},
            {"at": (WINDOW_START + timedelta(seconds=2)).isoformat(), "action": "pauses"},
        ],
        "tracks": [
            {
                "entity": "person",
                "first_at": WINDOW_START.isoformat(),
                "last_at": (WINDOW_START + timedelta(seconds=3)).isoformat(),
            }
        ],
        "partial": False,
        "partial_reason": None,
    }
    projected = clamp_story_to_media(
        story,
        MediaBounds(ANCHOR - timedelta(seconds=60), ANCHOR + timedelta(seconds=60)),
    )

    assert projected == story
    assert len(projected["timeline"]) == len(story["timeline"])
    assert projected["partial"] is False


async def test_old_story_serializes_within_actual_media_duration(tmp_path: Path) -> None:
    media_end = WINDOW_START + timedelta(seconds=8.45)
    _write_clip(tmp_path)

    payload = await serialize_event_for_read(
        _old_event(_old_story()),
        media_dir=tmp_path,
        duration_probe=lambda _path: 8.45,
    )

    assert all(
        datetime.fromisoformat(item["at"]) <= media_end for item in payload["story"]["timeline"]
    )
    assert datetime.fromisoformat(payload["story"]["window"]["end"]) <= media_end


async def test_read_serializer_clamps_without_rewriting_the_stored_story(
    tmp_path: Path,
) -> None:
    original_story = _old_story()
    event = _old_event(original_story)
    _write_clip(tmp_path)

    payload = await serialize_event_for_read(
        event,
        media_dir=tmp_path,
        duration_probe=lambda _path: 8.45,
    )

    assert event.metadata["story"] == original_story
    assert payload["metadata"]["story"] is payload["story"]
    assert payload["story"] is not event.metadata["story"]


def test_events_api_read_returns_clamped_story_and_leaves_row_untouched(
    tmp_path: Path,
) -> None:
    original_story = _old_story()
    repo = InMemoryEventRepository()
    asyncio.run(repo.save(_old_event(original_story)))
    _write_clip(tmp_path)
    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "lookout.db"),
        )
    )
    app = create_app(config=config, repository=repo)
    app.state.media_dir = tmp_path
    app.state.media_duration_probe = lambda _path: 8.45

    with TestClient(app) as client:
        response = client.get("/api/events/old-251")

    assert response.status_code == 200, response.text
    body = response.json()
    media_end = WINDOW_START + timedelta(seconds=8.45)
    assert body["story"]["window"]["end"] == media_end.isoformat()

    stored = asyncio.run(repo.get_by_id("old-251"))
    assert stored is not None
    assert stored.metadata["story"]["window"]["duration_seconds"] == 10.0
    assert stored.metadata["story"]["partial"] is False


async def test_missing_media_file_falls_back_to_stored_clip_extent(tmp_path: Path) -> None:
    extent_end = WINDOW_START + timedelta(seconds=6)
    event = _old_event(_old_story(), clip_duration=6.0)
    calls: list[Any] = []

    payload = await serialize_event_for_read(
        event,
        media_dir=tmp_path,
        duration_probe=lambda path: calls.append(path) or 8.45,
    )

    assert payload["story"]["window"]["end"] == extent_end.isoformat()
    assert calls == []


async def test_probe_cache_reuses_duration_for_the_same_file(tmp_path: Path) -> None:
    media_path = tmp_path / "clip.mp4"
    media_path.write_bytes(b"fake-mp4")
    calls: list[Path] = []

    def probe(path: Path) -> float:
        calls.append(path)
        return 8.45

    cached = CachedDurationProbe(probe)
    assert await cached(media_path) == 8.45
    assert await cached(media_path) == 8.45

    assert calls == [media_path]
