"""Deterministic audio fixtures for model-backed acoustic classification tests.

No model binary or network access is required: ``FakeYamnetModel`` returns the
scores a real YAMNet window would, and ``FakeMediaAudioPort`` records the bounds
it was asked for. WAV bytes are synthesized with the stdlib ``wave`` module.
"""

from __future__ import annotations

import io
import wave
from collections.abc import Sequence

from lookout.domain.audio import MediaAudioSample

DEFAULT_CLASS_NAMES = ("Dog", "Glass shatter", "Siren", "Gunshot, gunfire", "Speech")


def wav_bytes(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """Build a deterministic mono 16-bit PCM WAV with a readable duration."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = int(rate * seconds)
        handle.writeframes(b"\x00\x01" * frames)
    return buffer.getvalue()


class FakeYamnetModel:
    """Minimal model seam exposing ``class_names`` and ``infer``."""

    def __init__(
        self,
        scores: Sequence[float],
        class_names: Sequence[str] = DEFAULT_CLASS_NAMES,
    ) -> None:
        self._scores = list(scores)
        self.class_names = tuple(class_names)

    def infer(self, samples: Sequence[float]) -> list[list[float]]:
        return [list(self._scores)]


class ScoreByClassYamnetModel:
    """Return one row per window with the requested class scored highest."""

    def __init__(
        self,
        class_name: str,
        confidence: float,
        class_names: Sequence[str] = DEFAULT_CLASS_NAMES,
    ) -> None:
        self.class_names = tuple(class_names)
        index = self.class_names.index(class_name)
        low = (1.0 - confidence) / max(1, len(self.class_names) - 1)
        self._scores = [low] * len(self.class_names)
        self._scores[index] = confidence

    def infer(self, samples: Sequence[float]) -> list[list[float]]:
        return [list(self._scores)]


class FakeMediaAudioPort:
    """Media audio port double that records the requested extraction bounds."""

    def __init__(self, sample: MediaAudioSample) -> None:
        self.sample = sample
        self.calls: list[dict[str, object]] = []

    async def extract(
        self,
        media_uri: str,
        *,
        camera_id: str | None = None,
        start_offset: float = 0.0,
        duration: float | None = None,
    ) -> MediaAudioSample:
        self.calls.append(
            {
                "media_uri": media_uri,
                "camera_id": camera_id,
                "start_offset": start_offset,
                "duration": duration,
            }
        )
        return self.sample


class FakeTranscoder:
    """Transcoder double returning fixed WAV bytes and recording its command."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls: list[dict[str, object]] = []

    async def extract_audio(
        self,
        input_path: str,
        *,
        start_offset: float | None = None,
        duration: float | None = None,
    ) -> bytes:
        self.calls.append(
            {
                "input_path": input_path,
                "start_offset": start_offset,
                "duration": duration,
            }
        )
        return self.data
