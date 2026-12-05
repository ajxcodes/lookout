"""Filesystem-backed configuration persistence adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lookout.ports.egress import ConfigStorePort
from lookout.providers import config_io


class AtomicConfigStore(ConfigStorePort):
    """Persist the config model through the atomic owner-only YAML writer.

    Mirrors the historical domain behaviour: a missing path, a ``None`` config
    or a not-yet-created file is a silent no-op, so callers never create a
    config file as a side effect of an in-memory mutation.
    """

    def __init__(self, config_path: str | Path | None) -> None:
        self.config_path = Path(config_path) if config_path is not None else None

    def save(self, config: Any) -> None:
        """Atomically rewrite ``config_path`` when the file and model exist."""
        if config is None or self.config_path is None:
            return
        if not self.config_path.exists():
            return
        config_io.atomic_write_config(config, self.config_path)
