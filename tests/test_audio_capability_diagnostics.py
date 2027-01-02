"""Per-camera audio capability detection, diagnostics, health, and toggles (#346)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.audio_capability import CameraAudioCapabilityDetector
from lookout.adapters.continuous_recorder import ContinuousRecorderService
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.runtime_health import RuntimeHealthProbe
from lookout.adapters.web.app import create_app
from lookout.adapters.web.serialization import serialize_event
from lookout.audio_probe import probe_audio_stream
from lookout.config.schema import (
    CameraConfig,
    LookoutConfig,
    StorageConfig,
    TranscodeConfig,
    resolve_record_audio,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

_NO_AUDIO_STDOUT = b'{"streams": []}'
_AAC_STDOUT = (
    b'{"streams":[{"codec_type":"audio","codec_name":"aac",'
    b'"sample_rate":"48000","duration":"5.0"}]}'
)


class _Completed:
    def __init__(self, stdout: bytes = b"{}", returncode: int = 0) -> None:
        self.stdout = stdout
        self.stderr = b""
        self.returncode = returncode


def test_probe_audio_stream_reports_codec_and_sample_rate() -> None:
    """TR-17: probe reports codec/sample rate, no-track, and unprobeable reasons."""
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> _Completed:
        calls.append(cmd)
        return _Completed(_AAC_STDOUT)

    probe = probe_audio_stream("clip.mp4", runner=runner)
    assert probe.has_audio is True
    assert probe.codec_name == "aac"
    assert probe.sample_rate == 48000
    assert probe.duration_seconds == 5.0
    assert probe.reason is None

    empty = probe_audio_stream("clip.mp4", runner=lambda *a, **k: _Completed(_NO_AUDIO_STDOUT))
    assert empty.has_audio is False
    assert empty.reason == "no_audio_track"

    failed = probe_audio_stream("clip.mp4", runner=lambda *a, **k: _Completed(b"{}", 1))
    assert failed.has_audio is False
    assert failed.reason == "media_unprobeable"


def test_camera_audio_capability_detector_caches_and_bounds_probes() -> None:
    """TR-18: detector caches per camera, honors TTL/force/invalidate, and bounds."""
    calls: list[str] = []
    now = [datetime(2027, 1, 1, 12, 0, tzinfo=UTC)]

    def clock() -> datetime:
        return now[0]

    def runner(cmd: list[str], **kwargs: Any) -> _Completed:
        calls.append(cmd[-1])
        return _Completed(_AAC_STDOUT)

    detector = CameraAudioCapabilityDetector(
        runner=runner, clock=clock, ttl_seconds=300.0, max_candidates=2
    )

    empty = detector.detect("empty", [])
    assert empty["has_audio"] is None
    assert empty["reason"] == "no_media"
    assert calls == []

    first = detector.detect("cam1", [("clip", "a.mp4")])
    assert len(calls) == 1
    assert first["cached"] is False
    assert first["source"] == "clip"
    assert first["last_checked"]
    assert first["has_audio"] is True

    second = detector.detect("cam1", [("clip", "a.mp4")])
    assert second["cached"] is True
    assert len(calls) == 1

    now[0] += timedelta(seconds=301)
    third = detector.detect("cam1", [("clip", "a.mp4")])
    assert third["cached"] is False
    assert len(calls) == 2

    detector.detect("cam2", [("clip", "b.mp4")])
    assert len(calls) == 3
    assert detector.snapshot("cam1")["last_checked"] == third["last_checked"]

    detector.invalidate("cam1")
    detector.detect("cam1", [("clip", "a.mp4")])
    assert len(calls) == 4
    assert detector.snapshot()["cam1"]["has_audio"] is True

    bad_calls: list[str] = []

    def bad_runner(cmd: list[str], **kwargs: Any) -> _Completed:
        bad_calls.append(cmd[-1])
        return _Completed(b"{}", 1)

    bounded = CameraAudioCapabilityDetector(
        runner=bad_runner, clock=clock, ttl_seconds=300.0, max_candidates=2
    )
    bounded_result = bounded.detect(
        "cam3",
        [("clip", "bad1"), ("clip", "bad2"), ("clip", "bad3")],
    )
    assert len(bad_calls) == 2
    assert bounded_result["reason"] == "media_unprobeable"


def _ring_config(tmp_path: Path, *, record_audio: bool | None = True) -> LookoutConfig:
    storage = tmp_path / "data"
    events = storage / "events"
    events.mkdir(parents=True, exist_ok=True)
    (events / "front_door_evt-1.mp4").write_bytes(b"fake-mp4")
    return LookoutConfig(
        storage=StorageConfig(base_path=str(storage), database_path=str(storage / "lookout.db")),
        cameras=[
            CameraConfig(
                id="front_door",
                name="Front Door",
                stream_url="rtsp://127.0.0.1/front",
                native_provider="ring",
                record_audio=record_audio,
            )
        ],
    )


def _no_audio_detector(calls: list[list[str]]) -> CameraAudioCapabilityDetector:
    def runner(cmd: list[str], **kwargs: Any) -> _Completed:
        calls.append(cmd)
        return _Completed(_NO_AUDIO_STDOUT)

    return CameraAudioCapabilityDetector(runner=runner, ttl_seconds=300.0)


def test_diagnostics_reports_audio_capability_and_ring_no_audio_explanation(
    tmp_path: Path,
) -> None:
    """TR-19: diagnostics exposes capability and honestly explains no_audio_track."""
    calls: list[list[str]] = []
    config = _ring_config(tmp_path)
    app = create_app(config=config, repository=InMemoryEventRepository())
    app.state.audio_capability_detector = _no_audio_detector(calls)
    with TestClient(app) as client:
        res = client.get("/api/cameras/front_door/diagnostics")
        assert res.status_code == 200, res.text
        body = res.json()
        cap = body["audio"]["capability"]
        assert cap["available"] is True
        assert cap["has_audio"] is False
        assert cap["codec"] is None
        assert cap["sample_rate"] is None
        assert cap["last_checked"]
        assert cap["reason"] == "no_audio_track"
        assert cap["source"] == "clip"
        explanation = cap["explanation"] or ""
        assert "audio track" in explanation.lower()
        assert "Ring" in explanation
        assert body["audio"]["record_audio"] is True
        assert body["audio"]["enabled"] is True

        app.state.audio_capability_detector = None
        missing = client.get("/api/cameras/front_door/diagnostics").json()
        missing_cap = missing["audio"]["capability"]
        assert missing_cap["available"] is False
        assert missing_cap["has_audio"] is None
        assert missing_cap["codec"] is None
        assert missing_cap["sample_rate"] is None
        assert missing_cap["last_checked"] is None
        assert missing_cap["reason"] is None


@pytest.mark.asyncio
async def test_health_surfaces_per_camera_audio_capability(tmp_path: Path) -> None:
    """TR-20: /health exposes cached capabilities without degrading status."""
    calls: list[list[str]] = []
    storage = tmp_path / "data"
    events = storage / "events"
    events.mkdir(parents=True)
    (events / "cam1_evt-1.mp4").write_bytes(b"fake-mp4")
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(storage), database_path=str(storage / "lookout.db")),
        cameras=[
            CameraConfig(
                id="cam1",
                name="Camera 1",
                stream_url="rtsp://127.0.0.1/cam1",
            )
        ],
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    detector = _no_audio_detector(calls)
    app.state.audio_capability_detector = detector
    now = datetime.now(UTC)
    probe = RuntimeHealthProbe(
        config=config.runtime_health,
        state=app.state,
        repository=InMemoryEventRepository(),
        clock=lambda: now,
        process_reader=lambda: {
            "pid_count": 4,
            "pid_max": 2048,
            "pid_percent": 4 / 2048,
            "zombie_count": 0,
            "zombies_by_comm": {},
        },
    )

    first = await probe.collect()
    assert first["status"] == "ok"
    cap = first["checks"]["audio"]["capabilities"]["cam1"]
    assert cap["has_audio"] is False
    assert cap["codec"] is None
    assert cap["sample_rate"] is None
    assert cap["last_checked"]
    assert cap["reason"] == "no_audio_track"
    assert len(calls) == 1

    second = await probe.collect()
    assert len(calls) == 1
    assert second["status"] == "ok"


def test_per_camera_record_audio_toggle_persists_and_is_honored(tmp_path: Path) -> None:
    """TR-21: tri-state record_audio persists, resolves, and controls ffmpeg audio."""
    storage = tmp_path / "data"
    storage.mkdir(parents=True, exist_ok=True)
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(storage), database_path=str(storage / "lookout.db")),
        transcode=TranscodeConfig(record_audio=True),
        cameras=[
            CameraConfig(
                id="cam1",
                name="Cam 1",
                stream_url="rtsp://127.0.0.1/cam1",
                audio_classification_enabled=True,
            )
        ],
    )
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "config.yaml",
    )
    with TestClient(app) as client:
        patched = client.patch("/api/cameras/cam1/settings", json={"record_audio": False})
        assert patched.status_code == 200, patched.text
        cam = next(c for c in app.state.config.cameras if c.id == "cam1")
        assert cam.record_audio is False
        assert resolve_record_audio("cam1", app.state.config) is False
        card = client.get("/api/cameras").json()["cameras"][0]
        assert card["record_audio"] is False
        assert card["record_audio_effective"] is False

        cmd = ContinuousRecorderService(
            config=app.state.config, cameras=[], storage_base_path=str(tmp_path / "rec")
        ).build_ffmpeg_command("cam1")
        joined = " ".join(cmd)
        assert "-an" in cmd
        assert "-c:a aac" not in joined

        cleared = client.patch("/api/cameras/cam1/settings", json={"record_audio": None})
        assert cleared.status_code == 200, cleared.text
        assert next(c for c in app.state.config.cameras if c.id == "cam1").record_audio is None
        assert resolve_record_audio("cam1", app.state.config) is True

        cls = client.patch(
            "/api/cameras/cam1/settings", json={"audio_classification_enabled": False}
        )
        assert cls.status_code == 200, cls.text
        cam = next(c for c in app.state.config.cameras if c.id == "cam1")
        assert cam.audio_classification_enabled is False
        assert cam.record_audio is None

        again = client.patch("/api/cameras/cam1/settings", json={"record_audio": True})
        assert again.status_code == 200, again.text
        cam = next(c for c in app.state.config.cameras if c.id == "cam1")
        assert cam.record_audio is True
        assert cam.audio_classification_enabled is False


def test_audio_unavailable_event_includes_no_audio_track_explanation() -> None:
    """TR-22: serialized events explain no_audio_track additively."""
    event = CameraEvent(
        id="evt-1",
        camera_id="front_door",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected",
        metadata={"audio_state": "audio_unavailable", "audio_reason": "no_audio_track"},
    )
    payload = serialize_event(event)
    assert payload["audio_state"] == "audio_unavailable"
    assert payload["audio_reason"] == "no_audio_track"
    explanation = payload["audio_explanation"]
    assert isinstance(explanation, str)
    assert "audio track" in explanation
    assert "Ring" in explanation
