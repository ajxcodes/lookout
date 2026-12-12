"""Attach real camera audio to frame-encoded event clips.

Buffered/event clips are encoded from JPEG frames and carry no audio track. This
module is the one place that knows how to mux the matching continuous-recording
segment audio onto such a clip, verifying the result before replacing the file.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from lookout.adapters.recordings_index import collect_segments
from lookout.domain.frame_window import TimeWindow

logger = logging.getLogger(__name__)

Runner = Callable[..., Any]


@dataclass(frozen=True)
class AudioStreamProbe:
    """Whether a media file has an audio track and its duration."""

    has_audio: bool
    duration_seconds: float | None = None
    reason: str | None = None


@dataclass(frozen=True)
class AudioMuxResult:
    """Outcome of muxing segment audio onto one clip."""

    ok: bool
    reason: str | None = None
    duration_seconds: float | None = None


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


class ClipAudioMuxer:
    """Mux continuous-segment audio onto a silent frame-encoded clip."""

    def __init__(
        self,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        *,
        runner: Runner | None = None,
        segment_seconds: int = 60,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self._runner = runner
        self.segment_seconds = max(1, int(segment_seconds))
        self.timeout_seconds = float(timeout_seconds)

    def find_segments(
        self, storage_base: str | Path, camera_id: str, window: TimeWindow
    ) -> list[tuple[Path, datetime]]:
        """Return the continuous segments overlapping ``window``, sorted by start."""
        base = Path(storage_base)
        try:
            spans = collect_segments(
                base, camera_id=camera_id, segment_seconds=self.segment_seconds
            )
        except Exception:  # noqa: BLE001 - index scanning is best effort
            return []
        matched: list[tuple[Path, datetime]] = []
        for span in spans:
            if span.end < window.start or span.start > window.end:
                continue
            matched.append((base / span.path, span.start))
        matched.sort(key=lambda item: item[1])
        return matched

    def mux(
        self,
        video_path: Path | str,
        window: TimeWindow,
        segments: Sequence[tuple[Path, datetime]],
        *,
        output_path: Path | None = None,
    ) -> AudioMuxResult:
        """Mux the supplied segment audio onto ``video_path`` in place."""
        target = Path(video_path)
        ordered = [(Path(path), start) for path, start in segments]
        if not ordered:
            return AudioMuxResult(False, "buffer_audio_unavailable")

        tmp = output_path or target.with_name(f"{target.stem}.audio{target.suffix}")
        try:
            return self._mux_into(target, tmp, window, ordered)
        except Exception as exc:  # noqa: BLE001 - audio is additive, never fatal
            logger.debug("Buffer audio mux failed for %s: %s", target, exc)
            _unlink(tmp)
            return AudioMuxResult(False, "audio_mux_failed")

    def _mux_into(
        self,
        target: Path,
        tmp: Path,
        window: TimeWindow,
        segments: Sequence[tuple[Path, datetime]],
    ) -> AudioMuxResult:
        run = self._runner or subprocess.run
        cmd: list[str] = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(target),
        ]
        filters: list[str] = []
        labels: list[str] = []
        for index, (path, start) in enumerate(segments):
            next_start = segments[index + 1][1] if index + 1 < len(segments) else window.end
            overlap_start = max(window.start, start)
            overlap_end = min(window.end, next_start)
            if overlap_end <= overlap_start:
                continue
            offset = max(0.0, (overlap_start - start).total_seconds())
            duration = (overlap_end - overlap_start).total_seconds()
            cmd.extend(
                [
                    "-ss",
                    f"{offset:.3f}",
                    "-t",
                    f"{duration:.3f}",
                    "-i",
                    str(path),
                ]
            )
            stream_index = len(filters) + 1
            label = f"a{len(filters) + 1}"
            filters.append(
                f"[{stream_index}:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS[{label}]"
            )
            labels.append(label)
        if not filters:
            return AudioMuxResult(False, "buffer_audio_unavailable")

        if len(labels) == 1:
            filter_complex = filters[0].replace("[a1]", "[a]")
            labels = ["a"]
        else:
            joined = "".join(f"[{label}]" for label in labels)
            filter_complex = ";".join(filters) + f";{joined}concat=n={len(labels)}:v=0:a=1[a]"
            labels = ["a"]

        cmd.extend(
            [
                "-filter_complex",
                filter_complex,
                "-map",
                "0:v:0",
                "-map",
                f"[{labels[0]}]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-shortest",
                "-movflags",
                "+faststart",
                "-y",
                str(tmp),
            ]
        )
        completed = run(cmd, capture_output=True, timeout=self.timeout_seconds, check=False)
        if getattr(completed, "returncode", 1) != 0:
            _unlink(tmp)
            return AudioMuxResult(False, "audio_mux_failed")

        probe = probe_audio_stream(tmp, ffprobe_path=self.ffprobe_path)
        if not probe.has_audio:
            _unlink(tmp)
            return AudioMuxResult(False, probe.reason or "no_audio_track")
        try:
            os.replace(tmp, target)
        except OSError:
            _unlink(tmp)
            return AudioMuxResult(False, "audio_mux_failed")
        return AudioMuxResult(True, None, probe.duration_seconds)


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


__all__ = [
    "AudioMuxResult",
    "AudioStreamProbe",
    "ClipAudioMuxer",
    "probe_audio_stream",
]
