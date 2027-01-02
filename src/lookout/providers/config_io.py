"""Atomic, owner-only configuration writes with timestamped backups.

Credential rotation and logout must never leave a partially written
``config.yaml`` behind, and the backup (which contains secret material) must
stay mode ``0600``.  This module is the single implementation of that pattern
shared by the auth service, the credential store and camera removal.

Provider credential flows use the section-scoped ``provider_patch`` mode so a
rotation writes only the rotated provider's fields and leaves every other
top-level block byte-for-byte intact.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

MAX_CONFIG_BACKUPS = 10


class ConfigWriteError(RuntimeError):
    """Raised when a section-scoped write cannot safely read the existing file."""


_PROVIDER_CREDENTIAL_FIELDS: dict[str, tuple[str, ...]] = {
    "wyze": (
        "email",
        "password",
        "auth_token",
        "refresh_token",
        "user_id",
        "key_id",
        "api_key",
    ),
    "ring": ("email", "auth_token", "refresh_token", "session_id"),
}
_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s|$)")


def _parse_config_document(text: str, path: Path) -> dict[str, Any]:
    """Parse ``text`` as a YAML mapping, refusing anything else."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigWriteError(
            f"Existing configuration at {path} is not valid YAML: {exc}"
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigWriteError(f"Existing configuration at {path} is not a YAML mapping")
    return data


def _read_config_document(path: Path) -> dict[str, Any]:
    """Read and parse the YAML mapping at ``path``."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigWriteError(f"Could not read existing configuration at {path}: {exc}") from exc
    return _parse_config_document(text, path)


def _split_top_level_blocks(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split ``text`` into its preamble and raw top-level ``key:`` blocks."""
    preamble: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    current_key: str | None = None
    current_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        match = _TOP_LEVEL_KEY_RE.match(line)
        if match is not None:
            if current_key is not None:
                blocks.append((current_key, current_lines))
            current_key = match.group(1)
            current_lines = [line]
        elif current_key is not None:
            current_lines.append(line)
        else:
            preamble.append(line)
    if current_key is not None:
        blocks.append((current_key, current_lines))

    normalized: list[tuple[str, str]] = []
    for key, lines in blocks:
        block = "".join(lines)
        if not block.endswith("\n"):
            block += "\n"
        normalized.append((key, block))
    return "".join(preamble), normalized


def _splice_preserved_blocks(new_text: str, old_text: str, preserved: Iterable[str]) -> str:
    """Re-emit ``new_text`` but substitute raw old blocks for ``preserved`` keys."""
    old_preamble, old_blocks = _split_top_level_blocks(old_text)
    new_preamble, new_blocks = _split_top_level_blocks(new_text)
    preserved_set = set(preserved)
    old_map = dict(old_blocks)

    parts: list[str] = [new_preamble or old_preamble]
    new_keys: set[str] = set()
    for key, block in new_blocks:
        new_keys.add(key)
        if key in preserved_set and key in old_map:
            parts.append(old_map[key])
        else:
            parts.append(block)

    appended: set[str] = set()
    for key, block in old_blocks:
        if key in preserved_set and key not in new_keys and key not in appended:
            parts.append(block)
            appended.add(key)
    return "".join(parts)


def merge_missing_provider_credentials(
    config: Any, config_path: str | Path | None
) -> dict[str, list[str]]:
    """Copy provider credential fields present only on disk onto ``config`` (None-only).

    Never overwrites a non-``None`` in-memory value and never touches
    ``logged_out``.  Returns ``{provider: [hydrated_fields]}`` for logging and
    tests.  Raises :class:`ConfigWriteError` when the existing file cannot be
    read or parsed.
    """
    if config is None or config_path is None:
        return {}
    path = Path(config_path)
    if not path.exists():
        return {}
    document = _read_config_document(path)
    hydrated: dict[str, list[str]] = {}
    for provider, fields in _PROVIDER_CREDENTIAL_FIELDS.items():
        section = getattr(config, provider, None)
        if section is None:
            continue
        disk_section = document.get(provider)
        if not isinstance(disk_section, dict):
            continue
        for field in fields:
            if getattr(section, field, None) is not None:
                continue
            disk_value = disk_section.get(field)
            if disk_value is None:
                continue
            setattr(section, field, disk_value)
            hydrated.setdefault(provider, []).append(field)
    return hydrated


def backup_path_for(config_path: str | Path, stamp: str | None = None) -> Path:
    """Return a timestamped backup path next to ``config_path``."""
    path = Path(config_path)
    if stamp is None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return path.with_name(f"{path.name}.bak.{stamp}")


def prune_config_backups(config_path: str | Path, keep: int = MAX_CONFIG_BACKUPS) -> list[Path]:
    """Keep only the newest ``keep`` ``config.yaml.bak.*`` files, removing the rest.

    Backup names embed a lexicographically sortable UTC timestamp suffix, so
    sorting by filename descending yields newest-first.  Returns the paths that
    were removed; unlink failures are logged and skipped.
    """
    path = Path(config_path)
    try:
        keep_count = max(0, int(keep))
    except (TypeError, ValueError):
        keep_count = MAX_CONFIG_BACKUPS
    try:
        backups = sorted(
            (
                candidate
                for candidate in path.parent.glob(f"{path.name}.bak.*")
                if candidate.is_file() and not candidate.is_symlink()
            ),
            key=lambda candidate: candidate.name,
            reverse=True,
        )
    except OSError as exc:
        logger.warning("Could not list config backups for %s: %s", path, exc)
        return []
    removed: list[Path] = []
    for candidate in backups[keep_count:]:
        try:
            candidate.unlink()
        except OSError as exc:
            logger.warning("Could not remove old config backup %s: %s", candidate, exc)
            continue
        removed.append(candidate)
    return removed


