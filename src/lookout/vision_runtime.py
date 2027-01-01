"""Shared CPU-only ONNX runtime helpers for local identity recognition.

The identity models (face detection, face embedding, and visual photo
embeddings) intentionally run on CPU only with a single intra/inter-op thread
and the CPU memory arena disabled so they stay within the Intel Core
i5-3339Y (AVX1-only, 8 GB RAM) budget. Nothing in this module raises into
callers: missing weights, a missing optional runtime, or a load failure are all
reported as stable reason strings.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from lookout.model_paths import resolve_model_path
from lookout.storage_paths import resolve_data_root

CPU_PROVIDER = "CPUExecutionProvider"
DEFAULT_MAX_PIXELS = 24_000_000


class _FallbackSessionOptions:
    """Minimal SessionOptions stand-in when only an injected factory is used."""

    intra_op_num_threads: int = 0
    inter_op_num_threads: int = 0
    enable_cpu_mem_arena: bool = True


def resolve_model_directory(environ: Mapping[str, str] | None = None) -> Path:
    """Return the ordered model directory used by :func:`resolve_model_path`."""
    env = os.environ if environ is None else environ
    model_dir = (env.get("LOOKOUT_MODEL_DIR") or "").strip()
    if model_dir:
        return Path(model_dir)
    data_dir = (env.get("LOOKOUT_DATA_DIR") or "").strip()
    if data_dir:
        return Path(data_dir) / "models"
    return resolve_data_root(env) / "models"


def model_file_status(path: str) -> dict[str, Any]:
    """Report the configured/resolved path and existence of one model file."""
    raw = str(path or "")
    resolved = resolve_model_path(raw) if raw else None
    return {
        "configured": raw,
        "resolved": str(resolved) if resolved is not None else None,
        "exists": bool(resolved is not None and resolved.is_file()),
    }


def create_cpu_session(
    model_path: str | Path,
    *,
    session_factory: Callable[..., Any] | None = None,
) -> tuple[Any | None, str | None]:
    """Create a CPU-only single-thread ONNX session without raising.

    Returns ``(session, None)`` on success or ``(None, reason)`` with one of
    ``model_format_unsupported``, ``model_not_found``, ``onnxruntime_unavailable``,
    or ``model_load_failed``.
    """
    raw = str(model_path)
    if not raw.lower().endswith(".onnx"):
        return None, "model_format_unsupported"

    try:
        resolved = resolve_model_path(raw)
    except Exception:  # noqa: BLE001 - path resolution is best effort
        return None, "model_not_found"

    try:
        exists = resolved.is_file()
    except OSError:
        exists = False
    if not exists:
        return None, "model_not_found"

    ort: Any = None
    if session_factory is None:
        try:
            import importlib.util

            if importlib.util.find_spec("numpy") is None:
                return None, "onnxruntime_unavailable"
            import onnxruntime as ort_module

            ort = ort_module
            session_factory = ort.InferenceSession
        except Exception:  # noqa: BLE001 - optional runtime may be absent
            return None, "onnxruntime_unavailable"

    options: Any
    if ort is not None:
        try:
            options = ort.SessionOptions()
        except Exception:  # noqa: BLE001 - fall back to a lightweight options object
            options = _FallbackSessionOptions()
    else:
        try:
            import onnxruntime as ort_module

            options = ort_module.SessionOptions()
        except Exception:  # noqa: BLE001 - injected factory works without onnxruntime
            options = _FallbackSessionOptions()

    try:
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
    except Exception:  # noqa: BLE001 - options object is best effort
        pass

    try:
        session = session_factory(str(resolved), options, providers=[CPU_PROVIDER])
    except Exception:  # noqa: BLE001 - malformed weights or runtime failure
        return None, "model_load_failed"
    if session is None:
        return None, "model_load_failed"
    return session, None


def decode_rgb(image_bytes: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> Image.Image | None:
    """Decode bytes to an RGB PIL image, rejecting unreadable/oversized input."""
    if not image_bytes:
        return None
    try:
        with Image.open(BytesIO(image_bytes)) as image:
            image.load()
            if image.width <= 0 or image.height <= 0:
                return None
            if image.width * image.height > max_pixels:
                return None
            return image.convert("RGB")
    except Exception:  # noqa: BLE001 - a bad image is never evidence
        return None


def l2_normalize(vector: Sequence[float]) -> list[float]:
    """Return the L2-normalized vector, or ``[]`` when empty/zero/invalid."""
    if not vector:
        return []
    values: list[float] = []
    for item in vector:
        try:
            value = float(item)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(value):
            return []
        values.append(value)
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 0.0 or not math.isfinite(norm):
        return []
    return [value / norm for value in values]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Return clamped cosine similarity in ``0.0..1.0``; invalid input is ``0.0``."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for left, right in zip(a, b, strict=True):
        try:
            lval = float(left)
            rval = float(right)
        except (TypeError, ValueError):
            return 0.0
        if not (math.isfinite(lval) and math.isfinite(rval)):
            return 0.0
        dot += lval * rval
        norm_a += lval * lval
        norm_b += rval * rval
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    score = dot / math.sqrt(norm_a * norm_b)
    if not math.isfinite(score):
        return 0.0
    return max(0.0, min(1.0, score))


__all__ = [
    "CPU_PROVIDER",
    "cosine_similarity",
    "create_cpu_session",
    "decode_rgb",
    "l2_normalize",
    "model_file_status",
    "resolve_model_directory",
]
