"""Pure domain helpers for bounded audio analysis.

The audio contract is owned by the domain: a classifier may only ever see the
audio that exists inside an event's real media, and every analysis records the
span it actually covered. This module is stdlib-only plus
:mod:`lookout.domain.frame_window`, so the service can build spans without
importing an adapter.
"""

from __future__ import annotations

import io
import struct
import wave
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from lookout.domain.frame_window import MediaBounds, TimeWindow

_ISO_TOLERANCE_SECONDS = 0.25


class AudioSpanStatus(StrEnum):
    """Outcome of resolving the audio span that was actually analyzed."""

    ANALYZED = "audio_analyzed"
    PARTIAL = "audio_partial"
    UNAVAILABLE = "audio_unavailable"
    DISABLED = "audio_disabled"


AUDIO_ANALYZED = AudioSpanStatus.ANALYZED.value
AUDIO_PARTIAL = AudioSpanStatus.PARTIAL.value
AUDIO_UNAVAILABLE = AudioSpanStatus.UNAVAILABLE.value
AUDIO_DISABLED = AudioSpanStatus.DISABLED.value

AUDIO_UNAVAILABLE_EXPLANATIONS: dict[str, str] = {
    "no_audio_track": (
        "No audio track was found in the media (no_audio_track). Ring clips recorded "
        "without an audio stream cannot be classified as audio_unavailable; check the "
        "camera/device audio setting or record_audio toggle."
    ),
    "record_audio_disabled": "Audio recording is disabled for this camera (record_audio_disabled).",
    "audio_disabled": "Audio classification is disabled for this camera (audio_disabled).",
    "audio_classifier_disabled": (
        "The acoustic classifier is disabled (audio_classifier_disabled)."
    ),
    "media_unavailable": (
        "The event's media file is unavailable, so its audio could not be analyzed "
        "(media_unavailable)."
    ),
    "media_unprobeable": (
        "ffprobe could not read an audio stream from this media (media_unprobeable)."
    ),
    "buffer_audio_unavailable": (
        "The buffered audio for this event is unavailable (buffer_audio_unavailable)."
    ),
    "no_media": "No recorded clip or segment is available to probe yet.",
}


def explain_audio_unavailable(reason: Any) -> str | None:
    """Return the operator-facing explanation for one audio-unavailable reason."""
    if not isinstance(reason, str):
        return None
    key = reason.strip()
    if not key:
        return None
    return AUDIO_UNAVAILABLE_EXPLANATIONS.get(key)


@dataclass(frozen=True)
class MediaAudioSample:
    """Structured audio extraction result shared by the port and its adapter."""

    audio_bytes: bytes = b""
    duration_seconds: float | None = None
    has_audio: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class AudioAnalysisSpan:
    """The concrete audio span that was (or was not) analyzed.

    ``status`` stores the :class:`AudioSpanStatus` string value so the record is
    directly JSON-safe. A span is never widened past the media or the requested
    window; a shorter audio track reports ``audio_partial`` with the actual span.
    """

    status: str
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: float | None = None
    requested_duration_seconds: float | None = None
    reason: str | None = None

    def to_metadata(self) -> dict[str, Any]:
        """Render the span for event metadata with ISO times and rounded floats."""

        def _round(value: float | None) -> float | None:
            return None if value is None else round(float(value), 3)

        return {
            "status": self.status,
            "reason": self.reason,
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at is not None else None,
            "duration_seconds": _round(self.duration_seconds),
            "requested_duration_seconds": _round(self.requested_duration_seconds),
        }


def resolve_audio_span(
    *,
    window: TimeWindow | None,
    media_bounds: MediaBounds | None,
    audio_started_at: datetime | None,
    audio_duration_seconds: float | None,
    requested_duration_seconds: float | None = None,
    record_audio: bool | None = None,
    unavailable_reason: str | None = None,
    duration_unbounded: bool = False,
) -> AudioAnalysisSpan:
    """Resolve the bounded audio span for one analysis request.

    Precedence: an explicit disabled recorder wins, then an explicit unavailable
    reason, then the measured audio span clipped to BOTH the media extent and the
    requested window. The analyzed span can never exceed the media, and a window
    longer than the available audio reports ``audio_partial`` with the real span
    instead of padding the missing tail with silence.
    """
    requested = requested_duration_seconds
    if requested is None and window is not None:
        requested = window.duration_seconds

    if record_audio is False:
        return AudioAnalysisSpan(
            status=AUDIO_DISABLED,
            requested_duration_seconds=requested,
            reason="record_audio_disabled",
        )

    if unavailable_reason is not None:
        return AudioAnalysisSpan(
            status=AUDIO_UNAVAILABLE,
            requested_duration_seconds=requested,
            reason=unavailable_reason,
        )

    start = audio_started_at
    if start is None and media_bounds is not None:
        start = media_bounds.start
    if start is None:
        return AudioAnalysisSpan(
            status=AUDIO_UNAVAILABLE,
            requested_duration_seconds=requested,
            reason="media_unprobeable",
        )

    if audio_duration_seconds is None:
        # Only a Stage 1 caller blob with no readable WAV header may report an
        # analyzed span without a measured duration. Pass 2 never sets this.
        if duration_unbounded:
            return AudioAnalysisSpan(
                status=AUDIO_ANALYZED,
                started_at=start,
                ended_at=window.end if window is not None else start,
                duration_seconds=None,
                requested_duration_seconds=requested,
            )
        return AudioAnalysisSpan(
            status=AUDIO_UNAVAILABLE,
            requested_duration_seconds=requested,
            reason="media_unprobeable",
        )

    start = _as_utc(start)
    audio_end = start + timedelta(seconds=max(0.0, float(audio_duration_seconds)))
    if media_bounds is not None:
        media_start = _as_utc(media_bounds.start)
        media_end = _as_utc(media_bounds.end)
        start = max(start, media_start)
        audio_end = min(audio_end, media_end)

    analyzed_start = start
    analyzed_end = audio_end
    if window is not None:
        analyzed_start = max(analyzed_start, _as_utc(window.start))
        analyzed_end = min(analyzed_end, _as_utc(window.end))

    if analyzed_end <= analyzed_start:
        return AudioAnalysisSpan(
            status=AUDIO_UNAVAILABLE,
            requested_duration_seconds=requested,
            reason="audio_outside_window",
        )

    duration = (analyzed_end - analyzed_start).total_seconds()
    status = AUDIO_ANALYZED
    reason = None
    if requested is not None and duration + _ISO_TOLERANCE_SECONDS < requested:
        status = AUDIO_PARTIAL
        reason = "audio_shorter_than_window"

    return AudioAnalysisSpan(
        status=status,
        started_at=analyzed_start,
        ended_at=analyzed_end,
        duration_seconds=duration,
        requested_duration_seconds=requested,
        reason=reason,
    )


