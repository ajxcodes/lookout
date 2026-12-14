"""Tests for the native Wyze/Ring event poller."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lookout.adapters.native_event_poller import NativeEventPoller, PollEventsResult
from lookout.config.schema import CameraConfig, LookoutConfig

JPEG = b"\xff\xd8\xff\xe0" + b"poller-jpeg" * 64


class FakeFrameManager:
    def __init__(self) -> None:
        self.streams: dict[str, str] = {}
        self.frame_calls: list[str] = []

    async def frame(self, camera_id: str) -> bytes:
        self.frame_calls.append(camera_id)
        return JPEG


class FakeAdapter:
    def __init__(
        self,
        events: dict[str, list[dict[str, Any]]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.events = events or {}
        self.error = error
        self.since_calls: list[datetime | None] = []

    async def poll_events(
        self, camera_id: str, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        self.since_calls.append(since)
        if self.error is not None:
            raise self.error
        result = self.events.get(camera_id, [])
        if isinstance(result, list) and type(result) is not list:
            # Preserve list subclasses such as PollEventsResult (carries counters).
            return result
        return list(result)


def _config() -> LookoutConfig:
    return LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="ring:?camera_id=1&device_id=abc",
                native_provider="ring",
            ),
            CameraConfig(
                id="office",
                name="Office",
                stream_url="wyze://10.0.0.2?uid=u&enr=e&mac=m&model=x",
                native_provider="wyze",
            ),
            CameraConfig(id="rtsp", name="RTSP", stream_url="rtsp://example/cam"),
        ]
    )


def _events() -> list[dict[str, Any]]:
    return [
        {"event_id": "evt-1", "camera_id": "door", "timestamp": "2026-01-01T00:00:00+00:00"},
        {"event_id": "evt-2", "camera_id": "door", "timestamp": "2026-01-01T00:01:00+00:00"},
    ]


async def test_poller_ingests_each_event_once_and_dedupes(tmp_path: Path) -> None:
    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = FakeAdapter({"door": _events()})
    other = FakeAdapter()
    manager = FakeFrameManager()
    manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"
    ingested: list[tuple[str, dict[str, Any]]] = []
    broadcast: list[Any] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append((camera_id, payload))
        return {"id": f"event-{len(ingested)}", "camera_id": camera_id}

    async def on_event(event: Any) -> None:
        broadcast.append(event)

    poller = NativeEventPoller(
        config=cfg,
        wyze=other,
        ring=adapter,
        ingest=ingest,
        on_event=on_event,
        stream_manager=manager,
        interval=60.0,
    )

    await poller._tick()
    assert len(ingested) == 2
    assert len(broadcast) == 2
    assert ingested[0][0] == "door"
    assert ingested[0][1]["image"] == JPEG
    assert ingested[0][1]["metadata"]["event_id"] == "evt-1"
    assert manager.frame_calls == ["door", "door"]

    # Second tick returns the same events: nothing is re-ingested.
    await poller._tick()
    assert len(ingested) == 2


async def test_poller_survives_adapter_exception() -> None:
    adapter = FakeAdapter({"door": _events()})
    other = FakeAdapter()
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(camera_id)
        return {"id": "x"}

    poller = NativeEventPoller(config=_config(), wyze=other, ring=adapter, ingest=ingest)
    await poller._tick()
    assert len(ingested) == 2

    adapter.error = RuntimeError("ring history 500")
    await poller._tick()
    assert len(ingested) == 2


async def test_poller_ingests_metadata_when_snapshot_fails() -> None:
    class BrokenFrames(FakeFrameManager):
        async def frame(self, camera_id: str) -> bytes:
            raise RuntimeError("go2rtc frame empty")

    adapter = FakeAdapter({"door": _events()})
    other = FakeAdapter()
    manager = BrokenFrames()
    manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"
    ingested: list[dict[str, Any]] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload)
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=other,
        ring=adapter,
        ingest=ingest,
        stream_manager=manager,
    )

    await poller._tick()

    assert len(ingested) == 2
    assert "image" not in ingested[0]


async def test_poller_consecutive_failures_resets_after_success() -> None:
    """TR-15 (AC6): failures increment, a clean tick resets to zero."""
    adapter = FakeAdapter()
    other = FakeAdapter()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(config=_config(), wyze=other, ring=adapter, ingest=ingest)
    adapter.error = RuntimeError("ring history 500")
    await poller._tick()
    assert poller.consecutive_failures >= 1

    adapter.error = None
    await poller._tick()
    assert poller.consecutive_failures == 0
    assert poller.health["consecutive_failures"] == 0


async def test_poller_backs_off_and_stops_spamming_after_repeated_failures(
    caplog: Any,
) -> None:
    """TR-11: backoff limits rapid ticks to one call and one WARNING."""
    ring = FakeAdapter()
    ring.error = RuntimeError("ring history 500")
    wyze = FakeAdapter()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=wyze,
        ring=ring,
        ingest=ingest,
        failure_backoff_seconds=1,
    )
    with caplog.at_level("WARNING"):
        for _ in range(3):
            await poller._tick()

    assert len(ring.since_calls) == 1
    health = poller.status()["cameras"]["door"]
    assert health["next_retry_at"] > datetime.now(UTC)
    assert health["retry_after_seconds"] > 0
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "Native event poll failed" in record.getMessage()
    ]
    assert len(warnings) == 1


async def test_poller_error_is_redacted_and_actionable() -> None:
    """TR-12: credential material in adapter errors never reaches status."""
    ring = FakeAdapter()
    ring.error = RuntimeError("refresh_token=SECRET Bearer SECRET")
    wyze = FakeAdapter()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(config=_config(), wyze=wyze, ring=ring, ingest=ingest)
    await poller._tick()

    status = poller.status()
    for camera_id in ("door", "office"):
        last_error = status["cameras"][camera_id]["last_error"] or ""
        assert "SECRET" not in last_error


async def test_poller_start_uses_bounded_first_lookback_and_stops() -> None:
    adapter = FakeAdapter()
    other = FakeAdapter()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(), wyze=other, ring=adapter, ingest=ingest, interval=60.0
    )
    poller.start()
    await asyncio.sleep(0.05)
    await poller.stop()

    assert poller.running is False
    assert adapter.since_calls
    first_since = adapter.since_calls[0]
    assert first_since is not None
    now = datetime.now(UTC)
    assert timedelta(seconds=595) < now - first_since < timedelta(seconds=605)


async def test_poller_two_pass_records_10s_clip_and_invokes_on_clip_ready(
    tmp_path: Any,
) -> None:
    """TR-5: Verify poller records 10s background clip in Pass 2 and invokes on_clip_ready."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class ClipCapableAdapter(FakeAdapter):
        def __init__(self, events: dict[str, list[dict[str, Any]]]) -> None:
            super().__init__(events)
            self.record_calls: list[tuple[str, float]] = []

        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            self.record_calls.append((camera_id, duration_seconds))
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-clip-1",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    other = FakeAdapter()
    manager = FakeFrameManager()
    manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"

    pass1_events: list[dict[str, Any]] = []
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-clip-1",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": payload.get("snapshot_uri"),
        }

    async def on_event(evt: Any) -> None:
        pass1_events.append(dict(evt))

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=other,
        ring=adapter,
        ingest=ingest,
        on_event=on_event,
        on_clip_ready=on_clip_ready,
        stream_manager=manager,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert len(pass1_events) == 1
    assert pass1_events[0]["media_uri"] is None
    assert adapter.record_calls == [("door", 10.0)]
    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == "/media/events/door_evt-clip-1.mp4"
    saved_mp4 = Path(tmp_path) / "events" / "door_evt-clip-1.mp4"
    assert saved_mp4.is_file()
    assert saved_mp4.read_bytes() == mp4_bytes


