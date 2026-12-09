"""REST API route tests for storage telemetry, configuration, eviction, and media streaming."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


@pytest.fixture
def app_and_client(tmp_path: Path):
    local_dir = tmp_path / "local"
    archive_dir = tmp_path / "archive"
    (local_dir / "recordings").mkdir(parents=True, exist_ok=True)
    (archive_dir / "recordings").mkdir(parents=True, exist_ok=True)

    db_path = local_dir / "lookout.db"
    config = LookoutConfig(
        system_name="Test Lookout Storage",
        storage=StorageConfig(
            base_path=str(local_dir),
            database_path=str(db_path),
            archive_enabled=True,
            archive_path=str(archive_dir),
            max_storage_gb=100.0,
            archive_max_storage_gb=500.0,
        ),
    )
    repo = SqliteEventRepository(db_path=db_path)
    app = create_app(config=config, repository=repo)
    client = TestClient(app)
    return client, repo, local_dir, archive_dir


def test_get_storage_status_endpoint(app_and_client) -> None:
    """TR-22: Verify GET /api/storage/status returns local and archive telemetry."""
    client, _, _, _ = app_and_client
    response = client.get("/api/storage/status")
    data = response.json()
    assert (
        response.status_code == 200
        and "volume_total_bytes" in data
        and "archive_volume_total_bytes" in data
    )


def test_storage_status_and_health_report_resolved_storage_root(
    tmp_path: Path, monkeypatch
) -> None:
    """TR-14: both endpoints report the persistent storage root."""
    persist = tmp_path / "persist"
    persist.mkdir()
    monkeypatch.setenv("LOOKOUT_DATA_DIR", str(persist))

    config = LookoutConfig(
        storage=StorageConfig(base_path="./data", database_path="./data/lookout.db")
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    client = TestClient(app)
    expected = str(persist.resolve())

    status = client.get("/api/storage/status")
    assert status.status_code == 200, status.text
    assert status.json()["storage_root"] == expected

    health = client.get("/health")
    assert health.json()["storage_root"] == expected


def test_get_and_post_storage_config_endpoints(app_and_client) -> None:
    """TR-23: Verify GET /api/storage/config and POST /api/storage/config updates parameters."""
    client, _, _, _ = app_and_client

    get_res = client.get("/api/storage/config")
    assert get_res.status_code == 200
    assert get_res.json()["archive_max_storage_gb"] == 500.0

    post_res = client.post(
        "/api/storage/config",
        json={"max_storage_gb": 80.0, "archive_max_storage_gb": 500.0},
    )
    data = post_res.json()
    response = post_res
    assert response.status_code == 200 and data["archive_max_storage_gb"] == 500.0


def test_manual_storage_clean_endpoint(app_and_client) -> None:
    """TR-24: Verify POST /api/storage/clean triggers eviction and returns results."""
    client, _, _, _ = app_and_client
    response = client.post("/api/storage/clean", json={})
    assert response.status_code == 200 and (
        "bytes_freed" in response.json() or "bytes_migrated" in response.json()
    )


def test_seamless_media_resolver_serves_both_local_and_archived_clips(app_and_client) -> None:
    """TR-25: Verify GET /media/... transparently serves clips from local and archive tiers."""
    client, _, local_dir, archive_dir = app_and_client

    local_clip = local_dir / "recordings" / "loc.mp4"
    arch_clip = archive_dir / "recordings" / "arch.mp4"
    local_clip.write_bytes(b"local-clip-payload")
    arch_clip.write_bytes(b"archive-clip-payload")

    local_res = client.get("/media/recordings/loc.mp4")
    archive_res = client.get("/media/recordings/arch.mp4")

    assert local_res.status_code == 200 and archive_res.status_code == 200
    assert local_res.content == b"local-clip-payload"
    assert archive_res.content == b"archive-clip-payload"


@pytest.mark.asyncio
async def test_event_bookmark_endpoint(app_and_client) -> None:
    """TR-26: Verify POST /api/events/{id}/bookmark toggles protection against eviction."""
    client, repo, _, _ = app_and_client
    now = datetime.now(UTC)

    evt = CameraEvent(
        id="evt-bm-test",
        camera_id="cam-front",
        timestamp=now - timedelta(hours=1),
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Courier drop-off",
        bookmarked=False,
    )
    await repo.save(evt)

    response = client.post("/api/events/evt-bm-test/bookmark", json={"bookmarked": True})
    assert response.status_code == 200 and response.json()["bookmarked"] is True

    saved = await repo.get_by_id("evt-bm-test")
    assert saved is not None
    assert saved.bookmarked is True


def test_create_app_repository_defaults(tmp_path: Path, monkeypatch) -> None:
    """Verify create_app defaults to SqliteEventRepository when configured."""
    from unittest.mock import patch

    from lookout.adapters.memory import InMemoryEventRepository

    monkeypatch.setenv("LOOKOUT_DATA_DIR", str(tmp_path / "persist"))

    # 1. Configured SQLite database
    db_file = tmp_path / "lookout_test.db"
    config = LookoutConfig(
        system_name="Test Lookout",
        storage=StorageConfig(
            base_path=str(tmp_path / "media"),
            database_path=str(db_file),
        ),
    )
    app = create_app(config=config)
    assert isinstance(app.state.repository, SqliteEventRepository)
    assert app.state.repository.manager.db_path == str(db_file)

    # 2. SQLite initialization failure gracefully falls back to InMemoryEventRepository
    with patch(
        "lookout.adapters.web.app.SqliteEventRepository",
        side_effect=RuntimeError("Simulated DB init error"),
    ):
        fallback_app = create_app(config=config)
        assert isinstance(fallback_app.state.repository, InMemoryEventRepository)

    # 3. An empty database path resolves under the persistent root instead of
    #    silently falling back to an in-memory repository.
    no_db_config = LookoutConfig(
        system_name="Test Lookout",
        storage=StorageConfig(
            base_path=str(tmp_path / "media"),
            database_path="",
        ),
    )
    resolved_app = create_app(config=no_db_config)
    assert isinstance(resolved_app.state.repository, SqliteEventRepository)
    assert resolved_app.state.repository.manager.db_path == str(tmp_path / "persist" / "lookout.db")


def test_serve_media_multi_directory_fallback_resolution(tmp_path: Path) -> None:
    """Verify serve_media resolves clips via media_dir/events/clean_path and clean_path.name."""
    local_media = tmp_path / "media"
    (local_media / "events").mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "test.db"

    config = LookoutConfig(
        system_name="Test Fallback",
        storage=StorageConfig(
            base_path=str(local_media),
            database_path=str(db_path),
        ),
    )
    app = create_app(config=config)
    client = TestClient(app)

    # Place event clip inside media_dir / "events" / "event-123.mp4"
    clip_path = local_media / "events" / "event-123.mp4"
    clip_path.write_bytes(b"event-123-video-bytes")

    # Request via /media/events/event-123.mp4 (matches media_dir / events / clean_path.name)
    res1 = client.get("/media/events/event-123.mp4")
    assert res1.status_code == 200
    assert res1.content == b"event-123-video-bytes"

    # Request via /media/event-123.mp4 (matches media_dir / events / clean_path or clean_path.name)
    res2 = client.get("/media/event-123.mp4")
    assert res2.status_code == 200
    assert res2.content == b"event-123-video-bytes"

    # Request with invalid traversal path
    bad_res = client.get("/media/%2e%2e/etc/passwd")
    assert bad_res.status_code == 400

    # Request for non-existent file
    missing_res = client.get("/media/non_existent.mp4")
    assert missing_res.status_code == 404


def test_serve_media_missing_jpg_returns_placeholder_and_missing_mp4_404(
    app_and_client,
) -> None:
    """Purged event snapshots degrade to a placeholder; other media stays 404."""
    client, _, _, _ = app_and_client
    placeholder = (
        Path(__file__).resolve().parents[1] / "src/lookout/adapters/web/static/placeholder.jpg"
    )

    jpg_res = client.get("/media/events/purged-event-96.jpg")
    assert jpg_res.status_code == 200
    assert jpg_res.headers["content-type"].startswith("image/jpeg")
    assert jpg_res.headers["cache-control"] == "no-cache"
    assert jpg_res.content == placeholder.read_bytes()

    # Extension matching is case-insensitive.
    assert client.get("/media/events/purged-event-96.JPEG").status_code == 200

    mp4_res = client.get("/media/events/purged-event-96.mp4")
    assert mp4_res.status_code == 404