def media_bounds_from_metadata(metadata: Any) -> MediaBounds | None:
    """Read ``clip_started_at`` + ``clip_duration_seconds`` into media bounds."""
    if not isinstance(metadata, dict):
        return None
    start = _parse_datetime(metadata.get("clip_started_at"))
    if start is None:
        return None
    raw_duration = metadata.get("clip_duration_seconds")
    try:
        duration = float(raw_duration)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if duration <= 0:
        return None
    start = _as_utc(start)
    return MediaBounds(start=start, end=start + timedelta(seconds=duration))


def time_window_from_payload(payload: Any) -> TimeWindow | None:
    """Lenient start/end parser for a stored ``window`` payload."""
    if not isinstance(payload, dict):
        return None
    start = _parse_datetime(payload.get("start"))
    end = _parse_datetime(payload.get("end"))
    if start is None or end is None:
        return None
    start = _as_utc(start)
    end = _as_utc(end)
    if end <= start:
        return None
    try:
        extended_before = float(payload.get("extended_before", 0.0) or 0.0)
        extended_after = float(payload.get("extended_after", 0.0) or 0.0)
    except (TypeError, ValueError):
        extended_before = extended_after = 0.0
    return TimeWindow(
        start=start,
        end=end,
        extended_before=extended_before,
        extended_after=extended_after,
    )


def wav_duration_seconds(data: bytes) -> float | None:
    """Return a PCM WAV duration in seconds, or ``None`` when it cannot be read."""
    if not data:
        return None
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            rate = handle.getframerate()
            frames = handle.getnframes()
    except (wave.Error, EOFError, OSError, ValueError):
        return None
    if rate <= 0 or frames <= 0:
        return None
    return frames / float(rate)


def decode_pcm_wav(data: bytes, target_rate: int) -> tuple[list[float], float | None]:
    """Decode WAV or raw s16le audio into mono floats at ``target_rate``.

    A readable WAV header drives channel/downsample handling. Anything else is
    treated as raw little-endian signed 16-bit mono at ``target_rate``, which is
    the legacy caller-blob contract. The returned duration is measured only for a
    readable header; raw bytes report ``None`` because no media extent is known.
    """
    if not data:
        return [], None
    rate = max(1, int(target_rate))
    samples: list[float] = []
    duration: float | None = None

    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            channels = max(1, handle.getnchannels())
            width = handle.getsampwidth()
            source_rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError, OSError, ValueError):
        channels = 1
        width = 2
        source_rate = rate
        frames = data

    if width == 1:
        values = [(byte - 128) / 128.0 for byte in frames]
    elif width == 2:
        count = len(frames) // 2
        ints = struct.unpack(f"<{count}h", frames[: count * 2]) if count else ()
        values = [value / 32768.0 for value in ints]
    elif width == 4:
        count = len(frames) // 4
        ints = struct.unpack(f"<{count}i", frames[: count * 4]) if count else ()
        values = [value / 2147483648.0 for value in ints]
    else:
        return [], None

    if channels > 1:
        mixed = [
            sum(values[index : index + channels]) / channels
            for index in range(0, len(values) - channels + 1, channels)
        ]
    else:
        mixed = list(values)

    if source_rate != rate and source_rate > 0 and mixed:
        target_count = max(1, int(round(len(mixed) * rate / source_rate)))
        if target_count == 1:
            samples = [mixed[0]]
        else:
            step = (len(mixed) - 1) / (target_count - 1)
            samples = [mixed[int(round(index * step))] for index in range(target_count)]
    else:
        samples = mixed

    if source_rate > 0 and len(mixed) > 0 and frames and data[:4] == b"RIFF":
        duration = len(mixed) / float(source_rate)

    return samples, duration


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(parsed)


__all__ = [
    "AUDIO_ANALYZED",
    "AUDIO_DISABLED",
    "AUDIO_PARTIAL",
    "AUDIO_UNAVAILABLE",
    "AUDIO_UNAVAILABLE_EXPLANATIONS",
    "AudioAnalysisSpan",
    "AudioSpanStatus",
    "MediaAudioSample",
    "decode_pcm_wav",
    "explain_audio_unavailable",
    "media_bounds_from_metadata",
    "resolve_audio_span",
    "time_window_from_payload",
    "wav_duration_seconds",
]