async def test_poller_uses_event_scoped_clip_and_persists_snapshot_fallback(
    tmp_path: Any,
) -> None:
    """TR-30: the poller prefers record_event_clip and stores a .jpg as snapshot."""
    import json
    from pathlib import Path

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"poller-snapshot" * 32

    class EventScopedAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__(
                {
                    "door": [
                        {
                            "event_id": "evt-1",
                            "camera_id": "door",
                            "kind": "motion",
                            "timestamp": "2026-01-01T00:00:00+00:00",
                        }
                    ]
                }
            )
            self.event_calls: list[tuple[str, str, float]] = []

        async def record_event_clip(
            self, camera_id: str, event_id: str, duration_seconds: float = 10.0
        ) -> str:
            self.event_calls.append((camera_id, event_id, duration_seconds))
            clip_file = Path(tmp_path) / f"temp_{event_id}.jpg"
            clip_file.write_bytes(jpeg_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = EventScopedAdapter()
    manager = FakeFrameManager()
    manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"

    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "ring-evt-1",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
            "metadata": {"event_id": "evt-1", "provider": "ring"},
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_clip_ready=on_clip_ready,
        stream_manager=manager,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert adapter.event_calls == [("door", "evt-1", 10.0)]
    updated = clip_ready_events[0]
    assert updated["media_uri"] is None
    assert updated["snapshot_uri"] == "/media/events/door_evt-1.jpg"
    saved_jpg = Path(tmp_path) / "events" / "door_evt-1.jpg"
    assert saved_jpg.is_file()
    assert saved_jpg.read_bytes() == jpeg_bytes
    assert "://" not in json.dumps(updated["metadata"])


async def test_poller_persists_snapshots_to_media_and_updates_latest_camera_snapshot(
    tmp_path: Any,
) -> None:
    """TR-6: Verify _capture_image saves snapshot to event snapshots & updates camera snapshot."""
    from pathlib import Path

    snap_bytes = b"\xff\xd8\xff\xe0" + b"adapter-snap-bytes" * 32

    class SnapshotAdapter(FakeAdapter):
        async def capture_snapshot(self, camera_id: str) -> str:
            scratch = Path(tmp_path) / f"scratch_{camera_id}.jpg"
            scratch.write_bytes(snap_bytes)
            return str(scratch)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = SnapshotAdapter({"door": _events()[:1]})
    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=lambda cid, p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
        storage_base_path=tmp_path,
    )

    image, uri = await poller._capture_image("door", "ring", kind="ding")
    assert image == snap_bytes
    assert uri is not None
    assert uri.startswith("/media/events/door_ding_")
    assert uri.endswith(".jpg")

    event_snap_name = uri.rsplit("/", 1)[-1]
    event_snap_file = Path(tmp_path) / "snapshots" / "events" / event_snap_name
    assert event_snap_file.is_file()
    assert event_snap_file.read_bytes() == snap_bytes

    cam_snap_file = Path(tmp_path) / "snapshots" / "door.jpg"
    assert cam_snap_file.is_file()
    assert cam_snap_file.read_bytes() == snap_bytes


async def test_poller_preserves_event_timestamp_and_chronological_order() -> None:
    """TR-10: Verify EventProcessingService.ingest_raw_event preserves event timestamps."""
    from lookout.adapters.memory import InMemoryEventRepository
    from lookout.domain.service import EventProcessingService

    repo = InMemoryEventRepository()
    service = EventProcessingService(repository=repo)

    older_event = await service.ingest_raw_event(
        "door",
        {
            "image": JPEG,
            "metadata": {
                "event_id": "evt-old",
                "timestamp": "2026-03-10T10:00:00Z",
                "kind": "motion",
            },
        },
    )
    newer_event = await service.ingest_raw_event(
        "door",
        {
            "image": JPEG,
            "metadata": {
                "event_id": "evt-new",
                "timestamp": "2026-03-10T10:05:00+00:00",
                "kind": "ding",
            },
        },
    )

    assert older_event.timestamp == datetime(2026, 3, 10, 10, 0, 0, tzinfo=UTC)
    assert newer_event.timestamp == datetime(2026, 3, 10, 10, 5, 0, tzinfo=UTC)

    found = await repo.find(camera_id="door")
    assert [e.id for e in found] == [newer_event.id, older_event.id]


