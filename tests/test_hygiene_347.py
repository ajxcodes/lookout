"""Regression tests for issue #347 hygiene and security fixes."""

from __future__ import annotations

import asyncio
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from lookout.adapters.native_event_poller import (
    _DEFAULT_RING_HISTORY_LIMIT,
    NativeEventPoller,
)
from lookout.adapters.native_stream_manager import NativeStreamManager
from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.sqlite.retention import MediaRetentionWorker
from lookout.adapters.web.app import create_app
from lookout.config.loader import load_config
from lookout.config.schema import (
    CameraConfig,
    LookoutConfig,
    NativeConfig,
    RingConfig,
    StorageConfig,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.providers.config_io import MAX_CONFIG_BACKUPS, atomic_write_config
from lookout.providers.wyze.authenticator import configure_wyze_sdk_logging


def _asset_sizes(repo: SqliteEventRepository, event_id: str) -> dict[str, int]:
    async def _read() -> dict[str, int]:
        def _query(conn: Any) -> list[tuple[str, int]]:
            return [
                (str(row["asset_type"]), int(row["file_size_bytes"] or 0))
                for row in conn.execute(
                    "SELECT asset_type, file_size_bytes FROM media_assets WHERE event_id = ?;",
                    (event_id,),
                ).fetchall()
            ]

        rows = await repo.manager.execute_read(_query)
        return dict(rows)

    return asyncio.run(_read())


def _asset_rows(repo: SqliteEventRepository, event_id: str) -> list[dict[str, Any]]:
    async def _read() -> list[dict[str, Any]]:
        def _query(conn: Any) -> list[dict[str, Any]]:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM media_assets WHERE event_id = ?;", (event_id,)
                ).fetchall()
            ]

        return await repo.manager.execute_read(_query)

    return asyncio.run(_read())


