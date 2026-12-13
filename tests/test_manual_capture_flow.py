"""Manual capture flow: auth, buffered/on-demand media, timeline events, UI contracts."""

from __future__ import annotations

import struct
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.continuous_recorder import ClipWindowInfo, ContinuousRecorderService
from lookout.adapters.sqlite.repository import _row_to_event
from lookout.adapters.web.app import create_app
from lookout.adapters.web.helpers import build_camera_card_data
from lookout.adapters.web.serialization import serialize_event
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig
from lookout.domain.errors import CaptureFailedError
from lookout.domain.frame_window import TimeWindow, WindowPolicy
from lookout.domain.models import CameraEvent, DetectionMetrics, EventCategory, ThreatLevel

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
STATIC = ROOT / "src/lookout/adapters/web/static"
DOCS = ROOT / "docs/HOME_ASSISTANT.md"

JPEG = b"\xff\xd8\xff\xe0" + b"manual-frame" * 32 + b"\xff\xd9"
CLIP = b"\x00\x00\x00\x18ftypmp42" + b"manual-clip" * 32
BUFFER_FRAME = b"\xff\xd8\xff\xe0" + b"buffer-frame" * 16 + b"\xff\xd9"
BUFFER_FPS = 2.0
SPAN_TOLERANCE = 0.5


@pytest.fixture(autouse=True)
def _clear_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOKOUT_API_KEY", raising=False)


def _config(tmp_path: Path, **camera_kwargs: Any) -> LookoutConfig:
    camera_kwargs.setdefault("name", "Cam 1")
    camera_kwargs.setdefault("stream_url", "rtsp://127.0.0.1/cam1")
    return LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "lookout.db"),
        ),
        cameras=[CameraConfig(id="cam1", **camera_kwargs)],
    )


class FakeRecorder:
    def __init__(self, frame: bytes | None = None, clip: Path | None = None) -> None:
        self.frame = frame
        self.clip = clip

    def latest_frame(self, _camera_id: str) -> bytes | None:
        return self.frame

    def window_policy(self) -> WindowPolicy:
        return WindowPolicy()

    def effective_window_policy(self, duration: float | None = None) -> WindowPolicy:
        base = WindowPolicy()
        if duration and float(duration) > 0:
            pre = min(base.pre_seconds, float(duration) / 2.0)
            return WindowPolicy(pre_seconds=pre, post_seconds=float(duration) - pre)
        return base

    def clip_window(self, *_args: Any, **_kwargs: Any) -> Path | None:
        return self.clip

    def buffer_stats(self, _camera_id: str) -> dict[str, int]:
        return {"frames": 1 if self.frame else 0}


class FakePtz:
    def __init__(self, tmp_path: Path, *, fail: bool = False) -> None:
        self.tmp_path = tmp_path
        self.fail = fail

    async def capture_snapshot(self, camera_id: str) -> str:
        if self.fail:
            raise CaptureFailedError("adapter exploded")
        path = self.tmp_path / f"{camera_id}-on-demand.jpg"
        path.write_bytes(JPEG)
        return str(path)

    async def record_clip(self, camera_id: str, duration: float | None = None) -> str:
        if self.fail:
            raise CaptureFailedError("adapter exploded")
        path = self.tmp_path / f"{camera_id}-on-demand.mp4"
        path.write_bytes(CLIP)
        return str(path)

    async def stop(self, _camera_id: str, **_kwargs: Any) -> dict[str, str]:
        return {"status": "ok"}


class ClipRecorder:
    """Recorder double whose clip_window writes a fresh MP4 each call."""

    def __init__(self, tmp_path: Path, poster: bytes | None = JPEG) -> None:
        self.tmp_path = tmp_path
        self.poster = poster

    def latest_frame(self, _camera_id: str) -> bytes | None:
        return self.poster

    def window_policy(self) -> WindowPolicy:
        return WindowPolicy()

    def effective_window_policy(self, duration: float | None = None) -> WindowPolicy:
        return FakeRecorder().effective_window_policy(duration)

    def clip_window(self, _camera_id: str, _anchor: Any, **_kwargs: Any) -> Path:
        out = self.tmp_path / "buffered-clip.mp4"
        out.write_bytes(CLIP)
        return out