async def test_poller_metadata_fallback_when_snapshot_fails() -> None:
    """TR-10: Verify NativeEventPoller ingests metadata-only payloads when snapshot fails."""
    from datetime import UTC, datetime

    from lookout.adapters.native_event_poller import NativeEventPoller
    from lookout.config.schema import CameraConfig, LookoutConfig

    class FakeRingAdapter:
        async def poll_events(self, camera_id: str, since=None):
            return [
                {
                    "event_id": "e-ding",
                    "kind": "ding",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                {
                    "event_id": "e-motion",
                    "kind": "motion",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            ]

        async def capture_snapshot(self, camera_id: str):
            raise TimeoutError("snapshot timed out")

    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="front_door",
                name="Front Door",
                stream_url="ring:?camera_id=front_door",
                native_provider="ring",
                native_device_id="front_door",
            )
        ]
    )
    ingested: list[tuple[str, dict]] = []

    async def fake_ingest(cam_id: str, payload: dict) -> None:
        ingested.append((cam_id, payload))

    poller = NativeEventPoller(config=cfg, wyze=None, ring=FakeRingAdapter(), ingest=fake_ingest)
    await poller._tick()

    assert len(ingested) == 2
    assert ingested[0][1]["metadata"]["kind"] == "ding"
    assert "image" not in ingested[0][1]


async def test_stop_cancels_pending_clip_tasks() -> None:
    """TR-17: stop() cancels and clears every tracked background clip task."""
    blocker = asyncio.Event()

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=FakeAdapter(),
        ingest=lambda camera_id, payload: asyncio.sleep(0, result={"id": "x"}),
    )

    async def slow_clip(*_args: Any, **_kwargs: Any) -> None:
        await blocker.wait()

    poller._record_clip_background = slow_clip  # type: ignore[method-assign]
    poller._start_clip_task("door", "ring", {"id": "evt"})
    assert len(poller._clip_tasks) == 1

    await poller.stop()

    assert poller._clip_tasks == set()


