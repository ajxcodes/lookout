"""Extract the real audio track of stored event media for Pass 2 classification."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from lookout.audio_probe import AudioStreamProbe, probe_audio_stream
from lookout.config.schema import TranscodeConfig
from lookout.domain.audio import MediaAudioSample, wav_duration_seconds
from lookout.media_paths import media_path_candidates
from lookout.ports.egress import MediaAudioPort

logger = logging.getLogger(__name__)

RecordAudioResolver = Callable[[str | None], bool]


class AudioTranscoder(Protocol):
    """Minimal async extraction seam so tests can inject a fake transcoder."""

    async def extract_audio(
        self,
        input_path: str,
        *,
        start_offset: float | None = None,
        duration: float | None = None,
    ) -> bytes: ...


class _SubprocessAudioTranscoder:
    """Bounded WAV extraction executed in-adapter, with ffmpeg's priority policy."""

    def __init__(self, config: TranscodeConfig) -> None:
        self.config = config

    async def _run_command(self, cmd: list[str]) -> tuple[int, bytes]:
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "start_new_session": True,
        }
        if hasattr(os, "nice") and os.name == "posix" and self.config.nice_level != 0:
            kwargs["preexec_fn"] = lambda: os.nice(self.config.nice_level)
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        stdout, _stderr = await proc.communicate()
        return proc.returncode or 0, stdout

    async def extract_audio(
        self,
        input_path: str,
        *,
        start_offset: float | None = None,
        duration: float | None = None,
    ) -> bytes:
        """Extract 16kHz mono PCM WAV audio, bounded to the requested span."""
        cmd = [self.config.ffmpeg_path, "-y"]
        if start_offset is not None:
            cmd.extend(["-ss", f"{float(start_offset):.3f}"])
        if duration is not None:
            cmd.extend(["-t", f"{float(duration):.3f}"])
        cmd.extend(
            [
                "-i",
                input_path,
                "-vn",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "wav",
                "pipe:1",
            ]
        )
        try:
            code, stdout = await self._run_command(cmd)
        except Exception:
            return b""
        if code != 0:
            return b""
        return stdout


class FfmpegMediaAudioExtractor(MediaAudioPort):
    """Bounded audio extraction from a stored clip, never past its audio track."""

    def __init__(
        self,
        transcode_config: TranscodeConfig | None = None,
        media_dir: str | Path = "./data",
        *,
        record_audio_resolver: RecordAudioResolver | None = None,
        transcoder: AudioTranscoder | None = None,
    ) -> None:
        self.config = transcode_config or TranscodeConfig()
        self.media_dir = Path(media_dir)
        self._record_audio_resolver = record_audio_resolver
        self._transcoder: AudioTranscoder = transcoder or _SubprocessAudioTranscoder(self.config)

    async def extract(
        self,
        media_uri: str,
        *,
        camera_id: str | None = None,
        start_offset: float = 0.0,
        duration: float | None = None,
    ) -> MediaAudioSample:
        """Return bounded audio bytes plus the measured audio extent."""
        if self._record_audio_resolver is not None:
            try:
                if self._record_audio_resolver(camera_id) is False:
                    return MediaAudioSample(b"", 0.0, False, "record_audio_disabled")
            except Exception:  # noqa: BLE001 - resolver failure defaults to enabled
                logger.debug("record_audio resolver failed for %s", camera_id)

        path = self._resolve_media(media_uri)
        if path is None:
            return MediaAudioSample(b"", 0.0, False, "media_unavailable")

        probe = self._probe(path)
        if not probe.has_audio:
            return MediaAudioSample(b"", 0.0, False, probe.reason or "no_audio_track")

        offset = max(0.0, float(start_offset))
        requested = None if duration is None else max(0.0, float(duration))
        if requested is None:
            requested = (
                None
                if probe.duration_seconds is None
                else max(0.0, probe.duration_seconds - offset)
            )
        elif probe.duration_seconds is not None:
            requested = min(requested, max(0.0, probe.duration_seconds - offset))
        if requested is not None and requested <= 0:
            return MediaAudioSample(b"", 0.0, False, "audio_outside_media")

        data = await self._transcoder.extract_audio(
            str(path), start_offset=offset, duration=requested
        )
        if not data:
            return MediaAudioSample(b"", 0.0, False, "audio_decode_failed")

        actual = requested if requested is not None else wav_duration_seconds(data)
        return MediaAudioSample(data, actual, True, None)

    def probe_audio_duration(self, path: Path | str) -> float | None:
        """Return the audio-track duration for manual capture metadata."""
        probe = self._probe(Path(path))
        return probe.duration_seconds if probe.has_audio else None

    def _resolve_media(self, media_uri: str) -> Path | None:
        for candidate in media_path_candidates(media_uri, self.media_dir):
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None

    def _probe(self, path: Path) -> AudioStreamProbe:
        try:
            return probe_audio_stream(path, ffprobe_path=self.config.ffprobe_path)
        except Exception:  # noqa: BLE001 - unprobeable media is an explicit state
            return AudioStreamProbe(False, None, "media_unprobeable")


async def extract_media_audio(
    extractor: FfmpegMediaAudioExtractor,
    media_uri: str,
    *,
    camera_id: str | None = None,
    start_offset: float = 0.0,
    duration: float | None = None,
) -> MediaAudioSample:
    """Small helper so callers never need ``asyncio`` plumbing for one extract."""
    return await extractor.extract(
        media_uri, camera_id=camera_id, start_offset=start_offset, duration=duration
    )


__all__ = ["FfmpegMediaAudioExtractor", "extract_media_audio"]