class InfoClipRecorder(ClipRecorder):
    """Recorder double exposing the actual encoded media span."""

    def clip_window_info(self, _camera_id: str, anchor: Any, **_kwargs: Any) -> ClipWindowInfo:
        out = self.tmp_path / "buffered-clip.mp4"
        out.write_bytes(CLIP)
        return ClipWindowInfo(
            path=out,
            window=TimeWindow(start=anchor, end=anchor + timedelta(seconds=10)),
            partial=True,
            partial_reason="pre_roll_unavailable",
        )


def _build(tmp_path: Path, recorder: Any = None, ptz: Any = None, **camera_kwargs: Any):
    app = create_app(config=_config(tmp_path, **camera_kwargs))
    app.state.api_key = None
    app.state.continuous_recorder = recorder
    if ptz is not None:
        app.state.ptz_service = ptz
    return app, TestClient(app)


def _span_probe(path: Path | str, **_kwargs: Any) -> float:
    return struct.unpack(">d", Path(path).read_bytes())[0]


def _install_span_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub ffmpeg so the file duration is the encoded frame count over fps."""

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        fps = float(cmd[cmd.index("-framerate") + 1])
        frames = len(kwargs.get("input") or b"") // len(BUFFER_FRAME)
        output = Path(cmd[-1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(struct.pack(">d", frames / fps))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr("lookout.adapters.continuous_recorder.subprocess.run", fake_run)
    monkeypatch.setattr("lookout.adapters.continuous_recorder._probe_duration", _span_probe)


def _buffered_recorder(
    app: Any, *, seconds: float, stale: float = 0.4, fps: float = BUFFER_FPS
) -> ContinuousRecorderService:
    """Build a real recorder whose ``fps`` grid ends ``stale`` seconds before now."""
    recorder = ContinuousRecorderService(
        config=app.state.config,
        cameras=app.state.config.cameras,
        storage_base_path=str(app.state.media_dir),
    )
    end = datetime.now(UTC) - timedelta(seconds=stale)
    count = max(1, int(seconds * fps))
    for index in range(count):
        recorder.ingest_frame(
            "cam1", BUFFER_FRAME, at=end - timedelta(seconds=(count - 1 - index) / fps)
        )
    return recorder


# TR-1 / AC1
def test_local_control_routes_allow_requests_without_a_configured_key(tmp_path: Path) -> None:
    ptz = FakePtz(tmp_path)
    app, client = _build(tmp_path, recorder=FakeRecorder(), ptz=ptz, ptz_enabled=True)
    assert app.state.api_key is None

    assert client.post("/api/cameras/cam1/snapshot").status_code == 200
    assert client.post("/api/cameras/cam1/record", json={"duration": 10}).status_code == 200
    assert client.post("/api/cameras/cam1/ptz", json={"action": "stop"}).status_code != 401
    assert client.post("/api/cameras/cam1/stream/restart").status_code != 401
    assert client.post("/api/cameras/cam1/stream/toggle", json={}).status_code != 401


# TR-2 / AC2
def test_local_control_routes_enforce_a_configured_key(tmp_path: Path) -> None:
    ptz = FakePtz(tmp_path)
    app, client = _build(tmp_path, recorder=FakeRecorder(), ptz=ptz)
    app.state.api_key = "secret"

    missing = client.post("/api/cameras/cam1/snapshot")
    assert missing.status_code == 401
    assert missing.json()["detail"] == "API key required"

    wrong = client.post("/api/cameras/cam1/snapshot", headers={"X-API-Key": "nope"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == "Invalid API key"

    assert (
        client.post("/api/cameras/cam1/snapshot", headers={"X-API-Key": "secret"}).status_code
        == 200
    )
    assert (
        client.post(
            "/api/cameras/cam1/snapshot",
            headers={"Authorization": "Bearer secret"},
        ).status_code
        == 200
    )


# TR-3 / AC2
def test_public_config_reports_api_key_required_without_leaking_it() -> None:
    app = create_app(config=LookoutConfig(api_key="top-secret"))
    client = TestClient(app)
    response = client.get("/api/config/public")
    assert response.status_code == 200
    body = response.json()
    assert body["api_key_required"] is True
    assert "top-secret" not in response.text


# TR-4 / AC4
def test_buffered_snapshot_creates_unique_event_media_and_keeps_cache(tmp_path: Path) -> None:
    base = tmp_path / "data"
    canonical = base / "snapshots" / "cam1.jpg"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(b"CANONICAL-CACHE")

    recorder = FakeRecorder(frame=JPEG)
    _app, client = _build(tmp_path, recorder=recorder)
    response = client.post("/api/cameras/cam1/snapshot")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "buffer"
    event = body["event"]
    assert event["category"] == "manual_capture"
    assert event["snapshot_uri"].startswith("/media/snapshots/events/cam1_manual_")
    assert event["snapshot_uri"].endswith(".jpg")

    unique = base / event["snapshot_uri"].removeprefix("/media/")
    assert unique.is_file()
    assert unique.read_bytes() == JPEG
    assert canonical.read_bytes() == b"CANONICAL-CACHE"

    listed = client.get("/api/events", params={"category": "manual_capture"}).json()
    assert len(listed["events"]) == 1
    assert listed["events"][0]["id"] == event["id"]


# TR-5 / AC5
def test_buffered_clip_reports_window_and_serves_download(tmp_path: Path) -> None:
    _app, client = _build(tmp_path, recorder=ClipRecorder(tmp_path))
    response = client.post("/api/cameras/cam1/record", json={"duration": 10})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "buffer"
    assert body["window"] == {"pre": 5.0, "post": 5.0}
    assert body["result"]["window"] == {"pre": 5.0, "post": 5.0}

    event = body["event"]
    assert event["media_uri"].startswith("/media/events/cam1_manual_")
    assert event["media_uri"].endswith(".mp4")
    download = client.get(event["media_uri"])
    assert download.status_code == 200
    assert download.content == CLIP
    assert download.headers.get("accept-ranges") == "bytes"


# TR-6 / AC5
def test_clip_window_respects_non_default_duration(tmp_path: Path) -> None:
    _app, client = _build(tmp_path, recorder=ClipRecorder(tmp_path))
    response = client.post("/api/cameras/cam1/record", json={"duration": 4})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["window"] == {"pre": 2.0, "post": 2.0}
    assert body["event"]["duration"] == 4.0
    assert body["event"]["metrics"]["duration_seconds"] == 4.0


# TR-17 / AC4
def test_buffered_ten_second_request_reports_probed_media_duration(tmp_path: Path) -> None:
    app, client = _build(tmp_path, recorder=InfoClipRecorder(tmp_path))
    app.state.clip_duration_probe = lambda _path: 10.0

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["window"] == {"pre": 0.0, "post": 10.0}
    assert body["event"]["metrics"]["duration_seconds"] == 10.0
    assert body["event"]["metadata"]["clip_duration_seconds"] == 10.0
    assert body["event"]["metadata"]["clip_partial"] is True


# TR-12 / AC1, AC4
def test_buffered_ten_second_request_anchor_at_now_matches_file_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = _build(tmp_path, recorder=None, continuous_recording=True)
    _install_span_encoder(monkeypatch)
    recorder = _buffered_recorder(app, seconds=43.0)
    app.state.continuous_recorder = recorder
    app.state.clip_duration_probe = _span_probe

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    metadata = body["event"]["metadata"]
    duration = metadata["clip_duration_seconds"]
    assert metadata["clip_requested_duration_seconds"] == 10.0
    assert duration == pytest.approx(10.0, abs=SPAN_TOLERANCE)
    assert body["window"]["pre"] + body["window"]["post"] == pytest.approx(duration, abs=0.05)
    assert metadata["clip_partial"] is False
    assert metadata["clip_resolved_span_seconds"] == 10.0


# 0.10.4 hotfix: a sparse camera must still fill the requested now-anchor span.
def test_buffered_sparse_camera_now_anchor_matches_file_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = _build(tmp_path, recorder=None, continuous_recording=True)
    _install_span_encoder(monkeypatch)
    recorder = _buffered_recorder(app, seconds=43.0, fps=0.5)
    app.state.continuous_recorder = recorder
    app.state.clip_duration_probe = _span_probe

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    metadata = body["event"]["metadata"]
    duration = metadata["clip_duration_seconds"]
    assert duration == pytest.approx(10.0, abs=SPAN_TOLERANCE)
    assert metadata["clip_partial"] is False
    assert body["window"]["pre"] + body["window"]["post"] == pytest.approx(duration, abs=0.05)


# TR-13 / AC2, AC4
def test_buffered_clip_window_total_matches_probed_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, client = _build(tmp_path, recorder=None, continuous_recording=True)
    _install_span_encoder(monkeypatch)
    recorder = _buffered_recorder(app, seconds=8.0)
    app.state.continuous_recorder = recorder
    app.state.clip_duration_probe = _span_probe

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    metadata = body["event"]["metadata"]
    duration = metadata["clip_duration_seconds"]
    assert duration == pytest.approx(7.5, abs=SPAN_TOLERANCE)
    assert metadata["clip_partial"] is True
    assert metadata["clip_partial_reason"] == "buffer_underflow"
    assert body["window"]["pre"] + body["window"]["post"] == pytest.approx(duration, abs=0.05)


# TR-18 / AC4
def test_on_demand_clip_reports_probed_duration_and_starts_at_request(tmp_path: Path) -> None:
    app, client = _build(
        tmp_path,
        recorder=FakeRecorder(frame=None, clip=None),
        ptz=FakePtz(tmp_path),
    )
    app.state.clip_duration_probe = lambda _path: 7.5

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "on_demand"
    assert body["event"]["metrics"]["duration_seconds"] == 7.5
    assert body["window"] == {"pre": 0.0, "post": 7.5}


# TR-7 / AC6
def test_capture_falls_back_to_on_demand_without_continuous_recording(
    tmp_path: Path,
) -> None:
    _app, client = _build(
        tmp_path,
        recorder=FakeRecorder(frame=None, clip=None),
        ptz=FakePtz(tmp_path),
    )

    snap = client.post("/api/cameras/cam1/snapshot")
    assert snap.status_code == 200, snap.text
    assert snap.json()["source"] == "on_demand"
    snap_uri = snap.json()["event"]["snapshot_uri"]
    assert snap_uri.startswith("/media/snapshots/events/")
    assert "/mock/" not in snap.text
    assert (tmp_path / "data" / snap_uri.removeprefix("/media/")).is_file()

    clip = client.post("/api/cameras/cam1/record", json={"duration": 10})
    assert clip.status_code == 200, clip.text
    assert clip.json()["source"] == "on_demand"
    clip_uri = clip.json()["event"]["media_uri"]
    assert clip_uri.startswith("/media/events/")
    assert "/mock/" not in clip.text
    assert (tmp_path / "data" / clip_uri.removeprefix("/media/")).is_file()


# TR-8 / AC7
def test_capture_failure_returns_502_without_mock_paths(tmp_path: Path) -> None:
    _app, client = _build(tmp_path, recorder=FakeRecorder(), ptz=FakePtz(tmp_path))
    before = client.get("/api/events").json()["total"]

    app = client.app
    app.state.ptz_service = FakePtz(tmp_path, fail=True)
    failure = client.post("/api/cameras/cam1/snapshot")
    assert failure.status_code == 502, failure.text
    assert "cam1" in failure.json()["detail"]
    assert client.get("/api/events").json()["total"] == before
    assert "/mock/" not in failure.text


# TR-9 / AC8, AC10
@pytest.mark.asyncio
async def test_manual_capture_broadcasts_event_and_skips_notifications(tmp_path: Path) -> None:
    app, client = _build(tmp_path, recorder=FakeRecorder(frame=JPEG))

    class SpyNotification:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def send_notification(self, **kwargs: Any) -> None:
            self.calls.append(kwargs)

    spy = SpyNotification()
    app.state.event_service.notification = spy
    broadcasts: list[Any] = []
    original = app.state.broadcast_hub.broadcast_event

    async def record(event: Any) -> None:
        broadcasts.append(event)
        await original(event)

    app.state.broadcast_hub.broadcast_event = record

    response = client.post("/api/cameras/cam1/snapshot")
    assert response.status_code == 200, response.text
    event_id = response.json()["event"]["id"]

    assert [event.id for event in broadcasts] == [event_id]
    assert spy.calls == []

    saved = await app.state.repository.get_by_id(event_id)
    assert saved is not None
    assert app.state.event_service.should_notify(saved) is False


# TR-10 / AC9
def test_manual_event_serialization_includes_duration_and_metadata() -> None:
    event = CameraEvent(
        id="manual-1",
        camera_id="cam1",
        timestamp=datetime.now(UTC),
        category=EventCategory.MANUAL_CAPTURE,
        threat_level=ThreatLevel.INFO,
        summary="Manual clip on camera cam1",
        metrics=DetectionMetrics(duration_seconds=10.0),
        metadata={"kind": "manual_capture", "capture_type": "clip"},
    )
    payload = serialize_event(event)
    assert payload["category"] == "manual_capture"
    assert payload["duration"] == 10.0
    assert payload["is_manual_capture"] is True
    assert payload["metadata"]["kind"] == "manual_capture"


# TR-11 / AC9
def test_repository_degrades_unknown_category_to_abstained() -> None:
    row = {
        "id": "future-1",
        "camera_id": "cam1",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "category": "mystery_future_category",
        "threat_level": int(ThreatLevel.LOW),
        "summary": "Future event",
        "metrics_json": "{}",
        "provenance_json": "[]",
        "resident_id": None,
        "pet_id": None,
        "media_uri": None,
        "snapshot_uri": None,
        "metadata_json": "{}",
        "bookmarked": False,
    }
    event = _row_to_event(row)  # type: ignore[arg-type]
    assert event.category == EventCategory.ABSTAINED


# TR-12 / AC5
def test_camera_card_exposes_record_duration_and_capture_mode() -> None:
    cam = CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://127.0.0.1/cam1")
    on_demand = build_camera_card_data(cam, buffer_frames=0)
    assert on_demand["capture_mode"] == "on_demand"
    assert on_demand["record_duration"] == 10.0
    assert on_demand["buffer_available"] is False

    instant = build_camera_card_data(cam, buffer_frames=3)
    assert instant["capture_mode"] == "instant"
    assert instant["buffer_available"] is True


# TR-13 / AC9, AC10, AC11, AC12
def test_manual_capture_ui_contract() -> None:
    filters = (JS_DIR / "components/filters.js").read_text(encoding="utf-8")
    timeline = (JS_DIR / "components/timeline.js").read_text(encoding="utf-8")
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    app_js = (JS_DIR / "app.js").read_text(encoding="utf-8")
    live_grid = (JS_DIR / "components/live-grid.js").read_text(encoding="utf-8")
    docs = DOCS.read_text(encoding="utf-8")

    assert '{ id: "manual_capture", label: "Manual" }' in filters
    assert "media-badge-manual" in timeline and "manual_capture" in timeline
    assert 'id="capture-snapshot-btn"' in index
    assert 'id="capture-record-btn"' in index
    assert app_js.count("new CaptureController(") == 1
    assert "tile-menu-btn" in live_grid
    assert 'mkBtn("📸"' not in live_grid
    assert "Manual captures" in docs and "MQTT event" in docs


# TR-14 / AC3, AC11, AC13
def test_manual_capture_dom_harness_executes() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/manual_capture_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


def _install_audio_probe(app: Any, duration: float | None) -> None:
    app.state.media_audio_extractor = SimpleNamespace(probe_audio_duration=lambda _path: duration)


def test_buffered_clip_reports_partial_audio_span(tmp_path: Path) -> None:
    """TR-19: short audio reports ``audio_partial`` with the analyzed span."""
    app, client = _build(tmp_path, recorder=InfoClipRecorder(tmp_path))
    app.state.clip_duration_probe = lambda _path: 10.0
    _install_audio_probe(app, 6.0)

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    metadata = response.json()["event"]["metadata"]
    assert metadata["audio_state"] == "audio_partial"
    assert metadata["audio_reason"] == "audio_shorter_than_window"
    assert metadata["audio_duration_seconds"] == pytest.approx(6.0)
    assert metadata["audio_started_at"] == metadata["clip_started_at"]
    started = datetime.fromisoformat(metadata["clip_started_at"])
    ended = datetime.fromisoformat(metadata["audio_ended_at"])
    assert (ended - started).total_seconds() == pytest.approx(6.0, abs=0.01)


def test_buffered_clip_audio_shorter_by_under_half_second_stays_present(
    tmp_path: Path,
) -> None:
    """TR-20: the ±0.5 s tolerance does not mislabel near-full audio as partial."""
    app, client = _build(tmp_path, recorder=InfoClipRecorder(tmp_path))
    app.state.clip_duration_probe = lambda _path: 10.0
    _install_audio_probe(app, 9.6)

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    metadata = response.json()["event"]["metadata"]
    assert metadata["audio_state"] == "audio_present"
    assert metadata["audio_reason"] is None


def test_buffered_clip_without_audio_track_reports_unavailable(tmp_path: Path) -> None:
    """TR-21: no readable audio stays honestly ``audio_unavailable``."""
    app, client = _build(tmp_path, recorder=InfoClipRecorder(tmp_path))
    app.state.clip_duration_probe = lambda _path: 10.0
    _install_audio_probe(app, None)

    response = client.post("/api/cameras/cam1/record", json={"duration": 10})

    assert response.status_code == 200, response.text
    metadata = response.json()["event"]["metadata"]
    assert metadata["audio_state"] == "audio_unavailable"
    assert metadata["audio_reason"] == "no_audio_track"
    assert metadata["audio_started_at"] is None
    assert metadata["audio_ended_at"] is None
