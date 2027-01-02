"""Regression tests proving Ring and ffmpeg paths never strip audio (#346)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from lookout.adapters.ffmpeg import FFmpegTranscoderAdapter
from lookout.adapters.ring_evm import MediaKind, MediaProbe, RingCloudMedia
from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.tempfile import TempMediaManager
from lookout.audio_probe import AudioStreamProbe
from lookout.config.schema import RingConfig, TranscodeConfig

_ROOT = Path(__file__).parents[1]
_AUDIO_MP4 = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    b"\x00\x00\x00\x08moov"
    b"\x00\x00\x00\x08soun"
    b"\x00\x00\x00\x08mp4a" + b"\x00" * 128
)


def test_ring_bridge_stream_output_keeps_audio() -> None:
    """TR-13: the ring_bridge live stream encodes AAC audio and copies video."""
    bridge = (_ROOT / "src/lookout/adapters/ring_bridge/index.mjs").read_text(encoding="utf-8")
    stream_block = bridge.split("streamVideo(", 1)[1].split("});", 1)[0]
    assert '"-an"' not in stream_block
    assert '"-c:a"' in stream_block and '"aac"' in stream_block
    assert '"-c:v"' in stream_block and '"copy"' in stream_block


@pytest.mark.asyncio
async def test_ring_cloud_download_preserves_audio_bytes_verbatim(tmp_path: Path) -> None:
    """TR-14: validated cloud MP4 bytes are written untouched with no remux."""
    media = RingCloudMedia(
        url="https://ring.example/media/evt-1.mp4",
        manifest_id="manifest-1",
        file_type="video/mp4",
        file_family="cloud",
        is_e2ee=False,
    )

    class _FakeEvm:
        async def fetch_media(self, requested: Any) -> MediaProbe:
            assert requested is media
            return MediaProbe(kind=MediaKind.MP4, content_type="video/mp4", content=_AUDIO_MP4)

    class _NoLiveClipManager:
        def __init__(self) -> None:
            self.clip_calls: list[tuple[str, float]] = []

        async def clip(self, camera_id: str, duration_seconds: float) -> bytes:
            self.clip_calls.append((camera_id, duration_seconds))
            raise AssertionError("cloud MP4 must be preferred over live/remux")

    manager = _NoLiveClipManager()
    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token="tok", evm_history=True),
        stream_manager=manager,  # type: ignore[arg-type]
        evm_client=_FakeEvm(),
        temp_manager=TempMediaManager(preferred_temp_dir=str(tmp_path)),
    )
    adapter._cache_evm_media("evt-1", media)

    path = await adapter.record_event_clip("front_door", "evt-1")

    assert Path(path).read_bytes() == _AUDIO_MP4
    assert manager.clip_calls == []


@pytest.mark.asyncio
async def test_ring_h264_fallback_keeps_audio_producer() -> None:
    """TR-15: the ensure_stream fallback advertises an AAC audio producer."""
    registered: list[tuple[str, str]] = []

    class _Manager:
        def set_ring_refresh_token(self, token: str) -> None:
            self.token = token

        async def ensure_stream(self, name: str, source: str) -> None:
            registered.append((name, source))

    adapter = RingNativeAdapter(
        config=RingConfig(refresh_token="tok"),
        stream_manager=_Manager(),  # type: ignore[arg-type]
    )

    await adapter.ensure_h264_stream("front_door")

    assert registered
    assert "#video=h264#audio=aac" in registered[0][1]


class _Proc:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return (b"", b"")


@pytest.mark.asyncio
async def test_ffmpeg_normalize_remux_and_transcode_preserve_audio(tmp_path: Path) -> None:
    """TR-16: remux/transcode map audio and copy AAC instead of re-encoding."""
    adapter = FFmpegTranscoderAdapter(
        config=TranscodeConfig(
            use_stream_copy=True,
            hwaccel="none",
            nice_level=0,
            temp_dir=str(tmp_path),
        )
    )
    input_file = tmp_path / "in.mp4"
    input_file.write_bytes(b"fake-mp4")

    with (
        patch(
            "lookout.adapters.ffmpeg.probe_audio_stream",
            return_value=AudioStreamProbe(True, 5.0, None, "aac", 48000),
        ),
        patch("asyncio.create_subprocess_exec", return_value=_Proc()),
    ):
        await adapter.normalize_mp4(str(input_file), str(tmp_path / "remux.mp4"))
        remux = " ".join(adapter.last_command)
        assert "-c copy" in remux
        assert "-map 0:v:0?" in remux and "-map 0:a:0?" in remux

        adapter.config.use_stream_copy = False
        await adapter.normalize_mp4(str(input_file), str(tmp_path / "aac.mp4"))
        transcode = " ".join(adapter.last_command)
        assert "-map 0:v:0?" in transcode and "-map 0:a:0?" in transcode
        assert "-c:a copy" in transcode
        assert "-an" not in transcode.split()

    with (
        patch(
            "lookout.adapters.ffmpeg.probe_audio_stream",
            return_value=AudioStreamProbe(True, 5.0, None, "opus", 48000),
        ),
        patch("asyncio.create_subprocess_exec", return_value=_Proc()),
    ):
        await adapter.normalize_mp4(str(input_file), str(tmp_path / "opus.mp4"))
        other = " ".join(adapter.last_command)
        assert "-c:a aac" in other

    with (
        patch(
            "lookout.adapters.ffmpeg.probe_audio_stream",
            return_value=AudioStreamProbe(False, None, "no_audio_track"),
        ),
        patch("asyncio.create_subprocess_exec", return_value=_Proc()),
    ):
        await adapter.normalize_mp4(str(input_file), str(tmp_path / "silent.mp4"))
        silent = " ".join(adapter.last_command)
        assert "-an" in silent.split()
        assert "-c:a" not in silent
