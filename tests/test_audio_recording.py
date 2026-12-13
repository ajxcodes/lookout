"""Unit tests for audio-preserving recording configuration and media capture."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

import lookout.adapters.native_stream_manager as nsm
from lookout.adapters.clip_audio import (
    AudioMuxResult,
    AudioStreamProbe,
    ClipAudioMuxer,
    probe_audio_stream,
)
from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.go2rtc import Go2RtcAdapter
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.native_stream_manager import MediaCaptureError, NativeStreamManager
from lookout.adapters.tempfile import TempMediaManager
from lookout.adapters.web.app import _build_continuous_recorder, create_app
from lookout.config.schema import (
    CameraConfig,
    Go2RtcConfig,
    LookoutConfig,
    TranscodeConfig,
    resolve_record_audio,
)
from lookout.domain.frame_window import TimeWindow
from lookout.domain.recordings import SegmentSpan, parse_segment_start

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-frame" * 8
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2\x00\x00\x00\x08mdat" + b"\x00" * 64


def _pairs(cmd: list[str]) -> set[tuple[str, str]]:
    return set(zip(cmd, cmd[1:], strict=False))


class _FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = 0

    async def wait(self) -> int:
        self.returncode = 0
        return 0


async def _return_process(*args: Any, **kwargs: Any) -> _FakeProcess:
    return _FakeProcess()


class _Go2RtcStub:
    """Minimal go2rtc HTTP API that records every incoming request."""

    def __init__(self, *, codecs: list[str] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.streams: dict[str, str] = {}
        self.codecs = codecs
        self.clip_bytes = MP4

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "PUT" and path == "/api/streams":
            self.streams[request.url.params["name"]] = request.url.params["src"]
            return httpx.Response(200, json={})
        if request.method == "DELETE" and path == "/api/streams":
            self.streams.pop(request.url.params.get("src", ""), None)
            return httpx.Response(200, json={})
        if path == "/api/streams":
            if "src" in request.url.params:
                medias = [f"video, recvonly, {c}" for c in (self.codecs or [])]
                return httpx.Response(200, json={"producers": [{"medias": medias}]})
            return httpx.Response(200, json={name: [src] for name, src in self.streams.items()})
        if path == "/api/frame.jpeg":
            return httpx.Response(200, content=JPEG)
        if path == "/api/stream.mp4":
            return httpx.Response(200, content=self.clip_bytes)
        return httpx.Response(404)


def _manager(
    tmp_path: Any, config: LookoutConfig, stub: _Go2RtcStub
) -> tuple[NativeStreamManager, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(stub.handler))
    binary = tmp_path / "go2rtc"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    manager = NativeStreamManager(
        config=config,
        binary_path=str(binary),
        runtime_dir=tmp_path,
        client=client,
        process_factory=_return_process,
    )
    return manager, client


def _clips(stub: _Go2RtcStub) -> list[httpx.Request]:
    return [r for r in stub.requests if r.url.path == "/api/stream.mp4"]


def _mock_ffmpeg_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the host-dependent ffmpeg probe in the go2rtc manager.

    ``ensure_h264_stream`` calls ``shutil.which("ffmpeg")`` and raises when the
    binary is absent. CI runners have no ffmpeg, so patch the probe to report an
    available binary while delegating every other lookup to the real ``which``.
    This touches only the test process and is reverted by ``monkeypatch``.
    """
    real_which = shutil.which

    def fake_which(cmd: str, *args: Any, **kwargs: Any) -> str | None:
        if cmd == "ffmpeg":
            return "/usr/bin/ffmpeg"
        return real_which(cmd, *args, **kwargs)

    monkeypatch.setattr(nsm.shutil, "which", fake_which)


