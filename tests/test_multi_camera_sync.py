"""TR-1…TR-9: synchronized multi-camera route and domain windows/skew."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    LookoutConfig,
    StorageConfig,
)
from lookout.domain.models import (
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.domain.recordings import (
    SegmentSpan,
    clock_skew_seconds,
    coverage_window,
    intersect_windows,
    union_window,
)

DAY = "2026-12-12"
BASE = datetime.fromisoformat(f"{DAY}T00:00:00").astimezone()


def _make_app(
    tmp_path: Path,
    *,
    cameras: list[CameraConfig] | None = None,
    enabled: bool = True,
    repository: Any = None,
) -> tuple[Any, Path]:
    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    cfg = LookoutConfig(
        storage=StorageConfig(
            base_path=str(media),
            database_path=str(tmp_path / "lookout.db"),
        ),
        continuous_recording=ContinuousRecordingConfig(enabled=enabled, segment_seconds=60),
    )
    cfg.cameras = cameras or [
        CameraConfig(
            id="front-door",
            name="Front door",
            stream_url="rtsp://x",
            continuous_recording=True,
        ),
        CameraConfig(
            id="backyard",
            name="Backyard",
            stream_url="rtsp://y",
            continuous_recording=True,
        ),
    ]
    app = create_app(config=cfg, repository=repository or InMemoryEventRepository())
    return app, media


def _seed(
    media: Path,
    camera: str,
    clock: str,
    *,
    skew: float = 0.0,
    newest: bool = False,
    size: int = 64,
) -> Path:
    """Write one minute-long segment whose filename owns the declared clock."""
    start = datetime.fromisoformat(f"{DAY}T{clock}").astimezone()
    path = media / "continuous" / camera / f"{DAY}_{clock.replace(':', '-')}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    closed = start.timestamp() + 60 - (0.0 if newest else skew)
    os.utime(path, (closed, closed))
    return path


def _sync(client: TestClient, cameras: list[str], date: str = DAY) -> Any:
    params: list[tuple[str, str]] = [("camera_id", camera) for camera in cameras]
    params.append(("date", date))
    return client.get("/api/recordings/sync", params=params)


def _span(
    start: datetime, end: datetime, mtime: float, *, in_progress: bool = False
) -> SegmentSpan:
    return SegmentSpan(
        camera_id="cam",
        path=f"continuous/cam/{start.isoformat()}.mp4",
        media_uri=f"/media/continuous/cam/{start.isoformat()}.mp4",
        start=start,
        end=end,
        duration=(end - start).total_seconds(),
        size=1,
        mtime=mtime,
        in_progress=in_progress,
    )


def _at(minutes: float) -> datetime:
    return BASE + timedelta(minutes=minutes)


def test_sync_route_returns_shared_windows_and_per_camera_coverage(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    for clock in ("10:00:00", "10:01:00", "10:02:00"):
        _seed(media, "front-door", clock, newest=clock == "10:02:00")
    for clock in ("10:00:00", "10:02:00", "10:03:00"):
        _seed(media, "backyard", clock, newest=clock == "10:03:00")

    body = _sync(TestClient(app), ["front-door", "backyard"]).json()
    cameras = {row["camera_id"]: row for row in body["cameras"]}

    assert body["range"]["start"].startswith(f"{DAY}T10:00:00")
    assert body["range"]["end"].startswith(f"{DAY}T10:04:00")
    assert body["overlap"]["start"] == body["range"]["start"]
    assert body["overlap"]["end"].startswith(f"{DAY}T10:03:00")
    assert body["initial_position"] == body["overlap"]["start"]

    front = cameras["front-door"]
    assert front["summary"]["segments"] == 3
    assert front["summary"]["recorded_seconds"] == 180.0
    assert [row["start"] for row in front["segments"]] == sorted(
        row["start"] for row in front["segments"]
    )
    assert all(
        row["media_uri"].startswith("/media/continuous/front-door/") for row in front["segments"]
    )
    assert front["coverage"]["gap_count"] == 0
    assert cameras["backyard"]["coverage"]["gap_count"] == 1


def test_sync_route_reports_gap_empty_and_unsupported_without_blocking(tmp_path: Path) -> None:
    cameras = [
        CameraConfig(id="front-door", name="Front door", stream_url="rtsp://x"),
        CameraConfig(id="silent", name="Silent", stream_url="rtsp://y"),
        CameraConfig(id="laneway", name="Laneway", stream_url="ring://1", provider="ring"),
    ]
    app, media = _make_app(tmp_path, cameras=cameras)
    _seed(media, "front-door", "10:00:00")
    _seed(media, "front-door", "10:01:00", newest=True)

    body = _sync(TestClient(app), ["front-door", "silent", "laneway"]).json()
    cameras_by_id = {row["camera_id"]: row for row in body["cameras"]}

    assert cameras_by_id["front-door"]["summary"]["segments"] == 2
    assert cameras_by_id["silent"]["state"] == "empty"
    assert cameras_by_id["silent"]["segments"] == []
    assert cameras_by_id["laneway"]["supported"] is False
    assert cameras_by_id["laneway"]["state"] == "unsupported"
    assert cameras_by_id["laneway"]["reason"]
    assert body["overlap"] is None


def test_sync_route_rejects_unknown_too_many_and_unsafe_cameras(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    _seed(media, "front-door", "10:00:00")
    client = TestClient(app)

    too_many = client.get(
        "/api/recordings/sync",
        params=[("camera_id", f"cam{i}") for i in range(5)] + [("date", DAY)],
    )
    unknown = client.get(
        "/api/recordings/sync",
        params=[("camera_id", "front-door"), ("camera_id", "nope"), ("date", DAY)],
    )
    unsafe = client.get(
        "/api/recordings/sync",
        params=[("camera_id", "front-door"), ("camera_id", "../etc"), ("date", DAY)],
    )
    bad_date = client.get(
        "/api/recordings/sync",
        params=[("camera_id", "front-door"), ("date", "12-12-2026")],
    )
    for response in (too_many, unknown, unsafe, bad_date):
        assert response.status_code == 400, response.text
        assert response.json()["detail"]

    deduped = client.get(
        "/api/recordings/sync",
        params=[
            ("camera_id", "front-door"),
            ("camera_id", "front-door"),
            ("date", DAY),
        ],
    )
    assert deduped.status_code == 200
    assert [row["camera_id"] for row in deduped.json()["cameras"]] == ["front-door"]


def test_sync_route_reports_measured_clock_skew_and_offsets(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    for clock in ("10:00:00", "10:01:00", "10:02:00"):
        _seed(media, "front-door", clock, skew=4.0, newest=clock == "10:02:00")
    for clock in ("10:00:30", "10:01:30", "10:02:30"):
        _seed(media, "backyard", clock, skew=0.0, newest=clock == "10:02:30")

    body = _sync(TestClient(app), ["front-door", "backyard"]).json()
    cameras = {row["camera_id"]: row for row in body["cameras"]}

    assert cameras["front-door"]["clock"]["skew_seconds"] == 4.0
    assert cameras["front-door"]["clock"]["skew_source"] == "measured"
    assert cameras["backyard"]["clock"]["skew_seconds"] == 0.0
    assert cameras["backyard"]["clock"]["skew_source"] == "measured"
    assert (
        cameras["front-door"]["segments"][0]["start"] != cameras["backyard"]["segments"][0]["start"]
    )


def test_clock_skew_is_none_when_only_the_newest_segment_exists(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    _seed(media, "front-door", "10:00:00", newest=True)

    body = _sync(TestClient(app), ["front-door"]).json()
    camera = body["cameras"][0]
    assert camera["clock"]["skew_seconds"] == 0.0
    assert camera["clock"]["skew_source"] == "unmeasured"

    only_newest = _span(_at(600), _at(601), _at(601).timestamp())
    assert clock_skew_seconds([only_newest]) is None


def test_clock_skew_ignores_outlier_and_naive_spans() -> None:
    outlier = _span(_at(600), _at(601), _at(601).timestamp() - 400.0)
    three = _span(_at(601), _at(602), _at(602).timestamp() - 3.0)
    five = _span(_at(602), _at(603), _at(603).timestamp() - 5.0)
    newest = _span(_at(603), _at(604), _at(604).timestamp())
    assert clock_skew_seconds([outlier, three, five, newest]) == 4.0

    naive_end = _at(601).replace(tzinfo=None)
    naive = _span(_at(600), _at(601), _at(601).timestamp())
    naive = SegmentSpan(
        camera_id=naive.camera_id,
        path=naive.path,
        media_uri=naive.media_uri,
        start=naive.start,
        end=naive_end,
        duration=60.0,
        size=1,
        mtime=naive.mtime,
    )
    still_four = _span(_at(601), _at(602), _at(602).timestamp() - 4.0)
    newest_two = _span(_at(602), _at(603), _at(603).timestamp())
    assert clock_skew_seconds([naive, still_four, newest_two]) == 4.0

    noise_a = _span(_at(600), _at(601), _at(601).timestamp() - 0.2)
    noise_b = _span(_at(601), _at(602), _at(602).timestamp() - 0.4)
    newest_three = _span(_at(602), _at(603), _at(603).timestamp())
    assert clock_skew_seconds([noise_a, noise_b, newest_three]) == 0.0


def test_synchronized_windows_prefer_overlap_then_union() -> None:
    first = (_at(0), _at(3))
    second = (_at(2), _at(5))

    assert coverage_window([]) is None
    assert union_window([first, second]) == (_at(0), _at(5))
    assert intersect_windows([first, second]) == (_at(2), _at(3))
    assert union_window([]) is None
    assert intersect_windows([]) is None
    assert intersect_windows([(_at(0), _at(1)), (_at(2), _at(3))]) is None


def test_sync_route_lists_covering_event_clips_when_no_continuous_media(
    tmp_path: Path,
) -> None:
    repository = InMemoryEventRepository()
    good = CameraEvent(
        id="evt-1",
        camera_id="laneway",
        timestamp=_at(30),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.INFO,
        summary="Motion at the laneway",
        media_uri="/media/laneway/evt-1.mp4",
        metrics=DetectionMetrics(duration_seconds=30.0),
    )
    no_media = CameraEvent(
        id="evt-2",
        camera_id="laneway",
        timestamp=_at(31),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.INFO,
        summary="No media",
        metrics=DetectionMetrics(duration_seconds=30.0),
    )
    zero_duration = CameraEvent(
        id="evt-3",
        camera_id="laneway",
        timestamp=_at(32),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.INFO,
        summary="Zero",
        media_uri="/media/laneway/evt-3.mp4",
        metrics=DetectionMetrics(duration_seconds=0.0),
    )
    purged = CameraEvent(
        id="evt-4",
        camera_id="laneway",
        timestamp=_at(33),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.INFO,
        summary="Purged",
        media_uri="/media/laneway/evt-4.mp4",
        metrics=DetectionMetrics(duration_seconds=30.0),
        metadata={"media_purged": True},
    )
    repository._events = {event.id: event for event in (good, no_media, zero_duration, purged)}
    cameras = [CameraConfig(id="laneway", name="Laneway", stream_url="ring://1", provider="ring")]
    app, _media = _make_app(tmp_path, cameras=cameras, repository=repository)

    body = _sync(TestClient(app), ["laneway"]).json()
    clips = body["cameras"][0]["events"]
    assert [clip["id"] for clip in clips] == ["evt-1"]
    assert clips[0]["duration_seconds"] == 30.0
    assert clips[0]["media_uri"] == "/media/laneway/evt-1.mp4"
    assert body["cameras"][0]["summary"]["event_clips"] == 1

    class _RaisingRepo:
        async def find(self, **_kwargs: Any) -> list[CameraEvent]:
            raise RuntimeError("boom")

    app.state.repository = _RaisingRepo()
    fallback = _sync(TestClient(app), ["laneway"])
    assert fallback.status_code == 200
    assert fallback.json()["cameras"][0]["events"] == []


def test_sync_route_never_leaks_host_paths(tmp_path: Path) -> None:
    app, media = _make_app(tmp_path)
    for clock in ("10:00:00", "10:01:00"):
        _seed(media, "front-door", clock, newest=clock == "10:01:00")
    body = _sync(TestClient(app), ["front-door"]).json()
    payload = json.dumps(body)

    assert str(tmp_path) not in payload
    assert "/home" not in payload
    for segment in body["cameras"][0]["segments"]:
        assert segment["media_uri"].startswith("/media/")
        assert not segment["path"].startswith("/")
        assert str(tmp_path) not in segment["path"]
