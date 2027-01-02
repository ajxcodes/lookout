"""Tests for the embedded go2rtc stream manager using a fake process and HTTP transport."""

from __future__ import annotations

import asyncio
import os
import socket
import stat
from typing import Any

import httpx
import pytest
import yaml

from lookout.adapters.native_stream_manager import (
    CONSUMER_SUSTAINED_CHECKS,
    MAX_BACKOFF_EXPONENT,
    MAX_RECONNECT_BACKOFF,
    MAX_STREAM_CONSUMERS,
    MAX_TOTAL_CONSUMERS,
    RTSP_PORT_RECOVERY_BASE_SECONDS,
    RTSP_PORT_RECOVERY_MAX_SECONDS,
    Go2RtcUnavailableError,
    MediaCaptureError,
    NativeAwareRecorder,
    NativeStreamManager,
    compute_reconnect_backoff,
    parse_consumer_counts,
)
from lookout.config.schema import CameraConfig, Go2RtcConfig, LookoutConfig

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-frame" * 128
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2\x00\x00\x00\x08mdat" + b"\x00" * 256


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.returncode = 0
        return 0


class TrackingProcess(FakeProcess):
    """Fake process that removes itself from a live-process set when reaped."""

    def __init__(self, active: set[Any]) -> None:
        super().__init__()
        self._active = active
        self._active.add(self)

    async def wait(self) -> int:
        self._active.discard(self)
        return await super().wait()


class FakeGo2Rtc:
    """Minimal in-memory go2rtc HTTP API."""

    def __init__(self) -> None:
        self.streams: dict[str, str] = {}
        self.puts: list[tuple[str, str]] = []
        self.deletes: list[str] = []
        self.frame_bytes = JPEG
        self.clip_bytes = MP4
        self.frame_status = 200
        self.clip_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/streams" and request.method == "PUT":
            name = request.url.params["name"]
            src = request.url.params["src"]
            self.puts.append((name, src))
            self.streams[name] = src
            return httpx.Response(200, json={})
        if path == "/api/streams" and request.method == "DELETE":
            self.deletes.append(request.url.params["src"])
            self.streams.pop(request.url.params["src"], None)
            return httpx.Response(200, json={})
        if path == "/api/streams":
            return httpx.Response(200, json={name: [src] for name, src in self.streams.items()})
        if path == "/api/frame.jpeg":
            return httpx.Response(self.frame_status, content=self.frame_bytes)
        if path == "/api/stream.mp4":
            return httpx.Response(self.clip_status, content=self.clip_bytes)
        return httpx.Response(404)


def _manager(tmp_path: Any, api: FakeGo2Rtc, **kwargs: Any) -> tuple[NativeStreamManager, Any]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    binary = tmp_path / "go2rtc"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    manager = NativeStreamManager(
        config=LookoutConfig(
            go2rtc=Go2RtcConfig(native_api_port=11984, native_runtime_dir=str(tmp_path))
        ),
        binary_path=str(binary),
        runtime_dir=tmp_path,
        client=client,
        process_factory=lambda *_args: _return_process(),
        **kwargs,
    )
    return manager, client


async def _return_process() -> FakeProcess:
    return FakeProcess()