def test_resolve_record_audio_precedence() -> None:
    """TR-1: default, global, per-camera override and camera-id string lookups."""
    cam = type("Cam", (), {"id": "c1", "record_audio": None})()
    assert resolve_record_audio(cam, LookoutConfig()) is True
    global_off = LookoutConfig(transcode=TranscodeConfig(record_audio=False))
    assert resolve_record_audio(cam, global_off) is False

    override_off = type("Cam2", (), {"id": "c2", "record_audio": False})()
    assert resolve_record_audio(override_off, LookoutConfig()) is False

    override_on = type("Cam3", (), {"id": "c3", "record_audio": True})()
    assert resolve_record_audio(override_on, global_off) is True

    configured = LookoutConfig(
        cameras=[CameraConfig(id="c2", name="C2", stream_url="rtsp://x/c2", record_audio=False)]
    )
    assert resolve_record_audio("c2", configured) is False
    assert resolve_record_audio("unknown", configured) is True


def test_build_ffmpeg_command_includes_audio_when_enabled() -> None:
    """TR-2: audio-on command maps and AAC-encodes the microphone track."""
    recorder = ContinuousRecorderService(
        config=LookoutConfig(), cameras=[], storage_base_path="/tmp/audio-smoke"
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    joined = " ".join(cmd)
    assert "video=h264,h265&audio=all" in joined
    pairs = _pairs(cmd)
    assert ("-map", "0:v:0") in pairs
    assert ("-map", "0:a:0?") in pairs
    assert ("-c:v", "copy") in pairs
    assert ("-c:a", "aac") in pairs
    assert ("-b:a", "96k") in pairs
    assert ("-f", "segment") in pairs
    assert ("-reset_timestamps", "1") in pairs
    assert ("-strftime", "1") in pairs
    assert ("-strftime_mkdir", "1") not in pairs
    assert cmd[-1].endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")


def test_build_ffmpeg_command_omits_audio_when_disabled() -> None:
    """TR-3: audio-off command requests video only and disables audio."""
    recorder = ContinuousRecorderService(
        config=LookoutConfig(transcode=TranscodeConfig(record_audio=False)),
        cameras=[],
        storage_base_path="/tmp/audio-smoke",
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    joined = " ".join(cmd)
    assert "video=h264,h265" in joined
    assert "video=h264,h265&audio=all" not in joined
    assert "-an" in cmd
    assert "0:v:0" in cmd
    assert "0:a:0?" not in cmd
    assert "-c:a" not in cmd
    assert "96k" not in cmd
    assert ("-c:v", "copy") in _pairs(cmd)


async def test_native_stream_manager_clip_requests_all_audio_codecs(tmp_path: Any) -> None:
    """TR-4: manager clip requests mp4=all when audio is on, none when off."""
    on_stub = _Go2RtcStub()
    on_manager, on_client = _manager(tmp_path, LookoutConfig(), on_stub)
    try:
        await on_manager.start()
        await on_manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert await on_manager.clip("cam1", 10.0) == MP4
        clips = _clips(on_stub)
        assert len(clips) == 1
        assert clips[0].url.params["src"] == "cam1"
        assert clips[0].url.params["duration"] == "10"
        assert clips[0].url.params["mp4"] == "all"
    finally:
        await on_client.aclose()

    off_dir = tmp_path / "off"
    off_dir.mkdir()
    off_stub = _Go2RtcStub()
    off_config = LookoutConfig(transcode=TranscodeConfig(record_audio=False))
    off_manager, off_client = _manager(off_dir, off_config, off_stub)
    try:
        await off_manager.start()
        await off_manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert await off_manager.clip("cam1", 10.0) == MP4
        assert "mp4" not in _clips(off_stub)[0].url.params
    finally:
        await off_client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_go2rtc_record_clip_requests_all_audio_codecs(tmp_path: Any) -> None:
    """TR-5: go2rtc fallback clip requests mp4=all when audio is on."""
    route = respx.get("http://localhost:1984/api/stream.mp4").respond(200, content=MP4)
    adapter = Go2RtcAdapter(
        config=Go2RtcConfig(api_url="http://localhost:1984"),
        temp_manager=TempMediaManager(preferred_temp_dir=str(tmp_path)),
        lookout_config=LookoutConfig(),
    )
    result = await adapter.record_clip("cam_front", 10.0)
    assert result.endswith(".mp4")
    assert route.called
    params = route.calls[0].request.url.params
    assert params["src"] == "cam_front"
    assert params["duration"] == "10.0"
    assert params["mp4"] == "all"

    respx.reset()
    off_route = respx.get("http://localhost:1984/api/stream.mp4").respond(200, content=MP4)
    off_adapter = Go2RtcAdapter(
        config=Go2RtcConfig(api_url="http://localhost:1984"),
        temp_manager=TempMediaManager(preferred_temp_dir=str(tmp_path)),
        lookout_config=LookoutConfig(transcode=TranscodeConfig(record_audio=False)),
    )
    off_result = await off_adapter.record_clip("cam_front", 10.0)
    assert off_result.endswith(".mp4")
    assert "mp4" not in off_route.calls[0].request.url.params


async def test_ensure_h264_stream_includes_audio_transcode(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-6: compatibility H.264 producer keeps an AAC audio track."""
    _mock_ffmpeg_available(monkeypatch)
    stub = _Go2RtcStub()
    manager, client = _manager(tmp_path, LookoutConfig(), stub)
    try:
        await manager.start()
        await manager.ensure_h264_stream("cam1")
        puts = [r for r in stub.requests if r.method == "PUT" and r.url.path == "/api/streams"]
        assert any(r.url.params["name"] == "cam1_h264" for r in puts)
        assert any("ffmpeg:cam1#video=h264#audio=aac" in r.url.params["src"] for r in puts)
    finally:
        await client.aclose()


async def test_ensure_h264_transcode_includes_audio_transcode(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-7: cold-path H.264 transcode producer keeps an AAC audio track."""
    _mock_ffmpeg_available(monkeypatch)
    stub = _Go2RtcStub(codecs=["H265"])
    manager, client = _manager(tmp_path, LookoutConfig(), stub)
    try:
        await manager.start()
        await manager.ensure_stream("ring_cam", "ring://cam?refresh_token=secret")
        assert await manager.ensure_h264_transcode("ring_cam") is True
        puts = [r for r in stub.requests if r.method == "PUT" and r.url.path == "/api/streams"]
        assert any(r.url.params["name"] == "ring_cam_raw" for r in puts)
        expected = (
            "ffmpeg:ring_cam_raw#video=h264#audio=aac"
            "#raw=-probesize 5000000 -analyzeduration 5000000"
        )
        encoded = (
            "ffmpeg%3Aring_cam_raw%23video%3Dh264%23audio%3Daac"
            "%23raw%3D-probesize+5000000+-analyzeduration+5000000"
        )
        assert any(
            r.url.params["name"] == "ring_cam"
            and (r.url.params["src"] == expected or encoded in str(r.url))
            for r in puts
        )
    finally:
        await client.aclose()


def test_create_app_wires_record_audio_into_media_adapters() -> None:
    """TR-8: create_app passes resolved config into both clip adapters."""
    app = create_app(
        config=LookoutConfig(transcode=TranscodeConfig(record_audio=False)),
        repository=InMemoryEventRepository(),
    )
    assert app.state.native_stream_manager.record_audio is False
    assert app.state.ptz_service.video_recorder.fallback.record_audio is False

    default_app = create_app(config=LookoutConfig(), repository=InMemoryEventRepository())
    assert default_app.state.native_stream_manager.record_audio is True
    assert default_app.state.ptz_service.video_recorder.fallback.record_audio is True


@pytest.mark.asyncio
@respx.mock
async def test_snapshot_fallback_survives_audio_change(tmp_path: Any) -> None:
    """TR-9: a failed clip still falls back to a JPEG snapshot with config wired."""
    respx.get("http://localhost:1984/api/stream.mp4").respond(503)
    respx.get("http://localhost:1984/api/frame.jpeg").respond(200, content=JPEG)
    adapter = Go2RtcAdapter(
        config=Go2RtcConfig(api_url="http://localhost:1984"),
        temp_manager=TempMediaManager(preferred_temp_dir=str(tmp_path)),
        lookout_config=LookoutConfig(),
    )
    result = await adapter.record_clip("cam_front", 10.0)
    assert result.endswith(".jpg")


async def test_clip_still_rejects_non_mp4_with_audio_enabled(tmp_path: Any) -> None:
    """TR-10: MP4 and sample validation is unchanged with mp4=all present."""
    stub = _Go2RtcStub()
    manager, client = _manager(tmp_path, LookoutConfig(), stub)
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert await manager.clip("cam1", 5) == MP4
        assert _clips(stub)[0].url.params["mp4"] == "all"

        stub.clip_bytes = b"not-an-mp4"
        with pytest.raises(MediaCaptureError):
            await manager.clip("cam1", 5)

        stub.clip_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
        with pytest.raises(MediaCaptureError, match="no media samples"):
            await manager.clip("cam1", 5)
    finally:
        await client.aclose()


def test_build_ffmpeg_command_audio_enabled_uses_bookworm_safe_path() -> None:
    recorder = ContinuousRecorderService(
        config=LookoutConfig(), cameras=[], storage_base_path="/tmp/audio-smoke"
    )
    cmd = recorder.build_ffmpeg_command("cam1")
    joined = " ".join(cmd)
    assert "video=h264,h265&audio=all" in joined
    pairs = _pairs(cmd)
    assert ("-map", "0:a:0?") in pairs
    assert ("-c:a", "aac") in pairs
    assert ("-f", "segment") in pairs
    assert ("-strftime", "1") in pairs
    assert "-strftime_mkdir" not in cmd
    assert cmd[-1].endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")


class _FakeMuxer:
    """Muxer double whose command result and segment lookup are observable."""

    def __init__(self, result: AudioMuxResult | None = None) -> None:
        self.result = result or AudioMuxResult(True, None, 5.0)
        self.find_calls: list[tuple[Any, str, Any]] = []
        self.mux_calls: list[tuple[Any, Any, Any]] = []

    def find_segments(self, storage_base: Any, camera_id: str, window: Any) -> list[Any]:
        self.find_calls.append((storage_base, camera_id, window))
        return []

    def mux(self, video_path: Any, window: Any, segments: Any, **kwargs: Any) -> AudioMuxResult:
        self.mux_calls.append((video_path, window, segments))
        return self.result


class _ExplodingMuxer:
    """Muxer double that fails loudly if a disabled camera ever reaches it."""

    def find_segments(self, *_args: Any, **_kwargs: Any) -> list[Any]:
        raise AssertionError("disabled record_audio must not scan segments")

    def mux(self, *_args: Any, **_kwargs: Any) -> AudioMuxResult:
        raise AssertionError("disabled record_audio must not mux")


def test_buffer_clip_muxes_matching_segment_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-10: the mux command copies video, encodes AAC, and trims to the window."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = type(
        "W",
        (),
        {"start": start, "end": start + timedelta(seconds=5)},
    )()
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"muxed")
        return type("Completed", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(
        "lookout.adapters.clip_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(True, 5.0),
    )
    clip = tmp_path / "silent.mp4"
    segment = tmp_path / "segment.mp4"
    clip.write_bytes(b"silent")
    segment.write_bytes(b"segment")
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", runner=fake_run)

    result = muxer.mux(clip, window, [(segment, start)])

    assert result.ok is True
    assert commands
    joined = " ".join(commands[0])
    assert str(clip) in joined
    assert str(segment) in joined
    assert "-map 0:v:0" in joined
    assert "-map [a]" in joined
    assert "-c:v copy" in joined
    assert "-c:a aac" in joined
    assert "-shortest" in joined

    # The recorder persists the mux outcome on the clip info.
    def fake_subprocess_run(cmd: list[str], **_kwargs: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"fake-mp4")
        return type("Completed", (), {"returncode": 0, "stderr": b""})()

    monkeypatch.setattr("lookout.adapters.continuous_recorder.subprocess.run", fake_subprocess_run)
    monkeypatch.setattr(
        "lookout.adapters.continuous_recorder._probe_duration",
        lambda *_args, **_kwargs: 10.0,
    )
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path=str(tmp_path),
        audio_muxer=_FakeMuxer(),
    )
    anchor = datetime.now(UTC).replace(microsecond=0)
    for second in range(-5, 6):
        recorder.ingest_frame("cam1", JPEG, at=anchor + timedelta(seconds=second))

    info = recorder.clip_window_info("cam1", anchor, duration=10.0, wait_for_post=False)

    assert info is not None
    assert info.audio_status == "audio_present"
    assert info.audio_duration_seconds == 5.0


def test_record_audio_resolution_is_shared_and_visible_in_status() -> None:
    """TR-11: per-camera override wins, global applies, and status exposes it."""
    cfg = LookoutConfig(
        transcode=TranscodeConfig(record_audio=True),
        cameras=[
            CameraConfig(
                id="cam1",
                name="C1",
                stream_url="rtsp://x/1",
                continuous_recording=True,
                record_audio=False,
            ),
            CameraConfig(
                id="cam2",
                name="C2",
                stream_url="rtsp://x/2",
                continuous_recording=True,
            ),
        ],
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/audio-smoke",
        audio_muxer=_ExplodingMuxer(),
    )
    status = recorder.status()

    assert status["cam1"]["record_audio"] is False
    assert status["cam2"]["record_audio"] is True
    assert status["cam1"]["record_audio"] == resolve_record_audio("cam1", cfg)
    assert resolve_record_audio("unknown", LookoutConfig()) is True

    # A disabled camera never invokes the muxer.
    window = type(
        "W",
        (),
        {
            "start": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            "end": datetime(2026, 1, 1, 12, 0, 2, tzinfo=UTC),
        },
    )()
    audio_status, audio_reason, audio_duration = recorder._mux_buffer_audio(
        Path("/tmp/out.mp4"),
        window,
        "cam1",  # type: ignore[arg-type]
    )
    assert audio_status == "audio_disabled"
    assert audio_reason == "record_audio_disabled"
    assert audio_duration is None


def test_clip_audio_muxer_uses_injected_segment_lookup_only(tmp_path: Path) -> None:
    """TR-278-9: the muxer discovers segments only through its injected lookup."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    span = SegmentSpan(
        camera_id="cam1",
        path="continuous/cam1/seg.mp4",
        media_uri="/media/continuous/cam1/seg.mp4",
        start=start,
        end=start + timedelta(seconds=60),
        duration=60.0,
        size=3,
        mtime=0.0,
    )
    base = tmp_path
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))

    muxer = ClipAudioMuxer(segment_lookup=lambda *_args: [span])

    assert muxer.find_segments(base, "cam1", window) == [(base / "continuous/cam1/seg.mp4", start)]
    assert ClipAudioMuxer().find_segments(base, "cam1", window) == []


def test_recorder_without_injected_muxer_reports_unavailable() -> None:
    """TR-278-10: a recorder with no injected muxer keeps audio additive."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/audio-smoke",
    )
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=2))

    assert recorder._mux_buffer_audio(Path("out.mp4"), window, "cam1") == (
        "audio_unavailable",
        "buffer_audio_unavailable",
        None,
    )


