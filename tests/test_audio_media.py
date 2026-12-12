"""Tests for bounded media audio extraction (MediaAudioPort)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import lookout.adapters.clip_audio
import lookout.adapters.media_audio
import lookout.audio_probe
from lookout.adapters.clip_audio import AudioStreamProbe
from lookout.adapters.ffmpeg import FFmpegTranscoderAdapter
from lookout.adapters.media_audio import FfmpegMediaAudioExtractor
from lookout.config.schema import TranscodeConfig
from tests.fixtures.audio_samples import wav_bytes


@pytest.mark.asyncio
async def test_media_audio_extractor_probes_and_trims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-8: extraction is trimmed to the probed audio duration with exact offsets."""
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake-mp4")
    commands: list[list[str]] = []

    async def fake_run(cmd: list[str]) -> tuple[int, bytes, bytes]:
        commands.append(cmd)
        return 0, wav_bytes(3.0), b""

    transcoder = FFmpegTranscoderAdapter(TranscodeConfig())
    monkeypatch.setattr(transcoder, "_run_command", fake_run)

    extractor = FfmpegMediaAudioExtractor(TranscodeConfig(), tmp_path, transcoder=transcoder)

    def fake_probe(path: Any, **_kwargs: Any) -> AudioStreamProbe:
        return AudioStreamProbe(True, 12.0)

    monkeypatch.setattr("lookout.adapters.media_audio.probe_audio_stream", fake_probe)

    sample = await extractor.extract(str(media), start_offset=4.0, duration=3.0)
    assert sample.has_audio is True
    assert sample.duration_seconds == 3.0
    assert commands
    joined = " ".join(commands[0])
    assert "-ss 4.000" in joined
    assert "-t 3.000" in joined

    def no_audio(path: Any, **_kwargs: Any) -> AudioStreamProbe:
        return AudioStreamProbe(False, None, "no_audio_track")

    monkeypatch.setattr("lookout.adapters.media_audio.probe_audio_stream", no_audio)
    missing = await extractor.extract(str(media))
    assert missing.has_audio is False
    assert missing.reason == "no_audio_track"


@pytest.mark.asyncio
async def test_media_audio_extractor_reports_record_audio_disabled_without_probing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-9: a disabled per-camera or global resolver skips probing entirely."""
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake-mp4")
    probed = False
    transcoded = False

    def fail_probe(path: Any, **_kwargs: Any) -> AudioStreamProbe:
        nonlocal probed
        probed = True
        raise AssertionError("probe must not run when record_audio is disabled")

    async def fail_transcode(*_args: Any, **_kwargs: Any) -> bytes:
        nonlocal transcoded
        transcoded = True
        return b""

    monkeypatch.setattr("lookout.adapters.media_audio.probe_audio_stream", fail_probe)
    extractor = FfmpegMediaAudioExtractor(
        TranscodeConfig(),
        tmp_path,
        record_audio_resolver=lambda camera_id: False,
        transcoder=FFmpegTranscoderAdapter(TranscodeConfig()),
    )
    monkeypatch.setattr(extractor._transcoder, "extract_audio", fail_transcode)

    sample = await extractor.extract(str(media), camera_id="cam")
    assert sample.has_audio is False
    assert sample.reason == "record_audio_disabled"
    assert probed is False
    assert transcoded is False


@pytest.mark.asyncio
async def test_default_audio_transcoder_extracts_bounded_wav_without_sibling_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-278-12: default extraction runs in-adapter with the bounded command."""
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake-mp4")
    commands: list[list[str]] = []

    async def fake_run(cmd: list[str]) -> tuple[int, bytes]:
        commands.append(cmd)
        return 0, wav_bytes(3.0)

    extractor = FfmpegMediaAudioExtractor(TranscodeConfig(), tmp_path)
    monkeypatch.setattr(extractor._transcoder, "_run_command", fake_run)
    monkeypatch.setattr(
        "lookout.adapters.media_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(True, 12.0),
    )

    sample = await extractor.extract(str(media), start_offset=4.0, duration=3.0)

    assert sample.has_audio is True
    assert sample.duration_seconds == 3.0
    assert type(extractor._transcoder).__module__ == "lookout.adapters.media_audio"
    assert commands
    joined = " ".join(commands[0])
    assert "-ss 4.000" in joined
    assert "-t 3.000" in joined
    assert "pcm_s16le" in joined
    assert "pipe:1" in joined


def test_shared_audio_probe_module_is_used_by_both_audio_adapters() -> None:
    """TR-278-13: both audio adapters bind the shared, non-adapter probe module."""
    assert lookout.audio_probe.probe_audio_stream is lookout.adapters.clip_audio.probe_audio_stream
    assert lookout.audio_probe.AudioStreamProbe is lookout.adapters.media_audio.AudioStreamProbe
