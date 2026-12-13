"""TR-19…TR-22: backup export/inspect endpoints, gates, and API-key guard."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from backup_helpers import (
    SECRET_API_KEY,
    SECRET_RING_TOKEN,
    export_instance,
    rewrite_archive,
    write_instance,
)
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.loader import load_config
from lookout.config.schema import LookoutConfig, StorageConfig


def _client(root: Path, *, api_key: str | None = None) -> tuple[TestClient, dict[str, object]]:
    config, config_path, database = write_instance(root, api_key=api_key)
    app = create_app(
        config=load_config(config_path),
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    return TestClient(app), {
        "config": config,
        "config_path": config_path,
        "database": database,
    }


def test_export_endpoint_streams_redacted_zip_and_gates_secrets(tmp_path: Path) -> None:
    """TR-19 (AC1, AC3): default zip is redacted; secrets need the explicit token."""
    client, _env = _client(tmp_path)
    with client:
        response = client.get("/api/system/backup/export")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/zip")
        with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
            names = set(bundle.namelist())
            manifest = json.loads(bundle.read("manifest.json"))
            config_text = bundle.read("config.yaml").decode("utf-8")
        assert names == {"manifest.json", "config.yaml", "database/lookout.db"}
        assert manifest["include_secrets"] is False
        assert SECRET_RING_TOKEN not in config_text

        refused = client.get(
            "/api/system/backup/export",
            params={"include_secrets": "true"},
        )
        assert refused.status_code == 400
        assert refused.json()["reason"] == "secrets_not_confirmed"

        included = client.get(
            "/api/system/backup/export",
            params={"include_secrets": "true", "confirm": "INCLUDE-SECRETS"},
        )
        assert included.status_code == 200
        with zipfile.ZipFile(io.BytesIO(included.content)) as bundle:
            manifest = json.loads(bundle.read("manifest.json"))
            config_text = bundle.read("config.yaml").decode("utf-8")
        assert manifest["include_secrets"] is True
        assert SECRET_RING_TOKEN in config_text


def test_inspect_endpoint_reports_manifest_and_rejects_tampered_archive(
    tmp_path: Path,
) -> None:
    """TR-20 (AC1, AC2): valid uploads report contents; future/tampered are named."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source")
    client, _env = _client(tmp_path / "app")
    future = rewrite_archive(
        archive,
        tmp_path / "future.zip",
        manifest_update=lambda manifest: manifest.update({"app_version": "9.9.9"}),
    )
    with client:
        valid = client.post(
            "/api/system/backup/inspect",
            files={"archive": (archive.name, archive.read_bytes(), "application/zip")},
        )
        assert valid.status_code == 200
        body = valid.json()
        assert body["valid"] is True
        assert body["archive_version"] == 1
        assert "database/lookout.db" in body["files"]
        assert body["database"]["counts"]["camera_events"] == 1

        mismatched = client.post(
            "/api/system/backup/inspect",
            files={"archive": ("future.zip", future.read_bytes(), "application/zip")},
        )
        assert mismatched.status_code == 200
        assert mismatched.json()["valid"] is False
        assert "version_unsupported" in mismatched.json()["issue_codes"]

        unreadable = client.post(
            "/api/system/backup/inspect",
            files={"archive": ("broken.zip", b"not-a-zip", "application/zip")},
        )
        assert unreadable.status_code == 400
        assert unreadable.json()["reason"] == "archive_unreadable"


def test_inspect_endpoint_hides_unexpected_extraction_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unexpected extractor failures return one fixed message, not the exception."""
    from lookout.adapters.web.routes import backup as backup_routes

    def _boom(_path: Path) -> None:
        raise RuntimeError("internal detail that must not leak")

    monkeypatch.setattr(backup_routes, "inspect_archive", _boom)
    client, _env = _client(tmp_path)
    with client:
        response = client.post(
            "/api/system/backup/inspect",
            files={"archive": ("upload.zip", b"PK\x03\x04placeholder", "application/zip")},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["reason"] == "archive_unreadable"
    assert body["message"] == "Archive could not be read"
    assert "internal detail" not in body["message"]


def test_export_endpoint_rejects_in_memory_database(tmp_path: Path) -> None:
    """TR-21 (AC1): no on-disk database yields a named 409 and no body."""
    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=":memory:",
        )
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text("storage:\n  database_path: ':memory:'\n", encoding="utf-8")
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    with TestClient(app) as client:
        response = client.get("/api/system/backup/export")
    assert response.status_code == 409
    assert response.json()["reason"] == "database_unavailable"
    assert response.content


def test_backup_endpoints_require_configured_api_key(tmp_path: Path) -> None:
    """TR-22 (SR2): an optional API key guards both export and inspect."""
    archive, _config, _config_path, _database = export_instance(tmp_path / "source", api_key=None)
    client, _env = _client(tmp_path / "app", api_key=SECRET_API_KEY)
    headers = {"X-API-Key": SECRET_API_KEY}
    with client:
        assert client.get("/api/system/backup/export").status_code == 401
        upload = {"archive": (archive.name, archive.read_bytes(), "application/zip")}
        assert client.post("/api/system/backup/inspect", files=upload).status_code == 401

        assert client.get("/api/system/backup/export", headers=headers).status_code == 200
        inspect_response = client.post("/api/system/backup/inspect", files=upload, headers=headers)
        assert inspect_response.status_code == 200