async def test_health_last_poll_reports_failed_attempts() -> None:
    """TR-22: a failed poll updates the attempt timestamp without a success."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="ring:?camera_id=1&device_id=abc",
                native_provider="ring",
            )
        ]
    )
    adapter = FakeAdapter(error=RuntimeError("boom"))

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(config=cfg, wyze=FakeAdapter(), ring=adapter, ingest=ingest)
    await poller._tick()

    assert poller.health["last_poll"] is not None and poller.health["last_success"] is None


async def test_poller_dedupes_evm_and_legacy_ring_history_into_one_event() -> None:
    """TR-14: one ingest per ``event_id`` when EVM and legacy return the same id."""
    adapter = FakeAdapter(
        {
            "door": [
                {
                    "event_id": "987654",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                },
                {
                    "event_id": "987654",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                },
                {
                    "event_id": "555001",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:01:00+00:00",
                },
            ]
        }
    )
    ingested_ids: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested_ids.append(str(payload["metadata"].get("event_id")))
        return {"id": f"event-{len(ingested_ids)}"}

    poller = NativeEventPoller(config=_config(), wyze=FakeAdapter(), ring=adapter, ingest=ingest)

    await poller._tick()

    assert ingested_ids == ["987654", "555001"]


async def test_poller_uses_metadata_event_id_for_dedup() -> None:
    """TR-15: a push-shaped payload dedupes on ``metadata.event_id``."""
    adapter = FakeAdapter(
        {
            "door": [
                {
                    "metadata": {"event_id": "push-shape-1", "provider": "ring"},
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                },
                {
                    "metadata": {"event_id": "push-shape-1", "provider": "ring"},
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                },
            ]
        }
    )
    ingested: list[dict[str, Any]] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload)
        return {"id": "x"}

    poller = NativeEventPoller(config=_config(), wyze=FakeAdapter(), ring=adapter, ingest=ingest)

    await poller._tick()

    assert len(ingested) == 1


async def test_poller_ingests_delayed_ring_event_once_across_overlapping_lookbacks() -> None:
    """TR-10 (AC1/AC7): delayed Ring motion is ingested once across overlapping lookbacks."""

    class _LateRingAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.tick = 0

        async def poll_events(
            self, camera_id: str, since: datetime | None = None
        ) -> list[dict[str, Any]]:
            self.since_calls.append(since)
            self.tick += 1
            rows: list[dict[str, Any]] = []
            if self.tick >= 2:
                stamp = datetime.now(UTC) - timedelta(minutes=2)
                if since is None or stamp >= since:
                    rows.append(
                        {
                            "event_id": "late-motion",
                            "kind": "motion",
                            "timestamp": stamp.isoformat(),
                        }
                    )
            return rows

    adapter = _LateRingAdapter()
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload["metadata"]["event_id"])
        return {"id": "e"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()
    await poller._tick()
    await poller._tick()

    assert ingested == ["late-motion"]


async def test_poller_two_ticks_with_configured_lookback_pass_expected_since() -> None:
    """TR-11 (AC1/AC7): each tick passes a lookback-derived since timestamp."""
    lookback = 300.0
    adapter = FakeAdapter()
    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=lambda camera_id, payload: asyncio.sleep(0, result={"id": "x"}),
        lookback_seconds=lookback,
        record_clip=False,
    )

    before_first = datetime.now(UTC)
    await poller._tick()
    after_first = datetime.now(UTC)
    before_second = datetime.now(UTC)
    await poller._tick()
    after_second = datetime.now(UTC)

    assert len(adapter.since_calls) >= 2
    first_since = adapter.since_calls[0]
    second_since = adapter.since_calls[1]
    assert first_since is not None and second_since is not None
    assert abs((first_since - (before_first - timedelta(seconds=lookback))).total_seconds()) <= 2
    assert abs((first_since - (after_first - timedelta(seconds=lookback))).total_seconds()) <= 2
    assert abs((second_since - (before_second - timedelta(seconds=lookback))).total_seconds()) <= 2
    assert abs((second_since - (after_second - timedelta(seconds=lookback))).total_seconds()) <= 2


async def test_poller_skips_on_demand_without_snapshot_or_clip() -> None:
    """TR-12 (AC2/AC7): on_demand rows never trigger snapshot, ingest, or clip."""

    class _CaptureAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__({"door": [{"event_id": "live-1", "kind": "on_demand"}]})
            self.capture_calls: list[str] = []

        async def capture_snapshot(self, camera_id: str) -> str:
            self.capture_calls.append(camera_id)
            return ""

    adapter = _CaptureAdapter()
    manager = FakeFrameManager()
    ingested: list[dict[str, Any]] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload)
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        stream_manager=manager,
        record_clip=True,
    )

    await poller._tick()

    assert ingested == []
    assert manager.frame_calls == []
    assert adapter.capture_calls == []


async def test_poller_default_lookback_covers_wyze_p90_latency() -> None:
    """TR-13 (AC3): default lookback covers the measured Wyze p90 latency."""
    recent = datetime.now(UTC) - timedelta(seconds=28)
    wyze = FakeAdapter(
        {
            "office": [
                {
                    "event_id": "wyze-p90",
                    "kind": "motion",
                    "timestamp": recent.isoformat(),
                }
            ]
        }
    )
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload["metadata"]["event_id"])
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=wyze,
        ring=FakeAdapter(),
        ingest=ingest,
        record_clip=False,
    )

    assert poller.lookback_seconds >= timedelta(seconds=600).total_seconds()
    await poller._tick()
    assert "wyze-p90" in ingested


async def test_poller_reports_per_camera_counters() -> None:
    """TR-14 (AC6): poller status exposes per-camera event counters."""
    adapter = FakeAdapter(
        {
            "door": [
                {"event_id": "e1", "kind": "motion", "timestamp": "2026-01-01T00:00:00+00:00"},
                {"event_id": "e2", "kind": "on_demand", "timestamp": "2026-01-01T00:00:01+00:00"},
                {"event_id": "e3", "kind": "live_view", "timestamp": "2026-01-01T00:00:02+00:00"},
            ]
        }
    )
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload["metadata"]["event_id"])
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()

    assert (
        poller.status()["cameras"]["door"]["fetched"] == 3
        and poller.status()["cameras"]["door"]["ingested"] == 1
    )


async def test_poller_counts_deduped_and_dropped_rows() -> None:
    """TR-15 (AC6/AC7): poller counts deduped and dropped rows."""
    adapter = FakeAdapter(
        {
            "door": [
                {"event_id": "dup-1", "kind": "motion", "timestamp": "2026-01-01T00:00:00+00:00"},
                {"event_id": "dup-1", "kind": "motion", "timestamp": "2026-01-01T00:00:00+00:00"},
                "not-a-dict",
            ]
        }
    )
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload["metadata"]["event_id"])
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()

    status = poller.status()
    assert status["cameras"]["door"]["deduped"] == 1 and status["cameras"]["door"]["dropped"] == 1


async def test_poller_counts_evm_only_events_with_fetched_count() -> None:
    """EVM-only poll results must update fetched/ingested counters coherently."""
    adapter = FakeAdapter(
        {
            "door": PollEventsResult(
                [
                    {
                        "event_id": "evm-1",
                        "kind": "motion",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                    }
                ],
                fetched_count=1,
                filtered_count=0,
            )
        }
    )
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append(payload["metadata"]["event_id"])
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()

    status = poller.status()["cameras"]["door"]
    assert ingested == ["evm-1"]
    assert status["fetched"] == 1
    assert status["ingested"] == 1
    assert status["filtered"] == 0
    assert status["deduped"] == 0
    assert status["dropped"] == 0


async def test_tick_drains_events_concurrently_with_polling() -> None:
    """A one-slot queue must not drop a tick's events while cameras are polled."""
    adapter = FakeAdapter(
        {
            "door": [
                {
                    "event_id": f"evt-{index}",
                    "kind": "motion",
                    "timestamp": f"2026-01-01T00:00:{index:02d}+00:00",
                }
                for index in range(5)
            ]
        }
    )
    ingested: list[str] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0)  # a real ingest always yields to the loop
        ingested.append(payload["metadata"]["event_id"])
        return {"id": payload["metadata"]["event_id"]}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
        event_queue_size=1,
        event_workers=1,
    )

    await poller._tick()

    assert len(ingested) == 5
    assert poller.status()["cameras"]["door"]["dropped"] == 0


async def test_tick_rolls_back_dedup_when_queue_put_times_out() -> None:
    """A timed-out enqueue is retryable: the dedup key is rolled back and counted."""
    adapter = FakeAdapter(
        {
            "door": [
                {
                    "event_id": f"evt-{index}",
                    "kind": "motion",
                    "timestamp": f"2026-01-01T00:00:{index:02d}+00:00",
                }
                for index in range(1, 4)
            ]
        }
    )
    release = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        return {"id": payload["metadata"]["event_id"]}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
        event_queue_size=1,
        event_workers=1,
        event_put_timeout=0.05,
    )

    tick = asyncio.create_task(poller._tick())
    await asyncio.sleep(0.2)

    assert poller.status()["cameras"]["door"]["dropped"] == 1
    assert ("ring", "evt-1") in poller._seen
    assert ("ring", "evt-2") in poller._seen
    assert ("ring", "evt-3") not in poller._seen

    release.set()
    await asyncio.wait_for(tick, 2)