def test_composition_root_wires_clip_muxer_and_segment_index(tmp_path: Path) -> None:
    """TR-278-11: the web composition root injects the muxer and segment lookup."""
    recorder = _build_continuous_recorder(
        SimpleNamespace(state=SimpleNamespace()), LookoutConfig(), tmp_path
    )

    assert isinstance(recorder._audio_muxer, ClipAudioMuxer)
    assert recorder._audio_muxer._segment_lookup is not None

    segment = tmp_path / "continuous" / "cam1" / "2026-01-01_12-00-00.mp4"
    segment.parent.mkdir(parents=True)
    segment.write_bytes(b"segment")
    start = parse_segment_start(segment.name)
    assert start is not None
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))

    assert recorder._audio_muxer.find_segments(tmp_path, "cam1", window) == [(segment, start)]


def test_build_ffmpeg_command_tags_audio_segments_as_fragmented() -> None:
    """TR-12: audio-bearing segments are fragmented so in-progress files are readable."""
    recorder = ContinuousRecorderService(
        config=LookoutConfig(), cameras=[], storage_base_path="/tmp/audio-smoke"
    )

    cmd = recorder.build_ffmpeg_command("cam1")

    assert "-segment_format" in cmd
    assert cmd[cmd.index("-segment_format") + 1] == "mp4"
    options = cmd[cmd.index("-segment_format_options") + 1]
    assert "flush_packets=1" in options
    assert "movflags=+frag_keyframe+empty_moov+default_base_moof" in options
    assert "frag_duration=250000" in options
    assert cmd[-1].endswith("continuous/cam1/%Y-%m-%d_%H-%M-%S.mp4")


