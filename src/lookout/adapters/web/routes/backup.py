"""REST endpoints for exporting and validating config/database archives.

There is deliberately no restore endpoint: a real restore replaces the live
SQLite file and config, so it is a documented stop-the-service CLI operation.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.background import BackgroundTask

from lookout.adapters.web.routes.cameras import _require_optional_api_key
from lookout.backup import (
    INCLUDE_SECRETS_TOKEN,
    MAX_ARCHIVE_BYTES,
    BackupError,
    export_archive,
    inspect_archive,
)

router = APIRouter(tags=["backup"])


def _error(status: int, reason: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"reason": reason, "message": message},
    )


def _cleanup(directory: str) -> None:
    shutil.rmtree(directory, ignore_errors=True)


def _database_path(config: Any) -> Path | None:
    storage = getattr(config, "storage", None) if config is not None else None
    raw = getattr(storage, "database_path", None) if storage is not None else None
    if not isinstance(raw, str) or not raw.strip() or raw.strip() == ":memory:":
        return None
    path = Path(raw).expanduser()
    if not path.is_file():
        return None
    return path


def _data_dir(request: Request, config: Any) -> Path:
    storage = getattr(config, "storage", None) if config is not None else None
    raw = getattr(storage, "base_path", None) if storage is not None else None
    if isinstance(raw, str) and raw.strip():
        return Path(raw).expanduser()
    media_dir = getattr(request.app.state, "media_dir", None)
    return Path(media_dir) if media_dir is not None else Path("./data")


@router.get("/system/backup/export")
async def export_backup(
    request: Request,
    include_secrets: bool = False,
    confirm: str | None = None,
) -> Response:
    """Stream a versioned archive; redacted unless secrets are explicitly confirmed."""
    _require_optional_api_key(request)
    if include_secrets and confirm != INCLUDE_SECRETS_TOKEN:
        return _error(
            400,
            "secrets_not_confirmed",
            f"Pass confirm={INCLUDE_SECRETS_TOKEN} to include secrets",
        )

    config = getattr(request.app.state, "config", None)
    if config is None:
        return _error(409, "config_unavailable", "No active configuration is available")
    database = _database_path(config)
    if database is None:
        return _error(
            409,
            "database_unavailable",
            "Export requires an on-disk SQLite database",
        )

    data_dir = _data_dir(request, config)
    config_path = getattr(request.app.state, "config_path", None)
    temporary_dir = tempfile.mkdtemp(prefix="lookout-backup-export-")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = Path(temporary_dir) / f"lookout-backup-{stamp}.zip"
    try:
        archive_path = await asyncio.to_thread(
            export_archive,
            config_path=config_path,
            config=config,
            database_path=database,
            data_dir=data_dir,
            output_path=output,
            include_secrets=include_secrets,
        )
    except BackupError as exc:
        shutil.rmtree(temporary_dir, ignore_errors=True)
        return _error(400, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - one named failure for the UI
        shutil.rmtree(temporary_dir, ignore_errors=True)
        return _error(500, "export_failed", str(exc))

    response = FileResponse(
        archive_path,
        media_type="application/zip",
        filename=archive_path.name,
        background=BackgroundTask(_cleanup, temporary_dir),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/system/backup/inspect")
async def inspect_backup(request: Request, archive: Annotated[UploadFile, File()]) -> Response:
    """Validate an uploaded archive and return its contents/counts report."""
    _require_optional_api_key(request)
    temporary_dir = tempfile.mkdtemp(prefix="lookout-backup-inspect-")
    target = Path(temporary_dir) / "upload.zip"
    try:
        written = 0
        with open(target, "wb") as handle:
            while True:
                chunk = await archive.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_ARCHIVE_BYTES:
                    return _error(
                        400,
                        "archive_unreadable",
                        "Uploaded archive exceeds the size cap",
                    )
                handle.write(chunk)
        try:
            report = await asyncio.to_thread(inspect_archive, target)
        except BackupError as exc:
            return _error(400, exc.code, exc.message)
        except Exception:  # noqa: BLE001 - one named failure for the UI
            return _error(400, "archive_unreadable", "Archive could not be read")
        return JSONResponse(content=report.to_dict())
    finally:
        await archive.close()
        shutil.rmtree(temporary_dir, ignore_errors=True)
