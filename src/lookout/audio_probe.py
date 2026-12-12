"""Shared, adapter-free audio-stream probing for stored media files.

This module lives outside ``lookout.adapters`` so the audio adapters can share
one probe implementation without importing each other.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

Runner = Callable[..., Any]


@dataclass(frozen=True)
class AudioStreamProbe:
    """Whether a media file has an audio track and its duration."""

    has_audio: bool
    duration_seconds: float | None = None
    reason: str | None = None


def probe_audio_stream(
    path: Path | str,
    *,
    ffprobe_path: str = "ffprobe",
    runner: Runner | None = None,
) -> AudioStreamProbe:
    """Probe the first audio stream without treating a probe failure as silence."""
    run = runner or subprocess.run
    cmd = [
        ffprobe_path,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_type,duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        completed = run(cmd, capture_output=True, timeout=10.0, check=False)
    except Exception:  # noqa: BLE001 - probing is best effort
        return AudioStreamProbe(False, None, "media_unprobeable")
    if getattr(completed, "returncode", 1) != 0:
        return AudioStreamProbe(False, None, "media_unprobeable")
    raw = getattr(completed, "stdout", b"") or b""
    try:
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        payload = json.loads(text or "{}")
    except (ValueError, UnicodeDecodeError):
        return AudioStreamProbe(False, None, "media_unprobeable")
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list) or not streams:
        return AudioStreamProbe(False, None, "no_audio_track")
    duration: float | None = None
    try:
        raw_duration = streams[0].get("duration")
        duration = float(raw_duration) if raw_duration is not None else None
    except (TypeError, ValueError, AttributeError):
        duration = None
    if duration is not None and duration <= 0:
        duration = None
    return AudioStreamProbe(True, duration, None)


__all__ = ["AudioStreamProbe", "probe_audio_stream"]
