"""Shared fixtures/helpers for the backup and restore test suite."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from lookout.adapters.sqlite.schema import initialize_database
from lookout.backup import export_archive
from lookout.config.schema import (
    CameraConfig,
    LookoutConfig,
    NotificationTargetConfig,
    RingConfig,
    StorageConfig,
    WyzeConfig,
)

SECRET_API_KEY = "test-api-key-DO-NOT-LEAK"
SECRET_RING_TOKEN = "test-ring-refresh-DO-NOT-LEAK"
SECRET_WYZE_PASSWORD = "test-wyze-password-DO-NOT-LEAK"
SECRET_DESTINATION = "https://hooks.example/DO-NOT-LEAK"


def build_config(
    root: Path,
    *,
    system_name: str = "Backup Test",
    api_key: str | None = SECRET_API_KEY,
    ring_token: str | None = SECRET_RING_TOKEN,
    wyze_password: str | None = SECRET_WYZE_PASSWORD,
    destination: str = SECRET_DESTINATION,
) -> tuple[LookoutConfig, Path, Path]:
    data = root / "data"
    database = data / "lookout.db"
    data.mkdir(parents=True, exist_ok=True)
    (data / "events").mkdir(parents=True, exist_ok=True)
    config = LookoutConfig(
        system_name=system_name,
        api_key=api_key,
        storage=StorageConfig(base_path=str(data), database_path=str(database)),
        cameras=[
            CameraConfig(
                id="cam-1",
                name="Front Door",
                stream_url="rtsp://example.test/front",
            )
        ],
        notification_targets=[
            NotificationTargetConfig(
                name="hook",
                target_type="webhook",
                destination=destination,
            )
        ],
        ring=RingConfig(refresh_token=ring_token),
        wyze=WyzeConfig(password=wyze_password),
    )
    config_path = root / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=True),
        encoding="utf-8",
    )
    return config, config_path, database


def seed_database(database: Path, *, event_id: str = "evt-1") -> None:
    connection = sqlite3.connect(database)
    try:
        initialize_database(connection)
        connection.execute(
            "INSERT INTO camera_events (id, camera_id, timestamp, category, threat_level,"
            " summary, metrics_json, provenance_json, metadata_json, created_at, media_uri)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                "cam-1",
                "2026-12-13T00:00:00+00:00",
                "unknown_visitor",
                0,
                "backup test event",
                "{}",
                "[]",
                "{}",
                "2026-12-13T00:00:00+00:00",
                f"/media/events/{event_id}.mp4",
            ),
        )
        connection.execute(
            "INSERT INTO household_members (id, member_type, name, enrolled_faces_json,"
            " enrolled_photos_json, notification_targets_json, attributes_json,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ent-1",
                "resident",
                "Test Resident",
                "[]",
                '["/media/entities/ent-1/face.jpg"]',
                "[]",
                "{}",
                "2026-12-13T00:00:00+00:00",
                "2026-12-13T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()


def seed_media(root: Path) -> None:
    data = root / "data"
    (data / "events").mkdir(parents=True, exist_ok=True)
    (data / "events" / "evt-1.mp4").write_bytes(b"event-media")
    entity_photo = data / "entities" / "ent-1" / "face.jpg"
    entity_photo.parent.mkdir(parents=True, exist_ok=True)
    entity_photo.write_bytes(b"entity-photo")


def write_instance(root: Path, **kwargs: Any) -> tuple[LookoutConfig, Path, Path]:
    config, config_path, database = build_config(root, **kwargs)
    seed_database(database)
    seed_media(root)
    return config, config_path, database


def export_instance(
    root: Path,
    *,
    output: Path | None = None,
    include_secrets: bool = False,
    **kwargs: Any,
) -> tuple[Path, LookoutConfig, Path, Path]:
    config, config_path, database = write_instance(root, **kwargs)
    archive = export_archive(
        config_path=config_path,
        config=config,
        database_path=database,
        data_dir=root / "data",
        output_path=output or root / "backup.zip",
        include_secrets=include_secrets,
    )
    return archive, config, config_path, database


def read_members(archive: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(archive) as bundle:
        return {info.filename: bundle.read(info.filename) for info in bundle.infolist()}


def hash_entry(data: bytes) -> dict[str, Any]:
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def rewrite_archive(
    source: Path,
    target: Path,
    *,
    overrides: dict[str, bytes] | None = None,
    manifest_update: Callable[[dict[str, Any]], None] | None = None,
    extra_members: dict[str, bytes] | None = None,
    drop_members: tuple[str, ...] = (),
) -> Path:
    """Rebuild an archive, keeping per-file hashes consistent with overrides."""
    members = read_members(source)
    overrides = dict(overrides or {})
    for name, data in overrides.items():
        members[name] = data
    for name in drop_members:
        members.pop(name, None)
    manifest = json.loads(members["manifest.json"])
    files = manifest.setdefault("files", {})
    for name, data in overrides.items():
        if name in {"config.yaml", "database/lookout.db"}:
            files[name] = hash_entry(data)
            if name == "database/lookout.db":
                manifest.setdefault("database", {})["size"] = len(data)
                manifest["database"]["sha256"] = hashlib.sha256(data).hexdigest()
    if manifest_update is not None:
        manifest_update(manifest)
    members["manifest.json"] = json.dumps(manifest).encode("utf-8")
    members.update(extra_members or {})
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    return target


def mark_members_encrypted(source: Path, target: Path, names: tuple[str, ...]) -> Path:
    """Set the zip encryption flag on members, as a password-protected zip would.

    ``zipfile`` cannot write encrypted archives, so the flag bit is patched into
    both the local file header and the central directory entry.
    """
    payload = bytearray(source.read_bytes())
    wanted = set(names)
    with zipfile.ZipFile(source) as bundle:
        for name in names:
            header_offset = bundle.getinfo(name).header_offset
            flags = struct.unpack_from("<H", payload, header_offset + 6)[0]
            struct.pack_into("<H", payload, header_offset + 6, flags | 0x1)
        offset = bundle.start_dir

    remaining = set(wanted)
    while offset + 46 <= len(payload) and payload[offset : offset + 4] == b"PK\x01\x02":
        name_length, extra_length, comment_length = struct.unpack_from("<HHH", payload, offset + 28)
        name = bytes(payload[offset + 46 : offset + 46 + name_length]).decode("utf-8")
        if name in remaining:
            flags = struct.unpack_from("<H", payload, offset + 8)[0]
            struct.pack_into("<H", payload, offset + 8, flags | 0x1)
            remaining.discard(name)
        offset += 46 + name_length + extra_length + comment_length
    assert not remaining, f"could not flag members {sorted(remaining)}"
    target.write_bytes(bytes(payload))
    return target


def corrupt_member_deflate(source: Path, target: Path, name: str) -> Path:
    """Overwrite a member's deflate stream so extraction fails with zlib.error."""
    payload = bytearray(source.read_bytes())
    with zipfile.ZipFile(source) as bundle:
        header_offset = bundle.getinfo(name).header_offset
    (
        signature,
        _version,
        _flags,
        method,
        _mtime,
        _mdate,
        _crc,
        compressed_size,
        _uncompressed_size,
        name_length,
        extra_length,
    ) = struct.unpack_from("<IHHHHHIIIHH", payload, header_offset)
    assert signature == 0x04034B50, "not a local file header"
    assert method == zipfile.ZIP_DEFLATED, "member is not deflate-compressed"
    start = header_offset + 30 + name_length + extra_length
    payload[start : start + compressed_size] = b"\xff" * compressed_size
    target.write_bytes(bytes(payload))
    return target
