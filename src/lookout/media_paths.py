"""Map stored media URIs to candidate filesystem paths under a storage root.

This helper lives at the package top level rather than under ``lookout.adapters``
so the leaf ``sqlite`` adapter can use it without a sibling-adapter import.
"""

from __future__ import annotations

from pathlib import Path

_MEDIA_PREFIX = "/media/"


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


def resolve_entity_reference(
    media_root: str | Path, entity_id: str, reference: str | None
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


def reference_media_url(
    media_root: str | Path, entity_id: str, reference: str | None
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