def test_build_ffmpeg_command_without_audio_keeps_plain_segments() -> None:
    """TR-13: the audio-off segment path is unchanged."""
    recorder = ContinuousRecorderService(
        config=LookoutConfig(transcode=TranscodeConfig(record_audio=False)),
        cameras=[],
        storage_base_path="/tmp/audio-smoke",
    )

    cmd = recorder.build_ffmpeg_command("cam1")

    assert "-an" in cmd
    assert "-segment_format" not in cmd
    assert "-segment_format_options" not in cmd


def test_clip_audio_mux_reports_partial_audio_without_truncating_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-14: shorter readable audio is reported partial and is not padded."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"muxed")
        return type("Completed", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(
        "lookout.adapters.clip_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(True, 2.0),
    )
    clip = tmp_path / "silent.mp4"
    segment = tmp_path / "segment.mp4"
    clip.write_bytes(b"silent")
    segment.write_bytes(b"segment")
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", runner=fake_run)

    result = muxer.mux(clip, window, [(segment, start)])

    assert result.ok is True
    assert result.partial is True
    assert result.reason == "audio_shorter_than_window"
    assert result.duration_seconds == 2.0
    pairs = _pairs(commands[0])
    assert "-shortest" not in commands[0]
    assert ("-t", "5.000") in pairs


def test_clip_audio_mux_full_window_stays_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-15: readable audio matching the window keeps the full-window path."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        commands.append(cmd)
        Path(cmd[-1]).write_bytes(b"muxed")
        return type("Completed", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(
        "lookout.adapters.clip_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(True, 5.0),
    )
    clip = tmp_path / "silent.mp4"
    segment = tmp_path / "segment.mp4"
    clip.write_bytes(b"silent")
    segment.write_bytes(b"segment")
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", runner=fake_run)

    result = muxer.mux(clip, window, [(segment, start)])

    assert result.ok is True
    assert result.partial is False
    assert result.reason is None
    assert result.duration_seconds == 5.0
    assert "-shortest" in commands[0]


def test_clip_audio_mux_skips_unreadable_leading_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-16: an unreadable in-progress segment never runs ffmpeg."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"muxed")
        return type("Completed", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(
        "lookout.adapters.clip_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(False, None, "media_unprobeable"),
    )
    clip = tmp_path / "silent.mp4"
    segment = tmp_path / "segment.mp4"
    clip.write_bytes(b"silent")
    segment.write_bytes(b"segment")
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", runner=fake_run)

    result = muxer.mux(clip, window, [(segment, start)])

    assert result.ok is False
    assert result.reason == "buffer_audio_unavailable"
    assert calls == []


def test_clip_audio_mux_does_not_shift_late_starting_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-22: late audio is skipped, never shifted back to the clip start."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=5))
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"muxed")
        return type("Completed", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

    monkeypatch.setattr(
        "lookout.adapters.clip_audio.probe_audio_stream",
        lambda *_args, **_kwargs: AudioStreamProbe(True, 5.0),
    )
    clip = tmp_path / "silent.mp4"
    segment = tmp_path / "segment.mp4"
    clip.write_bytes(b"silent")
    segment.write_bytes(b"segment")
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe", runner=fake_run)

    result = muxer.mux(clip, window, [(segment, start + timedelta(seconds=2))])

    assert result.ok is False
    assert result.reason == "buffer_audio_unavailable"
    assert calls == []


def test_mux_buffer_audio_surfaces_partial_status() -> None:
    """TR-17: the recorder maps a partial mux result to ``audio_partial``."""
    cfg = LookoutConfig(
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam",
                stream_url="rtsp://x",
                continuous_recording=True,
            )
        ]
    )
    recorder = ContinuousRecorderService(
        config=cfg,
        cameras=cfg.cameras,
        storage_base_path="/tmp/audio-smoke",
        audio_muxer=_FakeMuxer(
            AudioMuxResult(True, "audio_shorter_than_window", 4.0, partial=True)
        ),
    )
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    window = TimeWindow(start=start, end=start + timedelta(seconds=10))

    assert recorder._mux_buffer_audio(Path("out.mp4"), window, "cam1") == (
        "audio_partial",
        "audio_shorter_than_window",
        4.0,
    )


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
def test_clip_audio_muxes_truncated_in_progress_fragmented_segment(tmp_path: Path) -> None:
    """TR-18: a fragmented file truncated before finalization is still probeable."""
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "4",
            "-c:v",
            "libx264",
            "-g",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "mp4",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration",
            "250000",
            "-flush_packets",
            "1",
            str(source),
            "-y",
        ],
        check=True,
        capture_output=True,
    )
    data = source.read_bytes()
    markers = [index for index in range(len(data) - 4) if data[index : index + 4] == b"moof"]
    assert markers
    cut = max(4, markers[len(markers) // 2] - 4)
    truncated = tmp_path / "in_progress.mp4"
    truncated.write_bytes(data[:cut])

    probe = probe_audio_stream(truncated)
    assert probe.has_audio is True
    readable = probe.duration_seconds
    assert readable is not None and readable > 0.8

    silent = tmp_path / "silent.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=10",
            "-t",
            "4",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(silent),
            "-y",
        ],
        check=True,
        capture_output=True,
    )
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    muxer = ClipAudioMuxer(ffmpeg_path="ffmpeg", ffprobe_path="ffprobe")

    short_span = max(0.5, readable - 0.4)
    full_clip = tmp_path / "full_clip.mp4"
    full_clip.write_bytes(silent.read_bytes())
    full = muxer.mux(
        full_clip,
        TimeWindow(start=start, end=start + timedelta(seconds=short_span)),
        [(truncated, start)],
    )
    assert full.ok is True
    assert full.partial is False
    assert abs((full.duration_seconds or 0.0) - short_span) <= 0.5

    partial_clip = tmp_path / "partial_clip.mp4"
    partial_clip.write_bytes(silent.read_bytes())
    partial = muxer.mux(
        partial_clip,
        TimeWindow(start=start, end=start + timedelta(seconds=4.0)),
        [(truncated, start)],
    )
    assert partial.ok is True
    assert partial.partial is True
    assert partial.reason == "audio_shorter_than_window"
    video_probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "csv=p=0",
            str(partial_clip),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert abs(float(video_probe.stdout.strip()) - 4.0) <= 0.5
    assert (partial.duration_seconds or 0.0) < 4.0
