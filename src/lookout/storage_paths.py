"""Resolve Lookout storage paths under the persistent data root.

Relative storage defaults (``./data`` and ``./data/lookout.db``) are anchored to
the persistent data root so a container recreate cannot silently write event
history into the writable layer (``/app/data``). The root is selected from
``LOOKOUT_DATA_DIR``, then the container mount (``/data``) when it exists, then
the local development fallback (``./data``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from lookout.config.schema import LookoutConfig

DATA_ROOT_ENV = "LOOKOUT_DATA_DIR"
CONTAINER_DATA_ROOT = Path("/data")
LOCAL_DATA_ROOT = Path("./data")

# A leading ``data`` segment denotes the persistent root itself, so the legacy
# relative defaults ``./data`` and ``./data/lookout.db`` rebase onto the root.
_ROOT_SEGMENTS = {"data"}


def resolve_data_root(
    environ: Mapping[str, str] | None = None,
    *,
    container_root: Path | None = None,
    local_root: Path | None = None,
) -> Path:
    """Return the persistent data root for this process.

    ``LOOKOUT_DATA_DIR`` wins when it is set to a non-blank value. Otherwise the
    container mount is used when it exists as a directory, falling back to the
    local development root.
    """
    env = os.environ if environ is None else environ
    override = (env.get(DATA_ROOT_ENV) or "").strip()
    if override:
        return Path(override)

    container = CONTAINER_DATA_ROOT if container_root is None else container_root
    local = LOCAL_DATA_ROOT if local_root is None else local_root
    if container.is_dir():
        return container
    return local


def _anchor_path(value: str, root: Path) -> str:
    """Anchor a relative storage value to ``root``; pass absolutes through."""
    if value == ":memory:":
        return value
    path = Path(value).expanduser()
    if path.is_absolute():
        return str(path)

    parts = path.parts
    if parts and parts[0] in _ROOT_SEGMENTS:
        parts = parts[1:]
    if not parts:
        return str(root)
    return str(root.joinpath(*parts))


def resolve_storage_paths(
    base_path: str,
    database_path: str,
    environ: Mapping[str, str] | None = None,
    *,
    container_root: Path | None = None,
    local_root: Path | None = None,
) -> tuple[Path, str]:
    """Resolve ``base_path`` and ``database_path`` under the persistent root.

    Relative values are anchored to the root and a leading ``data`` segment is
    mapped to the root itself. Absolute values are preserved unchanged, an
    empty database path maps to ``<root>/lookout.db``, and ``":memory:"`` is
    kept as an in-memory database.
    """
    root = resolve_data_root(
        environ,
        container_root=container_root,
        local_root=local_root,
    )
    base = Path(_anchor_path(base_path, root)).expanduser()

    database = str(root / "lookout.db") if not database_path else _anchor_path(database_path, root)

    return base, database


def resolve_lookout_storage(
    config: LookoutConfig,
    environ: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> LookoutConfig:
    """Return a deep copy of ``config`` with storage paths resolved.

    The caller's config is never mutated. When both storage paths already match
    the resolved values the original object is returned unchanged.
    """
    storage = getattr(config, "storage", None)
    if storage is None:
        return config

    base, database = resolve_storage_paths(
        storage.base_path,
        storage.database_path,
        environ,
        **kwargs,
    )
    if (
        base == Path(storage.base_path).expanduser()
        and Path(database).expanduser() == Path(storage.database_path).expanduser()
    ):
        return config

    resolved_storage = storage.model_copy(
        deep=True,
        update={"base_path": str(base), "database_path": database},
    )
    model_copy = getattr(config, "model_copy", None)
    if model_copy is None:  # pragma: no cover - duck-typed test doubles
        return config
    return cast("LookoutConfig", model_copy(deep=True, update={"storage": resolved_storage}))
