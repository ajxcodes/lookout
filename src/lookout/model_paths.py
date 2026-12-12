"""Shared model-path resolution for the local inference adapters.

This helper lives at the package top level so the vision detector and the audio
classifier resolve configured model files through one implementation without an
adapter-to-adapter sibling import.
"""

from __future__ import annotations

import os
from pathlib import Path

from lookout.storage_paths import resolve_data_root


def resolve_model_path(model_path: str) -> Path:
    """Resolve a configured model path against env dirs, cwd, and the repo root."""
    candidate = Path(model_path)
    if candidate.is_absolute():
        return candidate

    name = candidate.name
    candidates: list[Path] = []
    model_dir = os.environ.get("LOOKOUT_MODEL_DIR")
    if model_dir:
        candidates.append(Path(model_dir) / name)
    data_dir = os.environ.get("LOOKOUT_DATA_DIR")
    if data_dir:
        candidates.append(Path(data_dir) / "models" / name)
    candidates.append(resolve_data_root() / "models" / name)
    candidates.append(Path.cwd() / candidate)
    candidates.append(Path(__file__).resolve().parents[2] / candidate)

    for option in candidates:
        if option.exists():
            return option
    return candidates[0]
