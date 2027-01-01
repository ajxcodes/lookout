"""Map stored media URIs to candidate filesystem paths under a storage root.

This helper lives at the package top level rather than under ``lookout.adapters``
so the leaf ``sqlite`` adapter can use it without a sibling-adapter import.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

_MEDIA_PREFIX = "/media/"


def is_within_root(path: str | Path, root: str | Path) -> bool:
    """Return True when ``path`` resolves to ``root`` or a descendant of it."""
    try:
        resolved = Path(path).resolve()
        root_resolved = Path(root).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def _resolve_contained(root: str | Path, relative: str | Path) -> Path | None:
    """Resolve ``relative`` under ``root`` and reject traversal/symlink escapes."""
    raw = str(relative).strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return None
    parts = candidate.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    try:
        root_resolved = Path(root).resolve()
        target = root_resolved
        for part in parts:
            target = target / part
            if target.is_symlink():
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved != root_resolved and root_resolved not in resolved.parents:
        return None
    return resolved


def resolve_contained_child(root: str | Path, relative: str | Path) -> Path | None:
    """Return the contained child path for ``relative`` or ``None``.

    Absolute paths, empty/``.``/``..`` components, symlinks at or below the
    root, and resolved targets outside the resolved root are all rejected.
    """
    return _resolve_contained(root, relative)


def unlink_contained(
    root: str | Path,
    relative: str | Path,
    *,
    expected_size: int | None = None,
    expected_mtime_ns: int | None = None,
) -> tuple[bool, str | None]:
    """Atomically unlink one contained file, reporting (removed, reason).

    A changed size/mtime fingerprint, a missing file, a symlink, or an escaped
    path is reported instead of deleted; errors never propagate to the caller.
    """
    target = _resolve_contained(root, relative)
    if target is None:
        return False, "unsafe_path"
    try:
        stat = target.stat()
    except OSError:
        return False, "missing"
    if not target.is_file():
        return False, "not_a_file"
    if expected_size is not None and stat.st_size != expected_size:
        return False, "changed"
    if expected_mtime_ns is not None and stat.st_mtime_ns != expected_mtime_ns:
        return False, "changed"
    try:
        os.unlink(target)
    except OSError:
        return False, "delete_failed"
    return True, None


def move_contained(
    root: str | Path,
    source_relative: str | Path,
    destination_root: str | Path,
    destination_relative: str | Path,
) -> tuple[bool, str | None]:
    """Move a contained file into a contained destination without overwriting."""
    source = _resolve_contained(root, source_relative)
    if source is None:
        return False, "unsafe_path"
    destination = _resolve_contained(destination_root, destination_relative)
    if destination is None:
        return False, "unsafe_destination"
    if not source.is_file():
        return False, "missing"
    if destination.exists():
        return False, "destination_exists"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, destination)
    except OSError:
        return False, "move_failed"
    return True, None


def media_path_candidates(uri: str | None, base_path: str | Path) -> list[Path]:
    """Return the possible filesystem paths for a stored media URI.

    ``file://`` URIs are unwrapped, absolute filesystem paths are returned
    unchanged, and relative paths are anchored to ``base_path``. HTTP-style
    ``/media/...`` URIs (as written for event clips and snapshots) are mapped
    under the storage root, trying the recorded relative path first and then the
    conventional ``events``/``snapshots``/``recordings`` locations. The result
    is ordered and deduplicated.
    """
    if not uri:
        return []

    raw = uri[7:] if uri.startswith("file://") else uri
    raw = raw.strip()
    if not raw:
        return []

    base = Path(base_path)
    path = Path(raw)

    if raw.startswith(_MEDIA_PREFIX):
        relative = raw[len(_MEDIA_PREFIX) :]
    elif path.is_absolute():
        return [path]
    else:
        relative = raw

    name = Path(relative).name
    ordered = [
        base / relative,
        base / "events" / name,
        base / "snapshots" / "events" / name,
        base / "recordings" / name,
        base / "snapshots" / name,
    ]

    candidates: list[Path] = []
    seen: set[Path] = set()
    for candidate in ordered:
        if candidate in seen:
            continue
        seen.add(candidate)
        candidates.append(candidate)
    return candidates


def media_file_size(uri: str | None, base_path: str | Path | None) -> int:
    """Return the size in bytes of the file behind ``uri``, or ``0``.

    When a storage root is supplied the URI is resolved with
    :func:`media_path_candidates`; otherwise only an existing absolute
    filesystem path (or ``file://`` URI) is considered. Symlinks, non-files,
    missing paths, and filesystem errors all yield ``0``.
    """
    if not uri:
        return 0
    candidates: list[Path]
    if base_path is not None:
        candidates = media_path_candidates(uri, base_path)
    else:
        raw = uri[7:] if uri.startswith("file://") else uri
        raw = raw.strip()
        if not raw or raw.startswith(_MEDIA_PREFIX):
            return 0
        path = Path(raw)
        if not path.is_absolute():
            return 0
        candidates = [path]
    for candidate in candidates:
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            return int(candidate.stat().st_size)
        except OSError:
            continue
    return 0


def resolve_entity_reference(
    media_root: str | Path, entity_id: str, reference: str | dict[str, Any] | None
) -> Path | None:
    """Map one stored entity reference to its filesystem path.

    This is the single resolver shared by the matcher and the API. It keeps the
    historical reference rules byte-compatible: a ``/media/...`` URI maps under
    ``media_root``, an absolute path is used as-is, a bare filename maps under
    ``<media_root>/entities/<entity_id>/``, and any ``..`` component is
    rejected. The result is not required to exist.
    """
    if not reference:
        return None
    if isinstance(reference, dict):
        reference = reference.get("path")
        if not reference:
            return None
    raw = str(reference).split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return None
    if ".." in Path(raw).parts:
        return None

    root = Path(media_root)
    if raw.startswith(_MEDIA_PREFIX):
        return root / raw[len(_MEDIA_PREFIX) :]
    path = Path(raw)
    if path.is_absolute():
        return path
    if len(path.parts) == 1:
        return root / "entities" / entity_id / path
    return root / path


def reference_crop_path(
    media_root: str | Path, entity_id: str, reference: str | dict[str, Any] | None
) -> Path | None:
    """Return the contained auto-crop sidecar path for one entity reference.

    Sidecars live under ``<media_root>/crops/<relative original path>``. The
    original path is derived through :func:`resolve_entity_reference` and must
    resolve strictly inside the media root with no symlink components or
    traversal; otherwise ``None`` is returned.
    """
    resolved = resolve_entity_reference(media_root, entity_id, reference)
    if resolved is None:
        return None
    try:
        root = Path(media_root)
        root_resolved = root.resolve()
        target = resolved.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if target != root_resolved and root_resolved not in target.parents:
        return None
    try:
        relative = target.relative_to(root_resolved)
    except ValueError:
        return None
    if not relative.parts or any(part in ("", ".", "..") for part in relative.parts):
        return None
    # Reject symlinks anywhere along the original path below the media root.
    cursor = root_resolved
    for part in relative.parts:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                return None
        except OSError:
            return None
    return _resolve_contained(root_resolved, Path("crops") / relative)


def resolve_reference_for_recognition(
    media_root: str | Path, entity_id: str, reference: str | dict[str, Any] | None
) -> Path | None:
    """Resolve the file recognition should score: crop sidecar else original."""
    crop = reference_crop_path(media_root, entity_id, reference)
    if crop is not None:
        try:
            if crop.is_file() and not crop.is_symlink():
                return crop
        except OSError:
            pass
    return resolve_entity_reference(media_root, entity_id, reference)


def unlink_reference_crop(
    media_root: str | Path, entity_id: str, reference: str | dict[str, Any] | None
) -> bool:
    """Delete a contained auto-crop sidecar if present; never raise."""
    crop = reference_crop_path(media_root, entity_id, reference)
    if crop is None:
        return False
    try:
        if not crop.is_file() or crop.is_symlink():
            return False
        crop.unlink()
        return True
    except OSError:
        return False


def reference_media_url(
    media_root: str | Path, entity_id: str, reference: str | dict[str, Any] | None
) -> str | None:
    """Return the servable ``/media/...`` URL for a reference inside the media root.

    The file must already exist and resolve inside ``media_root``; otherwise
    ``None`` is returned so callers never emit a broken URL. Because
    :func:`resolve_entity_reference` is shared with the matcher, the URL served
    here always points at the exact file the matcher reads.
    """
    resolved = resolve_entity_reference(media_root, entity_id, reference)
    if resolved is None:
        return None
    try:
        root = Path(media_root).resolve()
        target = resolved.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not target.is_file():
        return None
    if target != root and root not in target.parents:
        return None
    try:
        relative = target.relative_to(root)
    except ValueError:
        return None
    return f"{_MEDIA_PREFIX}{relative.as_posix()}"


def resolve_relative_media_path(base: str | Path, value: str | None) -> Path | None:
    """Resolve a relative media path against ``base`` with containment checks.

    Absolute paths, empty components, and ``..`` traversal are rejected. A
    leading ``/media/`` (or ``media/``) prefix is stripped first so API media
    URIs round-trip through the resolver. The resolved target must stay inside
    the resolved base; otherwise ``None`` is returned.
    """
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.startswith(_MEDIA_PREFIX):
        raw = raw[len(_MEDIA_PREFIX) :]
    elif raw.startswith("media/"):
        raw = raw[len("media/") :]
    if not raw:
        return None

    relative = Path(raw)
    if relative.is_absolute():
        return None
    parts = relative.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None

    try:
        base_resolved = Path(base).resolve()
        resolved = (base_resolved / relative).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved != base_resolved and base_resolved not in resolved.parents:
        return None
    return resolved