def test_retention_worker_starts_and_stops_with_app_lifespan(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir(parents=True)
    db = tmp_path / "lookout.db"
    cfg = LookoutConfig(
        storage=StorageConfig(
            base_path=str(media),
            database_path=str(db),
            routine_retention_days=9,
            critical_retention_days=45,
        )
    )
    repo = SqliteEventRepository(db_path=db)
    app = create_app(config=cfg, repository=repo)
    try:
        with TestClient(app):
            worker = app.state.media_retention_worker
            assert worker is not None
            assert worker.running is True
            assert worker.routine_retention_days == 9
            assert worker.critical_retention_days == 45
        assert worker is not None
        assert worker.running is False
    finally:
        repo.manager.close()


def test_retention_purge_batches_and_preserves_bookmarked_events(tmp_path: Path) -> None:
    media = tmp_path / "media"
    events_dir = media / "events"
    events_dir.mkdir(parents=True)
    db = tmp_path / "lookout.db"
    now = datetime.now(UTC)
    repo = SqliteEventRepository(db_path=db, media_base_path=media)

    async def _setup_and_purge() -> tuple[MediaRetentionWorker, Any]:
        for index in range(5):
            stem = f"expired_{index}"
            (events_dir / f"{stem}.mp4").write_bytes(b"v" * (500 + index))
            (events_dir / f"{stem}.jpg").write_bytes(b"j" * (100 + index))
            (events_dir / f"{stem}.gif").write_bytes(b"g" * (40 + index))
            await repo.save(
                CameraEvent(
                    id=f"expired-{index}",
                    camera_id="cam",
                    timestamp=now - timedelta(days=10),
                    category=EventCategory.UNKNOWN_VISITOR,
                    threat_level=ThreatLevel.LOW,
                    summary="expired",
                    media_uri=f"/media/events/{stem}.mp4",
                    snapshot_uri=f"/media/events/{stem}.jpg",
                    metadata={"gif_uri": f"/media/events/{stem}.gif"},
                )
            )
        (events_dir / "bookmarked.mp4").write_bytes(b"b" * 50)
        await repo.save(
            CameraEvent(
                id="bookmarked",
                camera_id="cam",
                timestamp=now - timedelta(days=10),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="bookmarked",
                bookmarked=True,
                media_uri="/media/events/bookmarked.mp4",
            )
        )
        (events_dir / "recent.mp4").write_bytes(b"r" * 60)
        await repo.save(
            CameraEvent(
                id="recent",
                camera_id="cam",
                timestamp=now - timedelta(days=1),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="recent",
                media_uri="/media/events/recent.mp4",
            )
        )
        worker = MediaRetentionWorker(
            repository=repo,
            routine_retention_days=7,
            critical_retention_days=30,
            base_path=media,
        )
        result = await worker.purge_expired(now=now, batch_size=2)
        return worker, result

    try:
        _worker, result = asyncio.run(_setup_and_purge())
        assert result.events_purged == 5
        for index in range(5):
            stem = f"expired_{index}"
            assert asyncio.run(repo.get_by_id(f"expired-{index}")) is None
            assert not (events_dir / f"{stem}.mp4").exists()
            assert not (events_dir / f"{stem}.jpg").exists()
            assert not (events_dir / f"{stem}.gif").exists()
            assert _asset_rows(repo, f"expired-{index}") == []
        assert asyncio.run(repo.get_by_id("bookmarked")) is not None
        assert (events_dir / "bookmarked.mp4").exists()
        assert len(_asset_rows(repo, "bookmarked")) >= 1
        assert asyncio.run(repo.get_by_id("recent")) is not None
        assert (events_dir / "recent.mp4").exists()
    finally:
        repo.manager.close()


def test_media_asset_sizes_populated_on_insert(tmp_path: Path) -> None:
    media = tmp_path / "media"
    events_dir = media / "events"
    events_dir.mkdir(parents=True)
    db = tmp_path / "lookout.db"
    (events_dir / "clip.mp4").write_bytes(b"v" * 123)
    (events_dir / "snap.jpg").write_bytes(b"j" * 45)
    (events_dir / "preview.gif").write_bytes(b"g" * 67)
    repo = SqliteEventRepository(db_path=db, media_base_path=media)
    now = datetime.now(UTC)
    try:
        asyncio.run(
            repo.save(
                CameraEvent(
                    id="event-sizes",
                    camera_id="cam",
                    timestamp=now,
                    category=EventCategory.UNKNOWN_VISITOR,
                    threat_level=ThreatLevel.LOW,
                    summary="sizes",
                    media_uri="/media/events/clip.mp4",
                    snapshot_uri="/media/events/snap.jpg",
                    metadata={"gif_uri": "/media/events/preview.gif"},
                )
            )
        )
        assert _asset_sizes(repo, "event-sizes") == {
            "clip": 123,
            "snapshot": 45,
            "gif": 67,
        }
    finally:
        repo.manager.close()


def test_media_asset_sizes_backfilled_on_startup_and_purge(tmp_path: Path) -> None:
    media = tmp_path / "media"
    events_dir = media / "events"
    events_dir.mkdir(parents=True)
    db = tmp_path / "lookout.db"
    now = datetime.now(UTC)
    clip = events_dir / "recent.mp4"
    clip.write_bytes(b"x" * 321)
    repo = SqliteEventRepository(db_path=db, media_base_path=media)

    async def _save() -> None:
        await repo.save(
            CameraEvent(
                id="recent-backfill",
                camera_id="cam",
                timestamp=now - timedelta(days=1),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="recent",
                media_uri="/media/events/recent.mp4",
            )
        )

    def _zero() -> None:
        async def _write() -> None:
            def _query(conn: Any) -> None:
                conn.execute(
                    "UPDATE media_assets SET file_size_bytes = 0 WHERE event_id = ?;",
                    ("recent-backfill",),
                )

            await repo.manager.execute_write(_query)

        asyncio.run(_write())

    try:
        asyncio.run(_save())
        _zero()
        assert _asset_sizes(repo, "recent-backfill") == {"clip": 0}
        cfg = LookoutConfig(storage=StorageConfig(base_path=str(media), database_path=str(db)))
        app = create_app(config=cfg, repository=repo)
        with TestClient(app):
            pass
        worker = app.state.media_retention_worker
        assert worker is not None
        assert worker.running is False
        assert _asset_sizes(repo, "recent-backfill") == {"clip": 321}
        _zero()
        asyncio.run(worker.purge_expired(now=now))
        assert asyncio.run(repo.get_by_id("recent-backfill")) is not None
        assert _asset_sizes(repo, "recent-backfill") == {"clip": 321}
    finally:
        repo.manager.close()


def test_gif_preview_registered_purged_and_orphan_swept(tmp_path: Path) -> None:
    media = tmp_path / "media"
    events_dir = media / "events"
    events_dir.mkdir(parents=True)
    db = tmp_path / "lookout.db"
    now = datetime.now(UTC)
    repo = SqliteEventRepository(db_path=db, media_base_path=media)

    async def _setup_and_purge() -> Any:
        (events_dir / "old_event.gif").write_bytes(b"g" * 88)
        await repo.save(
            CameraEvent(
                id="gif-event",
                camera_id="cam",
                timestamp=now - timedelta(days=10),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="old gif",
                metadata={"gif_uri": "/media/events/old_event.gif"},
            )
        )

        def _pre_query(conn: Any) -> dict[str, int]:
            return {
                str(row["asset_type"]): int(row["file_size_bytes"] or 0)
                for row in conn.execute(
                    "SELECT asset_type, file_size_bytes FROM media_assets WHERE event_id = ?;",
                    ("gif-event",),
                ).fetchall()
            }

        pre_sizes = await repo.manager.execute_read(_pre_query)
        assert pre_sizes == {"gif": 88}
        orphan = events_dir / "orphan.gif"
        orphan.write_bytes(b"o" * 10)
        old_mtime = (now - timedelta(days=2)).timestamp()
        os.utime(orphan, (old_mtime, old_mtime))
        (events_dir / "fresh.gif").write_bytes(b"f" * 10)
        (events_dir / "recent.gif").write_bytes(b"r" * 77)
        await repo.save(
            CameraEvent(
                id="recent-gif",
                camera_id="cam",
                timestamp=now - timedelta(days=1),
                category=EventCategory.UNKNOWN_VISITOR,
                threat_level=ThreatLevel.LOW,
                summary="recent gif",
                metadata={"gif_uri": "/media/events/recent.gif"},
            )
        )
        worker = MediaRetentionWorker(
            repository=repo,
            routine_retention_days=7,
            critical_retention_days=30,
            base_path=media,
        )
        return await worker.purge_expired(now=now)

    try:
        result = asyncio.run(_setup_and_purge())
        assert result.events_purged == 1
        assert asyncio.run(repo.get_by_id("gif-event")) is None
        assert not (events_dir / "old_event.gif").exists()
        assert _asset_rows(repo, "gif-event") == []
        assert not (events_dir / "orphan.gif").exists()
        assert (events_dir / "fresh.gif").exists()
        assert (events_dir / "recent.gif").exists()
        assert asyncio.run(repo.get_by_id("recent-gif")) is not None
        assert _asset_sizes(repo, "recent-gif") == {"gif": 77}
    finally:
        repo.manager.close()


def test_config_backup_rotation_keeps_latest_ten_owner_only(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("system_name: old\n", encoding="utf-8")
    old_names: list[str] = []
    for index in range(15):
        name = f"config.yaml.bak.20000101T00000000{index:03d}Z"
        old_names.append(name)
        backup = tmp_path / name
        backup.write_text("old\n", encoding="utf-8")
        os.chmod(backup, 0o600)

    returned = atomic_write_config(LookoutConfig(), cfg_path)
    backups = sorted(tmp_path.glob("config.yaml.bak.*"))

    assert MAX_CONFIG_BACKUPS == 10
    assert len(backups) == MAX_CONFIG_BACKUPS
    assert returned is not None and returned.exists()
    assert returned in backups
    assert not (tmp_path / old_names[0]).exists()
    assert all(stat.S_IMODE(candidate.stat().st_mode) == 0o600 for candidate in backups)


def test_ring_history_defaults_are_bounded() -> None:
    defaults = NativeConfig()
    assert defaults.ring_history_limit == 50
    assert defaults.ring_history_max_pages == 2
    adapter = RingNativeAdapter(config=RingConfig(refresh_token="tok"))
    assert adapter.history_limit == 50
    assert adapter.history_max_pages == 2
    assert _DEFAULT_RING_HISTORY_LIMIT == 50
    example = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert example.native.ring_history_limit == 50
    assert example.native.ring_history_max_pages == 2


def test_ring_poll_stops_paging_after_all_seen_page() -> None:
    class Device:
        device_api_id = 123
        device_id = "dev"
        name = "Front"
        model = "doorbell"
        kind = "doorbell"
        family = "doorbots"
        connection_status = "online"

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def async_history(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.calls.append(dict(kwargs))
            now = datetime.now(UTC)
            return [
                {
                    "id": 1000 - index,
                    "created_at": now - timedelta(seconds=index),
                    "kind": "motion",
                    "cv_properties": {},
                }
                for index in range(kwargs["limit"])
            ]

    class Client:
        def __init__(self, device: Device) -> None:
            self.device = device

        def devices(self) -> Any:
            return SimpleNamespace(video_devices=[self.device])

        async def async_update_devices(self) -> None:
            pass

    device = Device()
    cam = CameraConfig(
        id="front",
        name="Front",
        stream_url="ring:?camera_id=123&device_id=dev",
        native_provider="ring",
        native_device_id="123",
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token="tok"),
        client=Client(device),
        cameras=[cam],
    )
    seen = {str(1000 - index) for index in range(50)}
    result = asyncio.run(
        adapter.poll_events(
            "front",
            since=datetime.now(UTC) - timedelta(minutes=10),
            seen_event_ids=seen,
        )
    )

    assert len(device.calls) == 1
    assert device.calls[0] == {"limit": 50}
    assert result.fetched_count == 50


def test_poller_passes_seen_ring_ids_for_early_stop(tmp_path: Path) -> None:
    cfg = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path)),
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="ring:?camera_id=1&device_id=abc",
                native_provider="ring",
            )
        ],
    )

    class SeenAdapter:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def poll_events(
            self,
            camera_id: str,
            since: datetime | None = None,
            *,
            seen_event_ids: Any = None,
        ) -> list[dict[str, Any]]:
            self.calls.append({"since": since, "seen_event_ids": seen_event_ids})
            if len(self.calls) == 1:
                return [
                    {
                        "event_id": "evt-1",
                        "camera_id": "door",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "kind": "motion",
                    }
                ]
            return []

    class LegacyAdapter:
        def __init__(self) -> None:
            self.calls = 0

        async def poll_events(
            self, camera_id: str, since: datetime | None = None
        ) -> list[dict[str, Any]]:
            self.calls += 1
            if self.calls == 1:
                return [
                    {
                        "event_id": "legacy-1",
                        "camera_id": "door",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "kind": "motion",
                    }
                ]
            return []

    async def _ingest(camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": camera_id, "payload": payload}

    adapter = SeenAdapter()
    poller = NativeEventPoller(
        config=cfg,
        wyze=None,
        ring=adapter,
        ingest=_ingest,
        record_clip=False,
    )

    async def _run() -> None:
        await poller._tick()
        await poller._tick()
        assert len(adapter.calls) == 2
        assert not adapter.calls[0]["seen_event_ids"]
        seen = adapter.calls[1]["seen_event_ids"]
        assert seen is not None and "evt-1" in seen

        legacy = LegacyAdapter()
        legacy_poller = NativeEventPoller(
            config=cfg,
            wyze=None,
            ring=legacy,
            ingest=_ingest,
            record_clip=False,
        )
        await legacy_poller._tick()
        await legacy_poller._tick()
        assert legacy.calls == 2

    asyncio.run(_run())


def test_wyze_sdk_logger_defaults_to_warning_with_redaction(
    monkeypatch: Any,
) -> None:
    names = ("wyze_sdk", "wyze_sdk.service.base", "wyze_sdk.service.wyze_response")
    original_levels = {name: logging.getLogger(name).level for name in names}
    monkeypatch.delenv("LOOKOUT_WYZE_SDK_LOG_LEVEL", raising=False)
    try:
        configure_wyze_sdk_logging()
        for name in names:
            sdk_logger = logging.getLogger(name)
            assert sdk_logger.getEffectiveLevel() == logging.WARNING
            assert sdk_logger.isEnabledFor(logging.INFO) is False
        base = logging.getLogger("wyze_sdk.service.base")
        response = logging.getLogger("wyze_sdk.service.wyze_response")
        assert any(getattr(f, "_lookout_wyze_redaction", False) for f in base.filters)
        assert any(getattr(f, "_lookout_wyze_redaction", False) for f in response.filters)

        monkeypatch.setenv("LOOKOUT_WYZE_SDK_LOG_LEVEL", "DEBUG")
        configure_wyze_sdk_logging()
        assert base.getEffectiveLevel() == logging.DEBUG
        assert base.isEnabledFor(logging.DEBUG) is True
    finally:
        for name, level in original_levels.items():
            logging.getLogger(name).setLevel(level)


def test_ring_bridge_source_omits_token_and_go2rtc_child_env_carries_it(
    tmp_path: Path,
) -> None:
    token = "SYNTHETIC_RING_TOKEN_347"
    runtime_dir = tmp_path / "go2rtc"
    runtime_dir.mkdir(parents=True)
    fake_binary = runtime_dir / "fake-go2rtc"
    fake_binary.write_text("#!/bin/sh\nexec sleep 3\n", encoding="utf-8")
    fake_binary.chmod(0o755)

    manager = NativeStreamManager(
        config=LookoutConfig(ring=RingConfig(refresh_token=token)),
        binary_path=str(fake_binary),
        runtime_dir=runtime_dir,
    )
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token=token),
        stream_manager=manager,
    )

    async def _run() -> None:
        source = adapter.build_bridge_source("123")
        assert source.startswith("exec:node ")
        assert "ring_bridge/index.mjs" in source
        assert "--camera-id 123" in source
        assert "--refresh-token" not in source
        assert token not in source
        manager.streams["front"] = source
        manager._write_config()
        yaml_path = runtime_dir / "go2rtc.yaml"
        yaml_text = yaml_path.read_text(encoding="utf-8")
        assert token not in yaml_text
        assert stat.S_IMODE(yaml_path.stat().st_mode) == 0o600

        captured: dict[str, Any] = {}

        async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> Any:
            captured["args"] = args
            captured["kwargs"] = kwargs
            return SimpleNamespace(pid=0, returncode=None)

        with patch("asyncio.create_subprocess_exec", fake_create_subprocess_exec):
            await manager._default_process_factory(str(fake_binary), yaml_path)
        assert all(token not in str(arg) for arg in captured["args"])
        assert captured["kwargs"]["env"]["RING_REFRESH_TOKEN"] == token
        if manager._log_handle is not None:
            manager._log_handle.close()
            manager._log_handle = None

        proc = await manager._default_process_factory(str(fake_binary), yaml_path)
        try:
            cmdline = (
                Path(f"/proc/{proc.pid}/cmdline").read_bytes().decode("utf-8", errors="replace")
            )
            environ = (
                Path(f"/proc/{proc.pid}/environ").read_bytes().decode("utf-8", errors="replace")
            )
            assert token not in cmdline
            assert f"RING_REFRESH_TOKEN={token}" in environ
        finally:
            proc.terminate()
            await proc.wait()
            if manager._log_handle is not None:
                manager._log_handle.close()
                manager._log_handle = None

    asyncio.run(_run())