async def test_poller_tracks_last_fetched_and_last_ingested_per_camera() -> None:
    """TR-5: per-camera fetch/ingest timestamps survive stale-only polls."""
    ring = FakeAdapter(
        {
            "door": [
                {
                    "event_id": "evt-1",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )

    class _StaleOnlyAdapter(FakeAdapter):
        async def poll_events(
            self, camera_id: str, since: datetime | None = None
        ) -> PollEventsResult:
            self.since_calls.append(since)
            return PollEventsResult([], fetched_count=1, filtered_stale_count=1)

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=_StaleOnlyAdapter(),
        ring=ring,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()

    cameras = poller.status()["cameras"]
    assert cameras["door"]["last_fetched_at"] is not None
    assert cameras["door"]["last_ingested_at"] is not None
    assert cameras["office"]["last_fetched_at"] is not None
    assert cameras["office"]["last_ingested_at"] is None


async def test_poller_splits_filtered_stale_and_kind_counts() -> None:
    """TR-6: adapter rejects and live-session rows land in the split counters."""
    adapter = FakeAdapter(
        {
            "door": PollEventsResult(
                [{"event_id": "live-1", "kind": "live_view"}],
                fetched_count=1,
                filtered_stale_count=2,
                filtered_kind_count=1,
            )
        }
    )

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "x"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        record_clip=False,
    )

    await poller._tick()

    status = poller.status()["cameras"]["door"]
    assert status["filtered_stale"] == 2
    assert status["filtered_kind"] == 2
    assert status["filtered"] == 4

    legacy = PollEventsResult([], filtered_count=3)
    assert legacy.filtered_kind_count == 3
    assert legacy.filtered_count == 3


async def test_ingest_raw_event_populates_native_identity() -> None:
    """TR-3: ingestion derives provider/id from native metadata and uses a UUID5 fallback."""
    from uuid import NAMESPACE_URL, uuid5

    from lookout.adapters.memory import InMemoryEventRepository
    from lookout.domain.service import EventProcessingService

    repo = InMemoryEventRepository()
    service = EventProcessingService(repository=repo)

    identified = await service.ingest_raw_event(
        "door",
        {
            "metadata": {
                "event_id": "evt-1",
                "timestamp": "2026-01-01T00:00:00+00:00",
                "kind": "motion",
                "metadata": {"provider": "Ring"},
            }
        },
    )
    assert identified.native_provider == "ring"
    assert identified.native_event_id == "evt-1"

    fallback = await service.ingest_raw_event(
        "door",
        {
            "metadata": {
                "provider": "wyze",
                "timestamp": "2026-01-01T00:00:00+00:00",
                "kind": "motion",
            }
        },
    )
    assert fallback.native_provider == "wyze"
    assert fallback.native_event_id == str(
        uuid5(NAMESPACE_URL, "wyze:2026-01-01T00:00:00+00:00:motion")
    )

    generic = await service.ingest_raw_event("door", {})
    assert generic.native_provider is None
    assert generic.native_event_id is None


async def test_event_snapshot_filename_is_stable_per_native_event(tmp_path: Any) -> None:
    """TR-6: a native id yields one stable snapshot path; the no-id path stays timestamped."""
    from pathlib import Path

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    manager = FakeFrameManager()
    manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"
    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=FakeAdapter(),
        ingest=lambda cid, p: asyncio.sleep(0),  # type: ignore[arg-type,return-value]
        stream_manager=manager,
        storage_base_path=tmp_path,
    )

    first = poller._persist_snapshot_bytes("door", "motion", JPEG, native_event_id="evt-1")
    second = poller._persist_snapshot_bytes("door", "motion", JPEG, native_event_id="evt-1")

    assert first is not None
    assert first == second
    assert first.startswith("/media/events/door_motion_")
    assert len(list((Path(tmp_path) / "snapshots" / "events").glob("door_motion_*.jpg"))) == 1

    image, uri = await poller._capture_image("door", "ring", kind="ding")
    assert image == JPEG
    assert uri is not None
    assert uri.rsplit("/", 1)[-1].startswith("door_ding_")
    assert uri.endswith(".jpg")


async def test_replay_after_restart_is_idempotent(tmp_path: Any) -> None:
    """TR-7: a fresh poller replaying the lookback keeps one row, one asset, and one file."""
    import sqlite3
    from pathlib import Path

    from lookout.adapters.sqlite.repository import SqliteEventRepository
    from lookout.domain.service import EventProcessingService

    db_file = Path(tmp_path) / "lookout.db"
    timestamp = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()

    def make_adapter() -> FakeAdapter:
        return FakeAdapter(
            {
                "door": [
                    {
                        "event_id": "evt-177",
                        "camera_id": "door",
                        "kind": "motion",
                        "timestamp": timestamp,
                        "metadata": {"provider": "ring"},
                    }
                ]
            }
        )

    async def run_once() -> int:
        cfg = _config()
        cfg.storage.base_path = str(tmp_path)
        manager = FakeFrameManager()
        manager.streams["door"] = "ring:?camera_id=1&device_id=abc&snapshot"
        repo = SqliteEventRepository(db_path=db_file)
        service = EventProcessingService(repository=repo)
        poller = NativeEventPoller(
            config=cfg,
            wyze=FakeAdapter(),
            ring=make_adapter(),
            ingest=service.ingest_raw_event,
            stream_manager=manager,
            record_clip=False,
            storage_base_path=tmp_path,
        )
        await poller._tick()
        count = await repo.count()
        repo.manager.close()
        return count

    assert await run_once() == 1
    assert len(list((Path(tmp_path) / "snapshots" / "events").glob("*.jpg"))) == 1

    assert await run_once() == 1
    assert len(list((Path(tmp_path) / "snapshots" / "events").glob("*.jpg"))) == 1

    conn = sqlite3.connect(db_file)
    try:
        assets = conn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
    finally:
        conn.close()
    assert assets == 1


async def test_local_only_camera_is_not_polled() -> None:
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="ring:?camera_id=1&device_id=abc",
                native_provider="ring",
                detection_mode="local",
            )
        ]
    )
    adapter = FakeAdapter({"door": _events()})
    ingested: list[tuple[str, dict[str, Any]]] = []

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ingested.append((camera_id, payload))
        return {"id": "x"}

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        interval=60.0,
    )

    assert poller._native_cameras() == []
    await poller._tick()
    assert adapter.since_calls == []
    assert ingested == []


