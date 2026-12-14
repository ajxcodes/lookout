"""Attach real camera audio to frame-encoded event clips.

Buffered/event clips are encoded from JPEG frames and carry no audio track. This
module is the one place that knows how to mux the matching continuous-recording
segment audio onto such a clip, verifying the result before replacing the file.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from lookout.audio_probe import AudioStreamProbe, probe_audio_stream
from lookout.domain.audio import MediaAudioSample
from lookout.domain.frame_window import TimeWindow
from lookout.domain.recordings import SegmentSpan

logger = logging.getLogger(__name__)

Runner = Callable[..., Any]
SegmentSpanLookup = Callable[[Path, str, int], Sequence[SegmentSpan]]

_AUDIO_SPAN_TOLERANCE_SECONDS = 0.5
_FULL_SPAN_EPSILON_SECONDS = 0.05
_MIN_AUDIO_PIECE_SECONDS = 0.05
_PIECE_ROUNDING_SECONDS = 0.25
# Segment filenames truncate to whole seconds, so a normal first segment can
# appear up to a second after the requested window start. Anything later is
# late-starting audio and must never be shifted back to zero.
_LEADING_GAP_TOLERANCE_SECONDS = 1.0


@dataclass(frozen=True)
class AudioMuxResult:
    """Outcome of muxing segment audio onto one clip."""

    ok: bool
    reason: str | None = None
    duration_seconds: float | None = None
    partial: bool = False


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
        segment_lookup: SegmentSpanLookup | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self._runner = runner
        self.segment_seconds = max(1, int(segment_seconds))
        self.timeout_seconds = float(timeout_seconds)
        # The composition root injects the segment index; without it segment
        # discovery is simply unavailable and the clip stays silent.
        self._segment_lookup = segment_lookup

    def find_segments(
        self, storage_base: str | Path, camera_id: str, window: TimeWindow
    ) -> list[tuple[Path, datetime]]:
        """Return the continuous segments overlapping ``window``, sorted by start."""
        lookup = self._segment_lookup
        if lookup is None:
            return []
        base = Path(storage_base)
        try:
            spans = lookup(base, camera_id, self.segment_seconds)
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
        window_seconds = (window.end - window.start).total_seconds()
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
        coverage = 0.0
        coverage_known = True
        for index, (path, start) in enumerate(segments):
            next_start = segments[index + 1][1] if index + 1 < len(segments) else window.end
            overlap_start = max(window.start, start)
            overlap_end = min(window.end, next_start)
            if overlap_end <= overlap_start:
                continue
            offset = max(0.0, (overlap_start - start).total_seconds())
            duration = (overlap_end - overlap_start).total_seconds()
            if not filters:
                gap = (overlap_start - window.start).total_seconds()
                if gap > _LEADING_GAP_TOLERANCE_SECONDS:
                    # Late-starting audio must not be shifted to the clip start.
                    break
            source_probe = probe_audio_stream(path, ffprobe_path=self.ffprobe_path)
            if not source_probe.has_audio:
                # An unreadable/in-progress legacy segment breaks the contiguous
                # prefix; later segments would be misaligned if appended.
                break
            available = source_probe.duration_seconds
            if available is None:
                # Readable but of unknown length: mux the whole overlap and let
                # the output probe classify present vs partial.
                piece = duration
                coverage_known = False
            else:
                if offset >= available:
                    break
                piece = min(duration, available - offset)
                if piece <= _MIN_AUDIO_PIECE_SECONDS:
                    break
            cmd.extend(
                [
                    "-ss",
                    f"{offset:.3f}",
                    "-t",
                    f"{piece:.3f}",
                    "-i",
                    str(path),
                ]
            )
            stream_index = len(filters) + 1
            label = f"a{len(filters) + 1}"
            filters.append(
                f"[{stream_index}:a]atrim=duration={piece:.3f},asetpts=PTS-STARTPTS[{label}]"
            )
            labels.append(label)
            coverage += piece
            if available is not None and piece + _PIECE_ROUNDING_SECONDS < duration:
                # The readable audio ends inside this segment; later segments
                # would leave a misleading gap.
                break
        if not filters:
            return AudioMuxResult(False, "buffer_audio_unavailable")

        if len(labels) == 1:
            filter_complex = filters[0].replace("[a1]", "[a]")
            labels = ["a"]
        else:
            joined = "".join(f"[{label}]" for label in labels)
            filter_complex = ";".join(filters) + f";{joined}concat=n={len(labels)}:v=0:a=1[a]"
            labels = ["a"]

        full = coverage_known and coverage + _FULL_SPAN_EPSILON_SECONDS >= window_seconds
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
            ]
        )
        if full:
            # Readable coverage matches the window; a short audio tail is
            # clipped by the stream itself, not by the video.
            cmd.append("-shortest")
        else:
            # Partial path: bound the output to the clip window without
            # ``-shortest`` so a short audio track cannot truncate the video.
            cmd.extend(["-t", f"{window_seconds:.3f}"])
        cmd.extend(["-movflags", "+faststart", "-y", str(tmp)])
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
        measured = probe.duration_seconds
        if measured is None:
            partial = not full
        else:
            partial = measured + _AUDIO_SPAN_TOLERANCE_SECONDS < window_seconds
        reason = "audio_shorter_than_window" if partial else None
        return AudioMuxResult(
            True,
            reason,
            measured or coverage,
            partial=partial,
        )


async def extract_audio_for_window(
    extractor: Any,
    *,
    storage_base: Path,
    camera_id: str,
    window: TimeWindow,
    muxer: ClipAudioMuxer,
) -> MediaAudioSample | None:
    """Extract the first overlapping continuous-segment audio for an event window.

    Returns the first bounded sample that actually contains audio. Never pads
    silence and never widens past the requested window.
    """
    segments = muxer.find_segments(storage_base, camera_id, window)
    for index, (segment_path, segment_start) in enumerate(segments):
        next_start = segments[index + 1][1] if index + 1 < len(segments) else window.end
        overlap_start = max(window.start, segment_start)
        overlap_end = min(window.end, next_start)
        if overlap_end <= overlap_start:
            continue
        offset = max(0.0, (overlap_start - segment_start).total_seconds())
        duration = (overlap_end - overlap_start).total_seconds()
        if duration <= 0:
            continue
        sample: MediaAudioSample | None = await extractor.extract(
            str(segment_path),
            camera_id=camera_id,
            start_offset=offset,
            duration=duration,
        )
        if sample is not None and sample.has_audio and sample.audio_bytes:
            return sample
    return None


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


__all__ = [
    "AudioMuxResult",
    "AudioStreamProbe",
    "ClipAudioMuxer",
    "extract_audio_for_window",
    "probe_audio_stream",
]