def test_config_generation_contains_loopback_listeners(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    manager.streams["cam1"] = "rtsp://example/cam1"
    manager._write_config()
    text = (tmp_path / "go2rtc.yaml").read_text(encoding="utf-8")

    assert 'api:\n  listen: "127.0.0.1:' in text
    assert 'rtsp:\n  listen: "127.0.0.1:' in text
    assert 'webrtc:\n  listen: ":8556"' in text
    assert 'streams:\n  "cam1": "rtsp://example/cam1"' in text


def test_empty_streams_config_is_patchable_yaml(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, _client = _manager(tmp_path, api)
    manager._write_config()
    text = (tmp_path / "go2rtc.yaml").read_text(encoding="utf-8")

    # A bare `streams:` key is what go2rtc expects when it patches its own file.
    assert "streams:\n" in text
    assert "{}" not in text
    parsed = yaml.safe_load(text)
    assert parsed["streams"] is None


async def test_default_process_factory_captures_stdout_and_stderr(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    captured: dict[str, Any] = {}

    async def fake_create_subprocess_exec(*args: Any, **kwargs: Any) -> FakeProcess:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    log_path = tmp_path / "go2rtc.log"
    try:
        await manager._default_process_factory(str(tmp_path / "go2rtc"), tmp_path / "go2rtc.yaml")

        kwargs = captured["kwargs"]
        assert kwargs["stdout"] is kwargs["stderr"]
        assert kwargs["stdout"] is manager._log_handle
        handle_stat = os.fstat(manager._log_handle.fileno())
        log_stat = log_path.stat()
        assert (handle_stat.st_dev, handle_stat.st_ino) == (log_stat.st_dev, log_stat.st_ino)
        assert kwargs["stdin"] is asyncio.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        if os.name == "posix":
            assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    finally:
        if manager._log_handle is not None:
            manager._log_handle.close()
            manager._log_handle = None
        await client.aclose()


async def test_stop_process_sweeps_exited_leader_process_group(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping go2rtc group-kills descendants even after the leader exited."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    killed_groups: list[int] = []

    class _ExitedLeader:
        pid = 424243
        returncode = 0

    def fake_killpg(pid: int, _sig: int) -> None:
        killed_groups.append(pid)

    monkeypatch.setattr("lookout.adapters.subprocess_utils.os.killpg", fake_killpg)
    manager._process = _ExitedLeader()
    manager._started = True
    try:
        await manager._stop_process_locked(clear_streams=False)
    finally:
        if manager._log_handle is not None:
            manager._log_handle.close()
            manager._log_handle = None
        await client.aclose()

    assert 424243 in killed_groups
    assert manager._process is None


async def test_runtime_files_are_owner_only(tmp_path: Any) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file permissions only")

    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o755)
    os.chmod(runtime, 0o755)
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    manager.runtime_dir = runtime
    try:
        manager._write_config()

        assert stat.S_IMODE(runtime.stat().st_mode) == 0o700
        assert stat.S_IMODE((runtime / "go2rtc.yaml").stat().st_mode) == 0o600
    finally:
        await client.aclose()


async def test_start_stop_and_ensure_stream(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        assert manager.running is False
        await manager.start()
        assert manager.running is True
        assert manager.api_url is not None

        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert manager.streams["cam1"] == "rtsp://example/cam1"
        assert api.puts == [("cam1", "rtsp://example/cam1")]

        # Idempotent: the same source is not re-registered.
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert len(api.puts) == 1

        # A changed source is re-registered.
        await manager.ensure_stream("cam1", "rtsp://example/cam2")
        assert len(api.puts) == 2
        assert manager.streams["cam1"] == "rtsp://example/cam2"

        status = await manager.status()
        assert status["running"] is True
        assert status["streams"] == {"cam1": "rtsp://example/cam2"}
        assert status["binary"]

        await manager.stop()
        assert manager.running is False
        await manager.stop()
        assert manager.running is False
    finally:
        await client.aclose()


async def test_frame_and_clip_return_validated_media(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert await manager.frame("cam1") == JPEG
        assert await manager.clip("cam1", 5) == MP4
    finally:
        await client.aclose()


async def test_frame_rejects_empty_and_non_jpeg(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        api.frame_bytes = b""
        with pytest.raises(MediaCaptureError):
            await manager.frame("cam1")
        api.frame_bytes = b"not-a-jpeg"
        with pytest.raises(MediaCaptureError):
            await manager.frame("cam1")
        api.frame_status = 500
        with pytest.raises(MediaCaptureError):
            await manager.frame("cam1")
    finally:
        await client.aclose()


async def test_clip_rejects_empty_and_non_mp4(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        api.clip_bytes = b""
        with pytest.raises(MediaCaptureError):
            await manager.clip("cam1", 5)
        api.clip_bytes = b"not-an-mp4"
        with pytest.raises(MediaCaptureError):
            await manager.clip("cam1", 5)
        api.clip_bytes = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
        with pytest.raises(MediaCaptureError, match="no media samples"):
            await manager.clip("cam1", 5)
        api.clip_status = 404
        with pytest.raises(MediaCaptureError):
            await manager.clip("cam1", 5)
    finally:
        await client.aclose()


async def test_missing_binary_raises_actionable_error(tmp_path: Any) -> None:
    manager = NativeStreamManager(
        config=LookoutConfig(go2rtc=Go2RtcConfig()),
        binary_path=str(tmp_path / "does-not-exist"),
        runtime_dir=tmp_path,
    )

    with pytest.raises(Go2RtcUnavailableError) as excinfo:
        await manager.start()
    assert "go2rtc binary not found" in str(excinfo.value)


async def test_native_aware_recorder_routes_by_provider(tmp_path: Any) -> None:
    class Recorder:
        def __init__(self, tag: str) -> None:
            self.tag = tag
            self.calls: list[str] = []

        async def capture_snapshot(self, camera_id: str) -> str:
            self.calls.append(camera_id)
            return f"{self.tag}:{camera_id}.jpg"

        async def record_clip(self, camera_id: str, duration_seconds: float) -> str:
            return f"{self.tag}:{camera_id}.mp4"

    config = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="ring:?camera_id=1&device_id=abc",
                native_provider="ring",
            ),
            CameraConfig(
                id="office",
                name="Office",
                stream_url="wyze://10.0.0.2?uid=u&enr=e&mac=m&model=x",
                native_provider="wyze",
            ),
            CameraConfig(id="rtsp", name="RTSP", stream_url="rtsp://example/cam"),
        ]
    )
    wyze = Recorder("wyze")
    ring = Recorder("ring")
    fallback = Recorder("fallback")
    recorder = NativeAwareRecorder(config=config, wyze=wyze, ring=ring, fallback=fallback)

    assert await recorder.capture_snapshot("door") == "ring:door.jpg"
    assert await recorder.capture_snapshot("office") == "wyze:office.jpg"
    assert await recorder.capture_snapshot("rtsp") == "fallback:rtsp.jpg"
    assert wyze.calls == ["office"]
    assert ring.calls == ["door"]


async def test_stream_codecs_parses_h264(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.url.path == "/api/streams"
            and request.method == "GET"
            and ("src" in request.url.params)
        ):
            return httpx.Response(
                200,
                json={
                    "producers": [
                        {"medias": ["video, recvonly, H264", "audio, recvonly, OPUS/48000/2"]}
                    ]
                },
            )
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        assert await manager.stream_codecs("cam1") == ["H264"]
        assert await manager.has_h264("cam1") is True
    finally:
        await client.aclose()


async def test_stream_codecs_excludes_audio_dict_entries(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/streams" and "src" in request.url.params:
            medias = [
                {"media": "video", "codec_name": "h264"},
                {"media": "audio", "codec_name": "opus"},
                {"kind": "audio", "codec_name": "aac"},
            ]
            return httpx.Response(200, json={"producers": [{"codecs": medias}]})
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        assert await manager.stream_codecs("cam1") == ["H264"]
    finally:
        await client.aclose()


async def test_has_h264_false_for_vp8_only_and_logs_warning(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/streams" and "src" in request.url.params:
            return httpx.Response(200, json={"producers": [{"medias": ["video, recvonly, VP8"]}]})
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        with caplog.at_level("WARNING"):
            assert await manager.has_h264("cam1") is False
        assert "cam1" in caplog.text and "VP8" in caplog.text
    finally:
        await client.aclose()


async def test_ensure_stream_reregisters_when_go2rtc_dropped_it(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert len(api.puts) == 1
        api.streams.clear()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert len(api.puts) == 2
    finally:
        await client.aclose()


async def test_ensure_h264_transcode_registers_ffmpeg_for_h265_only(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler
    put_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/streams":
            put_urls.append(str(request.url))
        if (
            request.method == "GET"
            and request.url.path == "/api/streams"
            and "src" in request.url.params
        ):
            return httpx.Response(200, json={"producers": [{"medias": ["video, recvonly, H265"]}]})
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        await manager.ensure_stream("ring_cam", "ring://cam?refresh_token=secret")
        changed = await manager.ensure_h264_transcode("ring_cam")
        assert changed is True
        assert any("name=ring_cam_raw" in u for u in put_urls)
        encoded = (
            "ffmpeg%3Aring_cam_raw%23video%3Dh264%23audio%3Daac"
            "%23raw%3D-probesize+5000000+-analyzeduration+5000000"
        )
        decoded = (
            "ffmpeg:ring_cam_raw#video=h264#audio=aac"
            "#raw=-probesize 5000000 -analyzeduration 5000000"
        )
        assert any("name=ring_cam&" in u and (encoded in u or decoded in u) for u in put_urls)
    finally:
        await client.aclose()


async def test_ensure_h264_transcode_registers_ffmpeg_on_cold_start(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler
    put_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/streams":
            put_urls.append(str(request.url))
        if (
            request.method == "GET"
            and request.url.path == "/api/streams"
            and "src" in request.url.params
        ):
            return httpx.Response(200, json={"producers": []})
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        await manager.ensure_stream("ring_cam", "ring://cam?refresh_token=secret")
        changed = await manager.ensure_h264_transcode("ring_cam")
        assert changed is True
        assert any("name=ring_cam_raw" in u for u in put_urls)
        assert any(
            "ffmpeg" in u
            and "ring_cam_raw" in u
            and "video%3Dh264" in u
            and "probesize" in u
            and "analyzeduration" in u
            for u in put_urls
        )
    finally:
        await client.aclose()


async def test_ensure_h264_transcode_skips_when_h264_present(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    original = api.handler
    put_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/streams":
            put_urls.append(str(request.url))
        if (
            request.method == "GET"
            and request.url.path == "/api/streams"
            and "src" in request.url.params
        ):
            return httpx.Response(200, json={"producers": [{"medias": ["video, recvonly, H264"]}]})
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        await manager.ensure_stream("ring_cam", "ring://cam?refresh_token=secret")
        put_urls.clear()
        changed = await manager.ensure_h264_transcode("ring_cam")
        assert changed is False
        assert put_urls == []
    finally:
        await client.aclose()


def test_write_config_sets_fixed_webrtc_port_and_candidate(tmp_path: Any) -> None:
    manager = NativeStreamManager(
        runtime_dir=tmp_path / "rt",
        webrtc_port=8556,
        webrtc_candidate="192.168.1.3:8556",
    )
    manager._write_config()
    cfg = (tmp_path / "rt" / "go2rtc.yaml").read_text(encoding="utf-8")
    assert '  listen: ":8556"' in cfg
    assert '    - "192.168.1.3:8556"' in cfg
    assert '    - "stun:8556"' in cfg


async def test_ensure_stream_replaces_snapshot_source_with_live_source(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    snapshot_src = "ring:?camera_id=123&device_id=abc&refresh_token=tok&snapshot"
    live_src = "ring:?camera_id=123&device_id=abc&refresh_token=tok"
    try:
        await manager.start()
        await manager.ensure_stream("ring_front", snapshot_src)
        assert manager.streams["ring_front"] == snapshot_src
        assert api.streams["ring_front"] == snapshot_src

        await manager.ensure_stream("ring_front", live_src)
        assert manager.streams["ring_front"] == live_src
        assert api.streams["ring_front"] == live_src
    finally:
        await client.aclose()


async def test_ensure_stream_registers_exec_source_via_config_and_restart(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    starts = 0
    exec_src = "exec:python3 -m lookout.adapters.ring_bridge --camera-id 123#rtsp"
    original_factory = manager._process_factory

    async def tracking_factory(binary: str, config_path: Any) -> Any:
        nonlocal starts
        starts += 1
        config_text = config_path.read_text(encoding="utf-8")
        if '"front_door":' in config_text:
            api.streams["front_door"] = exec_src
        assert original_factory is not None
        return await original_factory(binary, config_path)

    manager._process_factory = tracking_factory
    try:
        await manager.start()
        assert starts == 1

        await manager.ensure_stream("front_door", exec_src)
        assert starts == 2
        assert api.puts == []
        assert manager.streams["front_door"] == exec_src
        config_text = (manager.runtime_dir / "go2rtc.yaml").read_text(encoding="utf-8")
        assert f'"front_door": "{exec_src}"' in config_text
    finally:
        await manager.stop()
        await client.aclose()


async def test_prepopulated_exec_streams_are_not_restarted_on_ensure_stream(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    starts = 0
    front_src = "exec:python3 -m lookout.adapters.ring_bridge --camera-id 123#rtsp"
    back_src = "exec:python3 -m lookout.adapters.ring_bridge --camera-id 456#rtsp"
    original_factory = manager._process_factory

    async def tracking_factory(binary: str, config_path: Any) -> Any:
        nonlocal starts
        starts += 1
        config_text = config_path.read_text(encoding="utf-8")
        if '"front_door":' in config_text:
            api.streams["front_door"] = front_src
        if '"backyard":' in config_text:
            api.streams["backyard"] = back_src
        assert original_factory is not None
        return await original_factory(binary, config_path)

    manager._process_factory = tracking_factory
    manager.streams["front_door"] = front_src
    manager.streams["backyard"] = back_src
    try:
        await manager.start()
        assert starts == 1

        await manager.ensure_stream("front_door", front_src)
        await manager.ensure_stream("backyard", back_src)
        assert starts == 1
        assert api.puts == []
    finally:
        await manager.stop()
        await client.aclose()


def test_write_config_emits_preload_for_recorded_cameras(tmp_path: Any) -> None:
    manager = NativeStreamManager(runtime_dir=tmp_path / "rt", binary_path="/bin/true")
    manager.streams["cam1"] = "rtsp://example/cam1"
    manager.set_recorded_cameras({"cam1"})
    manager._write_config()
    text = (tmp_path / "rt" / "go2rtc.yaml").read_text()
    assert "preload:\n  cam1: video&audio" in text


def test_write_config_omits_preload_when_empty(tmp_path: Any) -> None:
    manager = NativeStreamManager(runtime_dir=tmp_path / "rt", binary_path="/bin/true")
    manager.streams["cam1"] = "rtsp://example/cam1"
    manager._write_config()
    text = (tmp_path / "rt" / "go2rtc.yaml").read_text()
    assert "preload:" not in text


async def test_clip_retries_with_consumer_negotiation_on_header_only_mp4(tmp_path: Any) -> None:
    """TR-1: a header-only MP4 is retried after priming a consumer frame."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    calls: list[str] = []
    clip_calls = {"n": 0}
    header_only = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/frame.jpeg":
            calls.append("frame")
            return httpx.Response(200, content=api.frame_bytes)
        if path == "/api/stream.mp4":
            calls.append("clip")
            clip_calls["n"] += 1
            content = header_only if clip_calls["n"] == 1 else MP4
            return httpx.Response(200, content=content)
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        result = await manager.clip("cam1", 5)
        assert b"mdat" in result
        assert calls == ["clip", "frame", "clip"]
    finally:
        await client.aclose()


async def test_negotiate_consumer_primes_frame_before_media(tmp_path: Any) -> None:
    """TR-2: negotiate_consumer calls frame once and propagates media errors."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    frames = {"n": 0}
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/frame.jpeg":
            frames["n"] += 1
            return httpx.Response(200, content=api.frame_bytes)
        return original(request)

    client._transport = httpx.MockTransport(handler)
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        await manager.negotiate_consumer("cam1")
        assert frames["n"] == 1
        api.frame_bytes = b"not-a-jpeg"
        with pytest.raises(MediaCaptureError):
            await manager.negotiate_consumer("cam1")
        assert frames["n"] == 2
    finally:
        await client.aclose()


async def test_stream_health_reports_discovery_timeout_actionably(tmp_path: Any) -> None:
    """TR-3: a discovery timeout is classified, redacted and actionable."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    manager.streams["office_cam"] = (
        "wyze://192.168.1.222?uid=SECRETUID&enr=SECRETENR&mac=2CAA8E1EB2C9"
        "&model=WYZECP1_JEF&subtype=hd&dtls=true"
    )
    (tmp_path / "go2rtc.log").write_text(
        'WARN [rtsp] error="streams: wyze: connect failed: discovery timeout" stream=office_cam\n',
        encoding="utf-8",
    )
    try:
        manager.record_stream_error(
            "office_cam",
            "streams: wyze: connect failed: discovery timeout "
            "ip=192.168.1.222 uid=SECRETUID mac=2CAA8E1EB2C9",
        )
        health = manager.stream_health("office_cam")
        assert health["status"] == "unavailable"
        assert health["classification"] == "unreachable"
        assert "discovery timeout" in (health["error"] or "").lower()
        assert "SECRETUID" not in (health["error"] or "")
        assert "2CAA8E1EB2C9" not in (health["error"] or "")
        assert "192.168.1.222" not in (health["error"] or "")
        assert "native discovery" in (health["recommendation"] or "")
    finally:
        await client.aclose()


async def test_classify_error_requires_whole_word_source_fields(tmp_path: Any) -> None:
    """Short source-field tokens must not match substrings of unrelated words."""
    manager, client = _manager(tmp_path, FakeGo2Rtc())
    try:
        # True positives: the source field appears as a whole word.
        assert (
            manager._classify_error("office_cam", "source verification: missing ip")
            == "source_error"
        )
        assert manager._classify_error("office_cam", "missing uid") == "source_error"

        # False positives under a bare substring check: "ip" in "description",
        # "mac" in "machine". Neither is a real source field.
        assert manager._classify_error("office_cam", "missing value in description") == "no_media"
        assert manager._classify_error("office_cam", "missing value on machine") == "no_media"
    finally:
        await client.aclose()


async def test_classify_error_does_not_treat_port_or_latency_as_auth(tmp_path: Any) -> None:
    """A "406" embedded in a port or latency must not be classified as auth.

    Regression for the PR #97 note: "port 10406" and "latency 406ms" must not
    be misclassified as an authz/406 failure, while a genuine standalone 406
    or a real authz marker still must be.
    """
    manager, client = _manager(tmp_path, FakeGo2Rtc())
    try:
        # False positives: "406" as a substring of a larger number/token.
        assert manager._classify_error("office_cam", "port 10406") == "no_media"
        assert manager._classify_error("office_cam", "latency 406ms") == "no_media"

        # True positives: standalone 406 or a real authz marker.
        assert manager._classify_error("office_cam", "HTTP error with status code 406") == "auth"
        assert manager._classify_error("office_cam", "ext_authz_denied") == "auth"
    finally:
        await client.aclose()


async def test_ensure_stream_backs_off_within_cooldown(tmp_path: Any) -> None:
    """TR-4: repeat registration is skipped inside cooldown, force=True retries."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    source = "wyze://192.168.1.222?uid=u&enr=e&mac=m&model=x"
    try:
        await manager.start()
        await manager.ensure_stream("office_cam", source)
        assert len(api.puts) == 1

        manager.record_stream_error("office_cam", "discovery timeout")
        api.streams.clear()  # go2rtc dropped the unreachable producer
        await manager.ensure_stream("office_cam", source)
        assert len(api.puts) == 1  # no new PUT while cooling down

        await manager.ensure_stream("office_cam", source, force=True)
        assert len(api.puts) == 2
    finally:
        await client.aclose()


async def test_go2rtc_fallback_rejects_header_only_mp4(
    tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """TR-15: the fallback recorder rejects a header-only MP4 and uses a snapshot."""
    from lookout.adapters.go2rtc import Go2RtcAdapter
    from lookout.adapters.tempfile import TempMediaManager
    from lookout.config.schema import Go2RtcConfig

    header_only = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/stream.mp4":
            return httpx.Response(200, content=header_only)
        if request.url.path == "/api/frame.jpeg":
            return httpx.Response(200, content=JPEG)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = Go2RtcAdapter(
        config=Go2RtcConfig(api_url="http://go2rtc.test"),
        temp_manager=TempMediaManager(preferred_temp_dir=str(tmp_path)),
        client=client,
    )
    try:
        with caplog.at_level("WARNING"):
            path = await adapter.record_clip("cam1", 5)
        assert path.endswith(".jpg")
        assert "header-only" in caplog.text
    finally:
        await client.aclose()


def _occupied_loopback_port() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return sock, int(sock.getsockname()[1])


def _free_loopback_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _rtsp_config(runtime: Any, *, port: int, auto_fallback: bool) -> LookoutConfig:
    return LookoutConfig(
        go2rtc=Go2RtcConfig(
            native_api_port=11984,
            native_rtsp_port=port,
            native_rtsp_port_auto_fallback=auto_fallback,
            native_runtime_dir=str(runtime),
        )
    )


def _rtsp_manager(
    tmp_path: Any,
    api: FakeGo2Rtc,
    *,
    port: int,
    auto_fallback: bool,
    factory: Any,
    fallback_ports: list[int] | None = None,
) -> tuple[NativeStreamManager, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    binary = tmp_path / "go2rtc"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    kwargs: dict[str, Any] = {}
    if fallback_ports is not None:
        kwargs["rtsp_fallback_ports"] = fallback_ports
    manager = NativeStreamManager(
        config=_rtsp_config(tmp_path, port=port, auto_fallback=auto_fallback),
        binary_path=str(binary),
        runtime_dir=tmp_path,
        client=client,
        process_factory=factory,
        **kwargs,
    )
    return manager, client


async def test_rtsp_port_falls_back_when_configured_port_is_occupied(tmp_path: Any) -> None:
    """TR-7: an occupied configured port falls back to a verified free port."""
    occupied_sock, occupied = _occupied_loopback_port()
    free = _free_loopback_port()
    api = FakeGo2Rtc()
    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=occupied,
        auto_fallback=True,
        factory=lambda *_args: _return_process(),
        fallback_ports=[free],
    )
    try:
        await manager.start()
        assert manager.requested_rtsp_port == occupied
        assert manager.rtsp_port == free
        assert manager.rtsp_port_source == "fallback"
        assert manager.rtsp_port_conflict is True
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_rtsp_bind_collision_without_fallback_is_reported(tmp_path: Any) -> None:
    """TR-8: fallback disabled keeps the requested port and reports the bind error."""
    occupied_sock, occupied = _occupied_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")

    async def factory(*_args: Any) -> FakeProcess:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(
                f'ERR [rtsp] listen error="listen tcp 127.0.0.1:{occupied}: '
                'bind: address already in use"\n'
            )
        return FakeProcess()

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=occupied,
        auto_fallback=False,
        factory=factory,
    )
    try:
        await manager.start()
        assert manager.rtsp_bound is False
        assert manager.rtsp_port == occupied
        assert "address already in use" in (manager.last_bind_error or "")
        status = await manager.status()
        assert status["rtsp_bound"] is False
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_rtsp_bind_is_verified_from_child_log(tmp_path: Any) -> None:
    """TR-9: a real listen addr line verifies the configured port."""
    port = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> FakeProcess:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"INF [rtsp] listen addr=127.0.0.1:{manager_box['m'].rtsp_port}\n")
        return FakeProcess()

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=port,
        auto_fallback=True,
        factory=factory,
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        assert manager.rtsp_bound is True
        assert manager.rtsp_port_source == "configured"
        assert manager.rtsp_port_conflict is False
        await manager.stop()
    finally:
        await client.aclose()


async def test_rtsp_post_start_race_retries_once_on_a_new_port(tmp_path: Any) -> None:
    """TR-10: a post-start collision retries exactly once on a different port."""
    requested = _free_loopback_port()
    fallback = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    attempts: list[int] = []
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> FakeProcess:
        port = manager_box["m"].rtsp_port
        attempts.append(port)
        with log.open("a", encoding="utf-8") as handle:
            if len(attempts) == 1:
                handle.write(
                    f'ERR [rtsp] listen error="listen tcp 127.0.0.1:{port}: '
                    'bind: address already in use"\n'
                )
            else:
                handle.write(f"INF [rtsp] listen addr=127.0.0.1:{port}\n")
        return FakeProcess()

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=requested,
        auto_fallback=True,
        factory=factory,
        fallback_ports=[fallback],
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        assert len(attempts) == 2
        assert attempts[0] != attempts[1]
        assert attempts[1] == fallback
        assert manager.rtsp_bound is True
        assert manager.rtsp_port == fallback
        assert manager.rtsp_port_conflict is True
        await manager.stop()
    finally:
        await client.aclose()


async def test_rtsp_port_rebinds_preferred_port_after_transient_conflict(tmp_path: Any) -> None:
    """TR-6: releasing the preferred port lets the next recovery check rebind."""
    occupied_sock, requested = _occupied_loopback_port()
    fallback = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    spawned: list[int] = []
    active: set[Any] = set()
    max_alive = [0]
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> TrackingProcess:
        port = manager_box["m"].rtsp_port
        spawned.append(port)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"INF [rtsp] listen addr=127.0.0.1:{port}\n")
        proc = TrackingProcess(active)
        max_alive[0] = max(max_alive[0], len(active))
        return proc

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=requested,
        auto_fallback=True,
        factory=factory,
        fallback_ports=[fallback],
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        assert manager.rtsp_port == fallback
        assert manager.rtsp_port_source == "fallback"
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        first_process = manager._process
        assert first_process is not None
        occupied_sock.close()
        due = manager._rtsp_recovery_next_at
        assert due is not None
        assert await manager.check_rtsp_port_recovery(now=due) is True
        assert manager.rtsp_port == requested
        assert manager.rtsp_port_source == "configured"
        assert manager.rtsp_port_conflict is False
        assert manager.rtsp_bound is True
        assert manager.streams["cam1"] == "rtsp://example/cam1"
        assert spawned == [fallback, requested]
        assert first_process.terminated is True
        assert max_alive[0] <= 1
        assert manager.rtsp_port_rebinds == 1
        assert manager.rtsp_port_recovery_attempts == 0
        status = await manager.status()
        assert status["rtsp_port_rebinds"] == 1
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_rtsp_port_recovery_is_rate_limited_and_bounded_under_persistent_conflict(
    tmp_path: Any,
) -> None:
    """TR-7: persistent conflict keeps fallback and backs off with a 300s cap."""
    occupied_sock, requested = _occupied_loopback_port()
    fallback = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    spawned: list[int] = []
    active: set[Any] = set()
    max_alive = [0]
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> TrackingProcess:
        port = manager_box["m"].rtsp_port
        spawned.append(port)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"INF [rtsp] listen addr=127.0.0.1:{port}\n")
        proc = TrackingProcess(active)
        max_alive[0] = max(max_alive[0], len(active))
        return proc

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=requested,
        auto_fallback=True,
        factory=factory,
        fallback_ports=[fallback],
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        assert manager.rtsp_port_source == "fallback"
        assert manager.rtsp_port_conflict is True
        due = manager._rtsp_recovery_next_at
        assert due is not None
        assert await manager.check_rtsp_port_recovery(now=due - 1.0) is False
        assert manager.rtsp_port_recovery_attempts == 0
        assert spawned == [fallback]
        delays: list[float] = []
        now = due
        for _ in range(7):
            assert await manager.check_rtsp_port_recovery(now=now) is False
            next_at = manager._rtsp_recovery_next_at
            assert next_at is not None
            delay = round(next_at - now, 3)
            assert delay <= RTSP_PORT_RECOVERY_MAX_SECONDS
            delays.append(delay)
            now = next_at
        assert delays == [15.0, 30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
        assert delays[0] == RTSP_PORT_RECOVERY_BASE_SECONDS
        assert spawned == [fallback]
        assert max_alive[0] == 1
        assert manager.requested_rtsp_port == requested
        assert manager.rtsp_port == fallback
        assert manager.rtsp_port_source == "fallback"
        assert manager.rtsp_port_conflict is True
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_rtsp_port_recovery_is_single_flight_and_non_overlapping(tmp_path: Any) -> None:
    """TR-8: concurrent recovery callers perform exactly one non-overlapping rebind."""
    occupied_sock, requested = _occupied_loopback_port()
    fallback = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    spawned: list[int] = []
    active: set[Any] = set()
    max_alive = [0]
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> TrackingProcess:
        port = manager_box["m"].rtsp_port
        spawned.append(port)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"INF [rtsp] listen addr=127.0.0.1:{port}\n")
        proc = TrackingProcess(active)
        max_alive[0] = max(max_alive[0], len(active))
        return proc

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=requested,
        auto_fallback=True,
        factory=factory,
        fallback_ports=[fallback],
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        occupied_sock.close()
        due = manager._rtsp_recovery_next_at
        assert due is not None
        results = await asyncio.gather(
            manager.check_rtsp_port_recovery(now=due),
            manager.check_rtsp_port_recovery(now=due),
        )
        assert sum(bool(result) for result in results) == 1
        assert spawned == [fallback, requested]
        assert max_alive[0] <= 1
        assert manager.rtsp_port == requested
        assert manager.rtsp_port_source == "configured"
        assert manager.rtsp_port_conflict is False
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_rtsp_port_recovery_keeps_fallback_when_rebind_loses_race(tmp_path: Any) -> None:
    """TR-9: a rebind whose child still fails to bind keeps fallback and backs off."""
    occupied_sock, requested = _occupied_loopback_port()
    fallback = _free_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")
    spawned: list[int] = []
    active: set[Any] = set()
    max_alive = [0]
    manager_box: dict[str, NativeStreamManager] = {}

    async def factory(*_args: Any) -> TrackingProcess:
        port = manager_box["m"].rtsp_port
        spawned.append(port)
        with log.open("a", encoding="utf-8") as handle:
            if len(spawned) == 2:
                handle.write(
                    f'ERR [rtsp] listen error="listen tcp 127.0.0.1:{port}: '
                    'bind: address already in use"\n'
                )
            else:
                handle.write(f"INF [rtsp] listen addr=127.0.0.1:{port}\n")
        proc = TrackingProcess(active)
        max_alive[0] = max(max_alive[0], len(active))
        return proc

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=requested,
        auto_fallback=True,
        factory=factory,
        fallback_ports=[fallback],
    )
    manager_box["m"] = manager
    try:
        await manager.start()
        assert manager.rtsp_port_source == "fallback"
        assert manager.rtsp_port_conflict is True
        occupied_sock.close()
        due = manager._rtsp_recovery_next_at
        assert due is not None
        assert await manager.check_rtsp_port_recovery(now=due) is False
        assert spawned == [fallback, requested, fallback]
        assert max_alive[0] <= 1
        assert manager.rtsp_port == fallback
        assert manager.rtsp_port_source == "fallback"
        assert manager.rtsp_port_conflict is True
        assert manager.rtsp_port_recovery_attempts == 1
        retry_at = manager._rtsp_recovery_next_at
        assert retry_at is not None
        assert round(retry_at - due, 3) == RTSP_PORT_RECOVERY_BASE_SECONDS
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


async def test_status_exposes_effective_rtsp_port_and_redacted_bind_error(tmp_path: Any) -> None:
    """TR-11: status carries the effective port and a redacted bind error."""
    occupied_sock, occupied = _occupied_loopback_port()
    api = FakeGo2Rtc()
    log = tmp_path / "go2rtc.log"
    log.write_text("", encoding="utf-8")

    async def factory(*_args: Any) -> FakeProcess:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(
                f'ERR [rtsp] listen error="listen tcp 127.0.0.1:{occupied}: '
                'bind: address already in use"\n'
            )
        return FakeProcess()

    manager, client = _rtsp_manager(
        tmp_path,
        api,
        port=occupied,
        auto_fallback=False,
        factory=factory,
    )
    try:
        await manager.start()
        status = await manager.status()
        assert "address already in use" in (status["last_bind_error"] or "")
        assert "127.0.0.1" not in (status["last_bind_error"] or "")
        assert status["rtsp_url"] == f"rtsp://127.0.0.1:{status['rtsp_port']}"
        assert status["requested_rtsp_port"] == occupied
        assert status["rtsp_port_source"] == "configured"
        assert status["rtsp_port_conflict"] is True
        await manager.stop()
    finally:
        occupied_sock.close()
        await client.aclose()


def _missing_stream_frame_handler(api: FakeGo2Rtc, frames: dict[str, int]) -> Any:
    """Return a handler that 500s on frame capture until the stream is present."""
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/frame.jpeg":
            frames["n"] += 1
            if "cam1" not in api.streams:
                return httpx.Response(500, text="producer not ready")
            return httpx.Response(200, content=JPEG)
        return original(request)

    return handler


async def test_frame_reregisters_stream_when_process_still_running(tmp_path: Any) -> None:
    """TR-7: a stream dropped while go2rtc runs is re-registered and retried once."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    frames = {"n": 0}
    client._transport = httpx.MockTransport(_missing_stream_frame_handler(api, frames))
    try:
        await manager.start()
        manager.streams["cam1"] = "rtsp://example/cam1"
        assert api.streams == {}

        assert await manager.frame("cam1") == JPEG
        assert frames["n"] == 2
        assert api.puts == [("cam1", "rtsp://example/cam1")]
        assert manager.retry_after("cam1") == 0.0
    finally:
        await manager.stop()
        await client.aclose()


async def test_frame_skips_reregistration_inside_retry_cooldown(tmp_path: Any) -> None:
    """TR-8: a reconnect cooldown bounds the retry and raises the original error."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    frames = {"n": 0}
    client._transport = httpx.MockTransport(_missing_stream_frame_handler(api, frames))
    try:
        await manager.start()
        manager.streams["cam1"] = "rtsp://example/cam1"
        manager.record_stream_error("cam1", MediaCaptureError("Snapshot failed"))

        with pytest.raises(MediaCaptureError):
            await manager.frame("cam1")

        assert api.puts == []
        assert manager.retry_after("cam1") > 0
    finally:
        await manager.stop()
        await client.aclose()


async def test_frame_records_error_when_go2rtc_api_unreachable(tmp_path: Any) -> None:
    """An unreachable go2rtc API must not replace the original capture error."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.start()
        manager.streams["cam1"] = "rtsp://example/cam1"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/streams":
                raise httpx.ConnectError("go2rtc unreachable", request=request)
            if request.url.path == "/api/frame.jpeg":
                return httpx.Response(500, text="producer not ready")
            return httpx.Response(404)

        client._transport = httpx.MockTransport(handler)

        with pytest.raises(MediaCaptureError):
            await manager.frame("cam1")

        assert manager.retry_after("cam1") > 0
        health = manager.stream_health("cam1")
        assert health["consecutive_failures"] == 1
        assert health["error"]
    finally:
        await manager.stop()
        await client.aclose()


def test_compute_reconnect_backoff_caps_exponent_for_large_failure_counts() -> None:
    """TR-1: huge failure counts never raise and stay bounded."""
    assert compute_reconnect_backoff(30.0, 1213) == MAX_RECONNECT_BACKOFF
    assert compute_reconnect_backoff(30.0, 2000) == MAX_RECONNECT_BACKOFF
    assert compute_reconnect_backoff(30.0, 10000) == MAX_RECONNECT_BACKOFF
    small = compute_reconnect_backoff(0.0001, 10000)
    assert small == min(MAX_RECONNECT_BACKOFF, 0.0001 * (2**MAX_BACKOFF_EXPONENT))
    assert small <= MAX_RECONNECT_BACKOFF


def test_record_stream_error_handles_consecutive_failures_above_2000_and_10000(
    tmp_path: Any,
) -> None:
    """TR-2: record_stream_error stays finite past 2,000 and 10,000 failures."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    manager._stream_health["office_cam"] = {"consecutive_failures": 1999}
    manager.record_stream_error("office_cam", MediaCaptureError("Snapshot failed"))
    health = manager.stream_health("office_cam")
    assert health["consecutive_failures"] == 2000
    assert health["retry_after_seconds"] <= MAX_RECONNECT_BACKOFF
    assert manager.retry_after("office_cam") > 0

    manager._stream_health["office_cam"] = {"consecutive_failures": 9999}
    manager.record_stream_error("office_cam", MediaCaptureError("Snapshot failed"))
    health = manager.stream_health("office_cam")
    assert health["consecutive_failures"] == 10000
    assert health["retry_after_seconds"] <= MAX_RECONNECT_BACKOFF
    assert manager.retry_after("office_cam") > 0


def test_parse_consumer_counts_handles_v1914_and_legacy_shapes() -> None:
    """TR-4: consumer parsing supports v1.9.14 objects and legacy lists."""
    assert parse_consumer_counts(
        {
            "wyze_a": {
                "producers": [{"url": "wyze://x"}],
                "consumers": [{"id": 1}, {"id": 2}],
            },
            "wyze_b": ["wyze://y"],
            "ring_c": {"producers": []},
        }
    ) == {"wyze_a": 2, "wyze_b": 0, "ring_c": 0}


def _consumer_handler(api: FakeGo2Rtc, consumers: dict[str, int]) -> Any:
    original = api.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/streams" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    name: {
                        "producers": [{"url": src}],
                        "consumers": [{"id": index} for index in range(consumers.get(name, 0))],
                    }
                    for name, src in api.streams.items()
                },
            )
        return original(request)

    return handler


async def test_consumer_maintenance_recycles_wedged_stream_and_rate_limits(
    tmp_path: Any,
) -> None:
    """TR-5: sustained per-stream consumer count triggers one rate-limited recycle."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    consumers = {"cam1": MAX_STREAM_CONSUMERS}
    client._transport = httpx.MockTransport(_consumer_handler(api, consumers))
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        puts_before = len(api.puts)
        for _ in range(CONSUMER_SUSTAINED_CHECKS):
            await manager.check_stream_consumers()
        assert len(api.puts) == puts_before + 1
        assert manager.streams["cam1"] == "rtsp://example/cam1"
        assert manager.consumer_status()["stream_recycles"] == 1
        assert manager.consumer_status()["total"] == 0

        await manager.check_stream_consumers()
        assert manager.consumer_status()["stream_recycles"] == 1
    finally:
        await manager.stop()
        await client.aclose()


async def test_consumer_maintenance_restarts_go2rtc_above_total_ceiling_with_rate_limit(
    tmp_path: Any,
) -> None:
    """TR-6: total consumer ceiling restarts go2rtc once per cooldown."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    factory_calls = 0

    async def tracking_factory(*_args: Any) -> FakeProcess:
        nonlocal factory_calls
        factory_calls += 1
        return FakeProcess()

    manager._process_factory = tracking_factory
    client._transport = httpx.MockTransport(_consumer_handler(api, {"cam1": MAX_TOTAL_CONSUMERS}))
    try:
        await manager.start()
        await manager.ensure_stream("cam1", "rtsp://example/cam1")
        assert factory_calls == 1

        await manager.check_stream_consumers()
        assert factory_calls == 2
        status = manager.consumer_status()
        assert status["process_restarts"] == 1
        assert status["total"] == 0
        assert manager.streams["cam1"] == "rtsp://example/cam1"

        await manager.check_stream_consumers()
        assert factory_calls == 2
        assert manager.consumer_status()["process_restarts"] == 1
    finally:
        await manager.stop()
        await client.aclose()


async def test_recycle_stream_deletes_and_reregisters_preserving_source(
    tmp_path: Any,
) -> None:
    """TR-8: recycle_stream deletes and re-registers while preserving the source."""
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.start()
        source = "rtsp://example/cam1"
        await manager.ensure_stream("cam1", source)
        assert api.puts == [("cam1", source)]
        manager.record_stream_error("cam1", RuntimeError("transient stream failure"))
        assert manager.stream_health("cam1")["consecutive_failures"] == 1

        assert await manager.recycle_stream("cam1") is True
        assert api.deletes == ["cam1"]
        assert api.puts == [("cam1", source), ("cam1", source)]
        assert manager.streams["cam1"] == source
        assert api.streams["cam1"] == source
        assert manager.stream_health("cam1")["consecutive_failures"] == 0

        puts_before = len(api.puts)
        deletes_before = len(api.deletes)
        assert await manager.recycle_stream("unknown") is False
        assert len(api.puts) == puts_before
        assert len(api.deletes) == deletes_before
    finally:
        await manager.stop()
        await client.aclose()


async def test_recycle_stream_single_flight_across_concurrent_callers(tmp_path: Any) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.start()
        source = "rtsp://example/cam1"
        await manager.ensure_stream("cam1", source)
        results = await asyncio.gather(
            manager.recycle_stream("cam1"),
            manager.recycle_stream("cam1"),
        )
        assert results == [True, True]
        assert api.deletes == ["cam1"]
        assert manager.streams["cam1"] == source
        assert api.streams["cam1"] == source
    finally:
        await manager.stop()
        await client.aclose()


async def test_probe_stream_reregisters_missing_stream_and_fails_when_stopped(
    tmp_path: Any,
) -> None:
    api = FakeGo2Rtc()
    manager, client = _manager(tmp_path, api)
    try:
        await manager.start()
        source = "rtsp://example/cam1"
        await manager.ensure_stream("cam1", source)
        api.streams.pop("cam1", None)
        assert await manager.probe_stream("cam1") is True
        assert api.streams["cam1"] == source
        assert manager.streams["cam1"] == source
        assert await manager.probe_stream("unknown") is False
        await manager.stop()
        assert await manager.probe_stream("cam1") is False
    finally:
        await client.aclose()
