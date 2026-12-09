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
