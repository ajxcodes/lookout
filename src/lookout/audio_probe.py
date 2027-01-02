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
    """Whether a media file has an audio track, its duration, and stream details."""

    has_audio: bool
    duration_seconds: float | None = None
    reason: str | None = None
    codec_name: str | None = None
    sample_rate: int | None = None


def probe_audio_stream(
    path: Path | str,
    *,
    ffprobe_path: str = "ffprobe",
    runner: Runner | None = None,
    timeout_seconds: float = 10.0,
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
        "stream=codec_type,codec_name,sample_rate,duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        completed = run(cmd, capture_output=True, timeout=float(timeout_seconds), check=False)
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
    first = streams[0] if isinstance(streams[0], dict) else {}
    duration: float | None = None
    try:
        raw_duration = first.get("duration")
        duration = float(raw_duration) if raw_duration is not None else None
    except (TypeError, ValueError, AttributeError):
        duration = None
    if duration is not None and duration <= 0:
        duration = None
    raw_codec = first.get("codec_name")
    codec_name = (
        str(raw_codec).strip() if isinstance(raw_codec, str) and raw_codec.strip() else None
    )
    raw_rate = first.get("sample_rate")
    sample_rate: int | None = None
    if raw_rate is not None:
        try:
            parsed_rate = int(float(str(raw_rate)))
            sample_rate = parsed_rate if parsed_rate > 0 else None
        except (TypeError, ValueError):
            sample_rate = None
    return AudioStreamProbe(True, duration, None, codec_name, sample_rate)


__all__ = ["AudioStreamProbe", "probe_audio_stream"]