def _preserve_disk_secrets(document: dict[str, Any], path: Path) -> dict[str, Any]:
    """Fill ``None`` provider credentials from disk (default-mode safety net)."""
    try:
        disk_document = _read_config_document(path)
    except ConfigWriteError as exc:
        logger.warning("Could not read existing config at %s; writing full document: %s", path, exc)
        return document
    for provider, fields in _PROVIDER_CREDENTIAL_FIELDS.items():
        memory_section = document.get(provider)
        disk_section = disk_document.get(provider)
        if not isinstance(memory_section, dict) or not isinstance(disk_section, dict):
            continue
        for field in fields:
            if memory_section.get(field) is None and disk_section.get(field) is not None:
                memory_section[field] = disk_section[field]
    return document


def read_config_document(path: str | Path) -> dict[str, Any]:
    """Read and parse the YAML mapping at ``path``.

    Raises :class:`ConfigWriteError` when the file cannot be read or is not a
    YAML mapping, so callers can refuse to overwrite rather than clobber it.
    """
    return _read_config_document(Path(path))


def _atomic_replace(path: Path, data: str) -> Path | None:
    """Atomically replace ``path`` with ``data`` and return the backup path.

    The temporary file and the eventual ``config.yaml`` stay owner-only, and a
    failed replace restores the previous file from its backup.
    """
    backup: Path | None = None
    if path.exists():
        backup = backup_path_for(path)
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        if backup is not None and backup.exists():
            os.replace(backup, path)
        raise
    prune_config_backups(path)
    return backup


def atomic_write_document(
    document: Mapping[str, Any],
    config_path: str | Path,
    *,
    preserved_blocks: Iterable[str] = (),
) -> Path | None:
    """Atomically write a merged configuration document.

    ``document`` already contains the on-disk secrets the caller chose to
    preserve, so this deliberately bypasses ``_preserve_disk_secrets``.  When
    ``preserved_blocks`` is supplied, those top-level YAML blocks are copied
    byte-for-byte from the existing file.
    """
    path = Path(config_path)
    data = yaml.safe_dump(dict(document), sort_keys=False)
    preserved = list(preserved_blocks)
    if preserved and path.exists():
        try:
            old_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigWriteError(
                f"Could not read existing configuration at {path}: {exc}"
            ) from exc
        data = _splice_preserved_blocks(data, old_text, preserved)

    path.parent.mkdir(parents=True, exist_ok=True)
    return _atomic_replace(path, data)


def atomic_write_config(
    config: Any,
    config_path: str | Path,
    *,
    provider_patch: Mapping[str, Mapping[str, Any]] | None = None,
) -> Path | None:
    """Atomically persist ``config`` to ``config_path``.

    With ``provider_patch`` the write is section-scoped: only the named
    provider sections are re-serialized, and every other top-level block is
    copied byte-for-byte from the existing file.  Without it the whole model is
    written, with on-disk provider credentials preserved when memory holds
    ``None``.

    Returns the backup path (when a pre-existing file was backed up), or
    ``None`` when no backup was necessary.  On any failure the previous file
    is restored from the backup before the exception is re-raised.
    """
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    document = config.model_dump(mode="json")
    old_text: str | None = None
    if provider_patch is not None:
        old_document: dict[str, Any] | None = None
        if path.exists():
            try:
                old_text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ConfigWriteError(
                    f"Could not read existing configuration at {path}: {exc}"
                ) from exc
            old_document = _parse_config_document(old_text, path)
        for section, fields in provider_patch.items():
            base: Any
            if old_document is not None and isinstance(old_document.get(section), dict):
                base = old_document[section]
            else:
                base = document.get(section) or {}
            document[section] = {**base, **fields}
        data = yaml.safe_dump(document, sort_keys=False)
        if old_text is not None:
            _preamble, old_blocks = _split_top_level_blocks(old_text)
            preserved = [key for key, _ in old_blocks if key not in provider_patch]
            data = _splice_preserved_blocks(data, old_text, preserved)
    else:
        if path.exists():
            document = _preserve_disk_secrets(document, path)
        data = yaml.safe_dump(document, sort_keys=False)

    return _atomic_replace(path, data)


def atomic_write_text(path: str | Path, text: str, mode: int = 0o600) -> Path:
    """Atomically replace ``path`` with ``text``, owner-only by default.

    Uses a same-directory temporary file so ``os.replace`` is atomic.  On any
    failure the temporary file is removed and the previous file is left intact.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def rollback_config(backup: str | Path | None, config_path: str | Path) -> bool:
    """Restore ``config_path`` from ``backup`` (best effort)."""
    path = Path(config_path)
    if backup is None:
        return False
    source = Path(backup)
    if not source.exists():
        return False
    os.replace(source, path)
    return True