async def test_poller_attaches_clip_window_and_frame_metadata(tmp_path: Any) -> None:
    """TR-17: the poller attaches the recorded window and sampled frames."""
    from pathlib import Path

    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"clip" * 64)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-frames",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    clip_ready: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "evt-frames", "camera_id": camera_id}

    async def on_clip_ready(evt: Any) -> None:
        clip_ready.append(evt)
        clip_done.set()

    extractor_calls: list[tuple[str, int]] = []

    def extractor(path: str, count: int) -> list[bytes]:
        extractor_calls.append((path, count))
        return [b"\xff\xd8frame-%d\xff\xd9" % index for index in range(count)]

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        clip_frame_extractor=extractor,
        story_frames_per_clip=12,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert extractor_calls and extractor_calls[0][1] == 12
    updated = clip_ready[0]
    assert updated["clip_started_at"]
    assert updated["clip_duration_seconds"] == 10.0
    assert updated["clip_source"] == "provider"
    assert updated["clip_media_uri"] == "/media/events/door_evt-frames.mp4"
    assert len(updated["clip_frame_samples"]) == 12
    assert len(updated["clip_frame_times"]) == 12


async def test_poller_uses_probed_clip_duration_for_window_and_frame_times(tmp_path: Any) -> None:
    started = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clip = Path(tmp_path) / "provider.mp4"
    clip.write_bytes(b"fake-mp4")

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "evt-probed"}

    poller = NativeEventPoller(
        config=_config(),
        wyze=None,
        ring=None,
        ingest=ingest,
        clip_duration_probe=lambda _path: 8.45,
        clip_frame_extractor=lambda _path, count: [b"\xff\xd8f\xff\xd9"] * count,
        story_frames_per_clip=4,
    )
    event: dict[str, Any] = {"id": "evt-probed", "timestamp": started.isoformat()}

    poller._attach_clip_context(
        event,
        started_at=started,
        duration=10.0,
        media_uri="/media/events/provider.mp4",
        clip_path=clip,
        suffix=".mp4",
    )

    assert event["clip_duration_seconds"] == 8.45
    times = [datetime.fromisoformat(value) for value in event["clip_frame_times"]]
    assert times[-1] == started + timedelta(seconds=8.45)
    assert event["clip_partial"] is True


async def test_poller_derives_poster_when_clip_saved_without_snapshot(
    tmp_path: Any,
) -> None:
    """TR-1: mp4 clip without snapshot gets a real poster next to the clip."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class PosterTranscoder:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, float]] = []

        async def extract_frame(
            self, input_path: str, output_path: str, *, seek_seconds: float = 0.5
        ) -> str:
            self.calls.append((input_path, output_path, seek_seconds))
            # Write a real JPEG so dimensions are plausible (>1x1).
            try:
                from PIL import Image

                img = Image.new("RGB", (64, 36), color=(10, 20, 30))
                img.save(output_path, format="JPEG")
            except Exception:
                Path(output_path).write_bytes(b"\xff\xd8\xff\xe0" + b"jpeg" * 32 + b"\xff\xd9")
            return output_path

    class ClipCapableAdapter(FakeAdapter):
        def __init__(self, events: dict[str, list[dict[str, Any]]]) -> None:
            super().__init__(events)
            self.record_calls: list[tuple[str, float]] = []

        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            self.record_calls.append((camera_id, duration_seconds))
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-clip-317",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    transcoder = PosterTranscoder()
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        # No ingest-time snapshot.
        return {
            "id": "evt-clip-317",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=transcoder,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == "/media/events/door_evt-clip-317.mp4"
    assert updated["snapshot_uri"] == "/media/events/door_evt-clip-317.jpg"

    poster = Path(tmp_path) / "events" / "door_evt-clip-317.jpg"
    assert poster.exists()
    assert poster.stat().st_size > 0
    try:
        from PIL import Image

        with Image.open(poster) as img:
            assert img.width > 1
            assert img.height > 1
    except Exception:
        # Fallback: JPEG signature/size check.
        data = poster.read_bytes()
        assert data.startswith(b"\xff\xd8")
        assert len(data) > 10

    # Poster extraction was attempted against the saved mp4.
    assert transcoder.calls
    assert transcoder.calls[0][0].endswith("door_evt-clip-317.mp4")


async def test_poller_poster_extraction_failure_is_non_fatal_and_leak_free(
    tmp_path: Any,
) -> None:
    """TR-2: poster extraction failure keeps clip ingest intact and leaves no temp."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class FailingTranscoder:
        async def extract_frame(
            self, input_path: str, output_path: str, *, seek_seconds: float = 0.5
        ) -> str:
            # Simulate ffmpeg failure and also leave behind a temp-like file sometimes.
            raise RuntimeError("boom")

    class ClipCapableAdapter(FakeAdapter):
        def __init__(self, events: dict[str, list[dict[str, Any]]]) -> None:
            super().__init__(events)

        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-clip-317-fail",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-clip-317-fail",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=FailingTranscoder(),
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == "/media/events/door_evt-clip-317-fail.mp4"
    assert updated.get("snapshot_uri") in (None, "")

    events_dir = Path(tmp_path) / "events"
    assert (events_dir / "door_evt-clip-317-fail.mp4").is_file()
    assert not list(events_dir.glob("*.poster.tmp.jpg"))
    # No poster file was created.
    assert not (events_dir / "door_evt-clip-317-fail.jpg").exists()


