"""Tests for continuous-tier storage sweeping."""

import os
import time
from pathlib import Path

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.storage_service import StorageService
from lookout.config.schema import StorageConfig


def test_sweep_continuous_deletes_oldest_first(tmp_path: Path) -> None:
    base = tmp_path / "data"
    d = base / "continuous" / "cam1" / "2026" / "11" / "19"
    d.mkdir(parents=True, exist_ok=True)
    oldest = d / "oldest.mp4"
    newest = d / "newest.mp4"
    oldest.write_bytes(b"o" * 5000)
    time.sleep(0.05)
    newest.write_bytes(b"n" * 5000)

    config = StorageConfig(base_path=str(base), max_storage_gb=0.00001)
    service = StorageService(config=config, repository=InMemoryEventRepository())
    import asyncio

    asyncio.run(service.sweep_continuous())
    assert not oldest.exists() and newest.exists()


def test_sweep_continuous_respects_retention_days(tmp_path: Path) -> None:
    base = tmp_path / "data"
    d = base / "continuous" / "cam1" / "2026" / "11" / "19"
    d.mkdir(parents=True, exist_ok=True)
    expired_segment = d / "expired.mp4"
    fresh_segment = d / "fresh.mp4"
    expired_segment.write_bytes(b"e" * 1000)
    fresh_segment.write_bytes(b"f" * 1000)
    old_mtime = time.time() - 2 * 86400
    os.utime(expired_segment, (old_mtime, old_mtime))

    config = StorageConfig(base_path=str(base), max_storage_gb=50.0)
    service = StorageService(config=config, repository=InMemoryEventRepository())
    import asyncio

    asyncio.run(service.sweep_continuous())
    remaining = list((base / "continuous").rglob("*.mp4"))
    assert expired_segment not in remaining and fresh_segment in remaining


def test_recording_continues_under_quota_pressure(tmp_path: Path) -> None:
    base = tmp_path / "data"
    d = base / "continuous" / "cam1" / "2026" / "11" / "19"
    d.mkdir(parents=True, exist_ok=True)
    (d / "a.mp4").write_bytes(b"a" * 5000)
    (d / "b.mp4").write_bytes(b"b" * 5000)

    config = StorageConfig(base_path=str(base), max_storage_gb=0.00001)
    service = StorageService(config=config, repository=InMemoryEventRepository())
    import asyncio

    asyncio.run(service.sweep_continuous())
    assert service.get_storage_status().media_total_bytes <= service.config.max_storage_bytes


def test_purge_deletes_gif_with_event_and_leaves_no_orphan(tmp_path: Path) -> None:
    """TR-315-5: eviction/purge deletes gif alongside media/snapshot and nullifies refs."""
    import asyncio
    from datetime import UTC, datetime

    from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

    base = tmp_path / "data"
    events_dir = base / "events"
    events_dir.mkdir(parents=True, exist_ok=True)

    mp4 = events_dir / "front_evt1.mp4"
    jpg = events_dir / "front_evt1.jpg"
    gif = events_dir / "front_evt1.gif"
    mp4.write_bytes(b"mp4" * 100)
    jpg.write_bytes(b"jpg" * 100)
    gif.write_bytes(b"GIF89a" + b"x" * 100)

    repo = InMemoryEventRepository()
    event = CameraEvent(
        id="evt-gif-purge",
        camera_id="front",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="visitor",
        media_uri="/media/events/front_evt1.mp4",
        snapshot_uri="/media/events/front_evt1.jpg",
        gif_url="/media/events/front_evt1.gif",
        metadata={"gif_uri": "/media/events/front_evt1.gif", "storage_tier": "local"},
    )
    asyncio.run(repo.save(event))

    config = StorageConfig(base_path=str(base), max_storage_gb=1.0, archive_enabled=False)
    service = StorageService(config=config, repository=repo)

    result = asyncio.run(service.execute_fifo_eviction(target_bytes=10**9))

    assert result.events_pruned >= 1
    assert not mp4.exists()
    assert not jpg.exists()
    assert not gif.exists()

    stored = asyncio.run(repo.get_by_id("evt-gif-purge"))
    assert stored is not None
    assert stored.media_uri is None
    assert stored.snapshot_uri is None
    assert stored.gif_url is None
    assert "gif_uri" not in (stored.metadata or {})
    assert (stored.metadata or {}).get("media_purged") is True

    # No orphan gif remains in events media tree.
    assert not list(events_dir.glob("*.gif"))
