"""Best-effort MP4 clip frame extraction for the Pass 2 story pass."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_SOI = b"\xff\xd8"
_EOI = b"\xff\xd9"


def split_jpeg_stream(payload: bytes) -> list[bytes]:
    """Split a concatenated MJPEG stream into individual JPEG frames.

    Trailing garbage and unterminated frames are ignored rather than raising.
    """
    frames: list[bytes] = []
    cursor = 0
    while True:
        start = payload.find(_SOI, cursor)
        if start < 0:
            break
        end = payload.find(_EOI, start + len(_SOI))
        if end < 0:
            break
        frames.append(payload[start : end + len(_EOI)])
        cursor = end + len(_EOI)
    return frames


class ClipFrameExtractor:
    """Decode evenly-spaced JPEG frames from a stored clip using ffmpeg."""

    def __init__(
        self,
        ffmpeg_path: str = "ffmpeg",
        timeout_seconds: float = 20.0,
        *,
        ffprobe_path: str | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path or "ffmpeg"
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.ffprobe_path = ffprobe_path or self._derive_ffprobe(self.ffmpeg_path)

    @staticmethod
    def _derive_ffprobe(ffmpeg_path: str) -> str:
        name = Path(ffmpeg_path).name
        if name.startswith("ffmpeg"):
            return str(Path(ffmpeg_path).with_name(name.replace("ffmpeg", "ffprobe", 1)))
        return "ffprobe"

    @property
    def available(self) -> bool:
        """Whether the configured ffmpeg binary can be found."""
        return shutil.which(self.ffmpeg_path) is not None

    def probe_duration(self, path: str | Path) -> float | None:
        """Return the clip duration in seconds, or ``None`` when it cannot be read."""
        try:
            completed = subprocess.run(
                [
                    self.ffprobe_path,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "json",
                    str(path),
                ],
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Clip duration probe failed for %s: %s", path, exc)
            return None
        if completed.returncode != 0:
            logger.debug(
                "Clip duration probe failed for %s (code %s)",
                path,
                completed.returncode,
            )
            return None
        try:
            payload = json.loads(completed.stdout.decode("utf-8", errors="replace") or "{}")
            duration = float(payload["format"]["duration"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return duration if duration > 0 else None

    def extract(
        self,
        path: str | Path,
        *,
        count: int = 12,
        start_offset: float | None = None,
        duration: float | None = None,
    ) -> list[bytes]:
        """Extract up to ``count`` frames from a clip, returning ``[]`` on failure."""
        source = Path(path)
        if not source.is_file() or count <= 0:
            return []

        span = duration if duration is not None and duration > 0 else self.probe_duration(source)
        if span is None or span <= 0:
            span = 10.0
        start = max(0.0, float(start_offset or 0.0))
        fps = max(0.01, float(count) / span)
        command = [self.ffmpeg_path, "-hide_banner", "-loglevel", "error"]
        if start > 0:
            command += ["-ss", f"{start:.3f}"]
        command += [
            "-i",
            str(source),
            "-t",
            f"{span:.3f}",
            "-vf",
            f"fps={fps:.6f}",
            "-frames:v",
            str(int(count)),
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Clip frame extraction failed for %s: %s", path, exc)
            return []
        if completed.returncode != 0:
            logger.debug(
                "Clip frame extraction failed for %s (code %s)", path, completed.returncode
            )
            return []
        return split_jpeg_stream(completed.stdout)