async def test_native_clip_generates_gif_and_sets_metadata_before_clip_ready(
    tmp_path: Any,
) -> None:
    """TR-315-1: real MP4 clip generates GIF and sets metadata before clip_ready."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class GifTranscoder:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def generate_preview_gif(
            self,
            input_path: str,
            output_path: str | None = None,
            duration_seconds: float = 2.5,
            fps: int = 6,
            width: int = 320,
        ) -> str | None:
            self.calls.append(
                {
                    "input_path": input_path,
                    "output_path": output_path,
                    "duration_seconds": duration_seconds,
                    "fps": fps,
                    "width": width,
                }
            )
            assert output_path is not None
            Path(output_path).write_bytes(b"GIF89a-fake-preview")
            return output_path

    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-gif-1",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    transcoder = GifTranscoder()
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-gif-1",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
            "metadata": {},
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=transcoder,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert len(transcoder.calls) == 1
    call = transcoder.calls[0]
    assert call["input_path"].endswith("door_evt-gif-1.mp4")
    assert call["output_path"] is not None
    assert call["output_path"].endswith("door_evt-gif-1.gif.tmp")
    assert call["duration_seconds"] == cfg.transcode.gif_duration
    assert call["fps"] == cfg.transcode.gif_fps
    assert call["width"] == cfg.transcode.gif_width

    events_dir = Path(tmp_path) / "events"
    gif_path = events_dir / "door_evt-gif-1.gif"
    assert gif_path.is_file()
    assert gif_path.read_bytes() == b"GIF89a-fake-preview"
    assert not list(events_dir.glob("*.gif.tmp"))

    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == "/media/events/door_evt-gif-1.mp4"
    assert updated["gif_url"] == "/media/events/door_evt-gif-1.gif"
    assert updated["metadata"]["gif_uri"] == "/media/events/door_evt-gif-1.gif"


async def test_native_clip_skips_gif_when_disabled_or_no_mp4(tmp_path: Any) -> None:
    """TR-315-2: disabled gif or non-mp4/missing/too-short probe skips cleanly."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class GifTranscoder:
        def __init__(self) -> None:
            self.calls = 0

        async def generate_preview_gif(self, *args: Any, **kwargs: Any) -> str | None:
            self.calls += 1
            output_path = kwargs.get("output_path")
            if output_path:
                Path(output_path).write_bytes(b"GIF89a")
            return output_path

    # Disabled case
    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    cfg.transcode.gif_enabled = False
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-gif-off",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    transcoder = GifTranscoder()
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-gif-off",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
            "metadata": {},
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=transcoder,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)
    assert transcoder.calls == 0
    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == "/media/events/door_evt-gif-off.mp4"
    assert not updated.get("gif_url")
    assert "gif_uri" not in (updated.get("metadata") or {})
    assert not (Path(tmp_path) / "events" / "door_evt-gif-off.gif").exists()

    # Non-MP4 / no-clip case: jpg clip should not generate gif
    class JpegClipAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.jpg"
            clip_file.write_bytes(b"\xff\xd8\xff\xe0fakejpg\xff\xd9")
            return str(clip_file)

    cfg2 = _config()
    cfg2.storage.base_path = str(tmp_path)
    transcoder2 = GifTranscoder()
    clip_ready2: list[dict[str, Any]] = []
    done2 = asyncio.Event()

    async def ingest2(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-jpg-1",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
            "metadata": {},
        }

    async def on_clip_ready2(evt: Any) -> None:
        clip_ready2.append(evt)
        done2.set()

    poller2 = NativeEventPoller(
        config=cfg2,
        wyze=FakeAdapter(),
        ring=JpegClipAdapter(
            {
                "door": [
                    {
                        "event_id": "evt-jpg-1",
                        "camera_id": "door",
                        "kind": "motion",
                        "timestamp": "2026-01-01T00:00:01+00:00",
                    }
                ]
            }
        ),
        ingest=ingest2,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready2,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=transcoder2,
    )
    await poller2._tick()
    await asyncio.wait_for(done2.wait(), timeout=2.0)
    assert transcoder2.calls == 0
    assert len(clip_ready2) == 1
    assert not clip_ready2[0].get("gif_url")


async def test_native_clip_gif_failure_or_timeout_is_non_fatal(tmp_path: Any) -> None:
    """TR-315-3: gif failure/timeout does not block clip_ready and leaves no temp files."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class BoomGifTranscoder:
        async def generate_preview_gif(self, *args: Any, **kwargs: Any) -> str | None:
            raise RuntimeError("boom")

    class SlowGifTranscoder:
        async def generate_preview_gif(self, *args: Any, **kwargs: Any) -> str | None:
            await asyncio.sleep(60)
            return kwargs.get("output_path")

    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    async def _run_case(event_id: str, transcoder: Any) -> dict[str, Any]:
        cfg = _config()
        cfg.storage.base_path = str(tmp_path)
        adapter = ClipCapableAdapter(
            {
                "door": [
                    {
                        "event_id": event_id,
                        "camera_id": "door",
                        "kind": "motion",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                    }
                ]
            }
        )
        clip_ready_events: list[dict[str, Any]] = []
        clip_done = asyncio.Event()

        async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": event_id,
                "camera_id": camera_id,
                "media_uri": None,
                "snapshot_uri": None,
                "metadata": {},
            }

        async def on_clip_ready(evt: Any) -> None:
            clip_ready_events.append(evt)
            clip_done.set()

        poller = NativeEventPoller(
            config=cfg,
            wyze=FakeAdapter(),
            ring=adapter,
            ingest=ingest,
            on_event=lambda _e: None,
            on_clip_ready=on_clip_ready,
            stream_manager=None,
            record_clip=True,
            clip_duration=10.0,
            storage_base_path=tmp_path,
            transcoder=transcoder,
        )
        # Timeout case is patched below to keep the test fast.
        await poller._tick()
        await asyncio.wait_for(clip_done.wait(), timeout=2.0)
        assert len(clip_ready_events) == 1
        return clip_ready_events[0]

    updated = await _run_case("evt-gif-boom", BoomGifTranscoder())
    assert updated["media_uri"] == "/media/events/door_evt-gif-boom.mp4"
    assert not updated.get("gif_url")
    assert "gif_uri" not in (updated.get("metadata") or {})
    events_dir = Path(tmp_path) / "events"
    assert not (events_dir / "door_evt-gif-boom.gif").exists()
    assert not list(events_dir.glob("door_evt-gif-boom*.tmp"))

    # Timeout case: patch timeout constant to keep test fast.
    import lookout.adapters.native_event_poller as nep

    old_timeout = nep._GIF_GENERATION_TIMEOUT_SECONDS
    nep._GIF_GENERATION_TIMEOUT_SECONDS = 0.01
    try:
        updated2 = await _run_case("evt-gif-timeout", SlowGifTranscoder())
    finally:
        nep._GIF_GENERATION_TIMEOUT_SECONDS = old_timeout
    assert updated2["media_uri"] == "/media/events/door_evt-gif-timeout.mp4"
    assert not updated2.get("gif_url")
    assert "gif_uri" not in (updated2.get("metadata") or {})
    assert not (events_dir / "door_evt-gif-timeout.gif").exists()
    assert not list(events_dir.glob("door_evt-gif-timeout*.tmp"))


async def test_real_ffmpeg_native_clip_generates_gif_sets_metadata_and_cleans_temp(
    tmp_path: Any,
) -> None:
    """TR-335-2: real ffmpeg poller writes GIF via .gif.tmp and cleans temp files."""
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    from lookout.adapters.ffmpeg import FFmpegTranscoderAdapter
    from lookout.config.schema import TranscodeConfig

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg binary not available")

    clip = Path(tmp_path) / "real_clip.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=10:duration=2",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        check=True,
        capture_output=True,
    )

    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            return str(clip)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-real-gif-1",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    transcoder = FFmpegTranscoderAdapter(
        TranscodeConfig(ffmpeg_path=ffmpeg, nice_level=0, temp_dir=str(tmp_path))
    )
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-real-gif-1",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": None,
            "metadata": {},
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=transcoder,
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=10.0)

    stem = "door_evt-real-gif-1"
    events_dir = Path(tmp_path) / "events"
    gif_path = events_dir / f"{stem}.gif"
    assert gif_path.is_file()
    assert gif_path.stat().st_size > 0
    header = gif_path.read_bytes()[:6]
    assert header in (b"GIF87a", b"GIF89a"), header
    assert not list(events_dir.glob("*.gif.tmp"))
    assert not [p for p in events_dir.iterdir() if ".tmp" in p.name]

    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["media_uri"] == f"/media/events/{stem}.mp4"
    assert updated["gif_url"] == f"/media/events/{stem}.gif"
    assert updated["metadata"]["gif_uri"] == f"/media/events/{stem}.gif"

    command = transcoder.last_command
    assert "-f" in command
    assert command[command.index("-f") + 1] == "gif"
    assert command[-1].endswith(f".{stem}.gif.tmp")


async def test_native_clip_gif_failure_preserves_snapshot_and_cleans_temp(
    tmp_path: Any,
) -> None:
    """TR-335-3: GIF failure keeps the still snapshot and cleans temp files."""
    from pathlib import Path

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat" + b"clipdata" * 128

    class FailingGifTranscoder:
        async def generate_preview_gif(self, *args: Any, **kwargs: Any) -> str | None:
            output_path = kwargs.get("output_path")
            if output_path:
                Path(output_path).write_bytes(b"partial-gif")
            raise RuntimeError("boom")

    class ClipCapableAdapter(FakeAdapter):
        async def record_clip(self, camera_id: str, duration_seconds: float = 10.0) -> str:
            clip_file = Path(tmp_path) / f"temp_{camera_id}.mp4"
            clip_file.write_bytes(mp4_bytes)
            return str(clip_file)

    cfg = _config()
    cfg.storage.base_path = str(tmp_path)
    adapter = ClipCapableAdapter(
        {
            "door": [
                {
                    "event_id": "evt-gif-fail",
                    "camera_id": "door",
                    "kind": "motion",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                }
            ]
        }
    )
    clip_ready_events: list[dict[str, Any]] = []
    clip_done = asyncio.Event()

    async def ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "evt-gif-fail",
            "camera_id": camera_id,
            "media_uri": None,
            "snapshot_uri": "/media/events/door_evt-gif-fail.jpg",
            "metadata": {},
        }

    async def on_clip_ready(evt: Any) -> None:
        clip_ready_events.append(evt)
        clip_done.set()

    poller = NativeEventPoller(
        config=cfg,
        wyze=FakeAdapter(),
        ring=adapter,
        ingest=ingest,
        on_event=lambda _e: None,
        on_clip_ready=on_clip_ready,
        stream_manager=None,
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=tmp_path,
        transcoder=FailingGifTranscoder(),
    )

    await poller._tick()
    await asyncio.wait_for(clip_done.wait(), timeout=2.0)

    assert len(clip_ready_events) == 1
    updated = clip_ready_events[0]
    assert updated["snapshot_uri"] == "/media/events/door_evt-gif-fail.jpg"
    assert not updated.get("gif_url")
    assert "gif_uri" not in (updated.get("metadata") or {})

    events_dir = Path(tmp_path) / "events"
    assert not list(events_dir.glob("*.gif"))
    assert not (events_dir / ".door_evt-gif-fail.gif.tmp").exists()
    assert not list(events_dir.glob("*.gif.tmp"))
    assert not [p for p in events_dir.iterdir() if ".tmp" in p.name]


async def test_native_event_serialization_exposes_gif_url(tmp_path: Any) -> None:
    """TR-315-6: serialization exposes gif_url from event field or metadata."""
    from lookout.adapters.web.serialization import serialize_event
    from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

    evt = CameraEvent(
        id="evt-ser-gif",
        camera_id="door",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="visitor",
        metadata={"gif_uri": "/media/events/door_evt-ser-gif.gif"},
        gif_url="/media/events/door_evt-ser-gif.gif",
    )
    payload = serialize_event(evt)
    assert payload["gif_url"] == "/media/events/door_evt-ser-gif.gif"
    assert payload["metadata"]["gif_uri"] == "/media/events/door_evt-ser-gif.gif"

    evt2 = CameraEvent(
        id="evt-ser-gif2",
        camera_id="door",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="visitor",
        metadata={"gif_uri": "/media/events/door_evt-ser-gif2.gif"},
        gif_url=None,
    )
    payload2 = serialize_event(evt2)
    assert payload2["gif_url"] == "/media/events/door_evt-ser-gif2.gif"
    assert payload2["metadata"]["gif_uri"] == "/media/events/door_evt-ser-gif2.gif"
