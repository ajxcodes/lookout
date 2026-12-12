"""Per-camera diagnostics API: aggregation, redaction, logs, and read-only checks."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.native_stream_manager import rtsp_diagnostics
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    ContinuousRecordingConfig,
    LookoutConfig,
    RuntimeHealthConfig,
    StorageConfig,
)

SECRET = "rtsp://user:pass@10.0.0.5/live?token=SECRET"
STAMP = datetime.now(UTC).isoformat()


class FakeRecorder:
    """Mutable recorder double exposing the real ``status()`` contract."""

    def __init__(self, entry: dict[str, Any]) -> None:
        self.entry = entry

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"cam1": self.entry}


class FakeManager:
    api_url = "http://127.0.0.1:1984"
    requested_rtsp_port = 8554
    rtsp_port = 8554
    rtsp_port_source = "configured"
    rtsp_bound = True
    rtsp_port_conflict = False
    last_bind_error = None

    def __init__(
        self,
        *,
        streams: dict[str, str] | None = None,
        health: dict[str, Any] | None = None,
    ) -> None:
        self.streams = streams or {}
        self._health = health or {
            "status": "ok",
            "classification": "unknown",
            "error": None,
            "consecutive_failures": 0,
            "retry_after_seconds": 0.0,
        }

    def stream_health(self, camera_id: str) -> dict[str, Any]:
        return dict(self._health)

    async def _stream_exists(self, camera_id: str) -> bool:
        return True

    async def stream_codecs(self, camera_id: str) -> list[str]:
        return ["H264"]


class FakeAudio:
    def __init__(self, status: dict[str, Any]) -> None:
        self._status = status

    def status(self) -> dict[str, Any]:
        return dict(self._status)


class FakeDispatcher:
    async def ping(self) -> dict[str, Any]:
        return {"sent": True, "status_code": 200, "message": "ok"}


class FakeTarget:
    target_type = "ntfy"

    def __init__(self) -> None:
        self.dispatcher = FakeDispatcher()
        self.destination = "https://ntfy.sh/topic"
        self.last_attempt_at = datetime.now(UTC)
        self.last_success_at = datetime.now(UTC)
        self.last_failure_at = None
        self.last_error = None


class FakeRuntime:
    def __init__(self, destination: str = "https://ntfy.sh/topic") -> None:
        self.target = FakeTarget()
        self.recorded: tuple[str, dict[str, Any]] | None = None
        self._status = {
            "configured": True,
            "ok": True,
            "reasons": [],
            "targets": [
                {
                    "name": "t1",
                    "target_type": "ntfy",
                    "enabled": True,
                    "destination": destination,
                    "last_success_at": None,
                    "last_failure_at": None,
                    "last_error": None,
                }
            ],
        }

    def status(self) -> dict[str, Any]:
        return dict(self._status)

    def target_for(self, name: str) -> FakeTarget | None:
        return self.target if name == "t1" else None

    def record_test_result(self, name: str, result: dict[str, Any]) -> None:
        self.recorded = (name, result)


def _config(tmp_path: Path, *, stream_url: str = "rtsp://localhost:8554/front") -> LookoutConfig:
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return LookoutConfig(
        system_name="diagnostics-test",
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "data" / "lookout.db"),
        ),
        continuous_recording=ContinuousRecordingConfig(enabled=False),
        runtime_health=RuntimeHealthConfig(enabled=False),
        cameras=[
            CameraConfig(
                id="cam1",
                name="Front",
                stream_url=stream_url,
                stream_mode="on_demand",
                continuous_recording=False,
                record_audio=True,
            )
        ],
    )


def _local_detection(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "enabled": True,
        "mode": "local",
        "running": True,
        "candidates": 4,
        "deduped": 1,
        "dropped_busy": 0,
        "sampling_errors": 0,
        "consecutive_sampling_failures": 0,
        "sampling_interval_seconds": 6.0,
        "threshold": 0.015,
        "min_frames": 1,
        "cooldown_seconds": 30.0,
        "ai_runs": 2,
        "ai_classified": 2,
        "recorded": 1,
        "last_motion_at": STAMP,
        "last_ai_at": None,
        "last_recorded_at": None,
        "last_sampling_error": None,
        "last_sampling_error_at": None,
        "last_successful_sample_at": STAMP,
        "last_sampling_recovered_at": None,
        "sampling_status": "ok",
        "sampling_status_detail": "sampling healthy; last frame 1s ago",
    }
    base.update(overrides)
    return base


def _entry(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "camera_id": "cam1",
        "enabled": True,
        "supported": True,
        "state": "recording",
        "running": True,
        "healthy": True,
        "last_segment": "2026/12/12/12-00-00.mp4",
        "last_segment_path": "/data/continuous/cam1/12-00-00.mp4",
        "last_segment_at": STAMP,
        "segments_written": 4,
        "bytes_written": 1024,
        "last_error": None,
        "failure_reason": None,
        "restart_count": 0,
        "backoff_seconds": 1,
        "buffer": {
            "frames": 12,
            "bytes": 2048,
            "max_seconds": 45.0,
            "max_bytes": 1048576,
            "capacity_used_percent": 0.2,
            "seconds": 45.0,
            "latest_age_seconds": 1.2,
            "dropped_age": 0,
            "dropped_pressure": 0,
            "pressure": False,
        },
        "local_detection": _local_detection(),
    }
    base.update(overrides)
    return base


def _healthy_health() -> dict[str, Any]:
    return {
        "last_event_at": STAMP,
        "last_event_age_seconds": 120.0,
        "consecutive_failures": 0,
        "retry_after_seconds": 0.0,
        "backoff_active": False,
        "silent": False,
        "status": "ok",
    }


def _app(
    tmp_path: Path,
    *,
    entry: dict[str, Any] | None = None,
    manager: FakeManager | None = None,
    audio: FakeAudio | None = None,
    runtime: FakeRuntime | None = None,
    health: dict[str, Any] | None = None,
    stream_url: str = "rtsp://localhost:8554/front",
) -> tuple[Any, LookoutConfig]:
    config = _config(tmp_path, stream_url=stream_url)
    app = create_app(config=config, repository=InMemoryEventRepository())
    app.state.continuous_recorder = FakeRecorder(entry) if entry is not None else None
    app.state.native_stream_manager = manager
    app.state.audio_classifier = audio
    if runtime is not None:
        app.state.notification_runtime = runtime
    if health is not None:
        app.state.runtime_health_snapshot = health
    return app, config


def test_diagnostics_reports_failing_then_recovered_sampling(tmp_path: Path) -> None:
    """TR-10 (AC1): failing sampling shows the error class/time, then recovers."""
    failing = _local_detection(
        sampling_errors=3,
        consecutive_sampling_failures=3,
        last_sampling_error="MediaCaptureError",
        last_sampling_error_at=STAMP,
        last_successful_sample_at=None,
        sampling_status="failing",
        sampling_status_detail=(
            "3 consecutive capture error(s); last MediaCaptureError 5s ago; retrying with backoff"
        ),
    )
    recorder = FakeRecorder(_entry(local_detection=failing))
    manager = FakeManager(streams={"cam1": "rtsp://localhost:8554/front"})
    audio = FakeAudio({"enabled": True, "available": True, "reason": None})
    app, _ = _app(
        tmp_path,
        entry=_entry(local_detection=failing),
        manager=manager,
        audio=audio,
        health=_healthy_health(),
    )
    app.state.continuous_recorder = recorder
    client = TestClient(app)

    first = client.get("/api/cameras/cam1/diagnostics")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["summary"]["state"] == "failing", body["summary"]
    assert body["sampling"]["status"] == "failing", body["sampling"]
    assert body["sampling"]["last_error"] == "MediaCaptureError", body["sampling"]
    assert body["sampling"]["last_error_at"] is not None, body["sampling"]

    recorder.entry["local_detection"] = _local_detection(
        consecutive_sampling_failures=0,
        last_sampling_recovered_at=STAMP,
        sampling_status="ok",
        sampling_status_detail="sampling healthy; recovered from MediaCaptureError",
    )
    second = client.get("/api/cameras/cam1/diagnostics")
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["summary"]["state"] == "ok", body["summary"]
    assert body["sampling"]["status"] == "ok", body["sampling"]
    assert body["sampling"]["recovered_at"] == STAMP, body["sampling"]


def test_diagnostics_matches_health_and_recorder_status(tmp_path: Path) -> None:
    """TR-11 (AC2): every mirrored field matches the existing API payloads."""
    manager = FakeManager(streams={"cam1": "rtsp://localhost:8554/front"})
    audio = FakeAudio(
        {
            "enabled": True,
            "available": False,
            "reason": "model_format_unsupported",
            "model_path": "models/yamnet.tflite",
            "class_map_path": "models/yamnet_class_map.csv",
        }
    )
    health_camera = _healthy_health()
    health = {
        "status": "degraded",
        "configured": True,
        "version": "test",
        "reasons": [],
        "cameras": {"cam1": health_camera},
        "checks": {
            "stream_manager": rtsp_diagnostics(manager),
            "audio": {"ok": False, **audio.status()},
        },
    }
    app, _ = _app(
        tmp_path,
        entry=_entry(),
        manager=manager,
        audio=audio,
        health=health,
    )
    app.state.runtime_health_probe = object()
    client = TestClient(app)

    diag = client.get("/api/cameras/cam1/diagnostics").json()
    status = client.get("/api/recordings/status").json()
    health_payload = client.get("/api/health").json()

    assert diag["recorder"]["state"] == status["cam1"]["state"]
    assert diag["buffer"]["frames"] == status["cam1"]["buffer"]["frames"]
    assert diag["detection"]["candidates"] == status["cam1"]["local_detection"]["candidates"]
    assert {
        key: value for key, value in diag["rtsp"].items() if key != "available"
    } == health_payload["checks"]["stream_manager"]
    assert diag["audio"]["reason"] == health_payload["checks"]["audio"]["reason"]
    assert (
        diag["events"]["last_event_age_seconds"]
        == health_payload["cameras"]["cam1"]["last_event_age_seconds"]
    )


def test_diagnostics_read_only_checks_return_results_and_do_not_mutate_config(
    tmp_path: Path,
) -> None:
    """TR-12 (AC3): the read-only endpoints return real results without mutation."""
    app, config = _app(
        tmp_path,
        entry=_entry(),
        manager=FakeManager(streams={"cam1": "rtsp://localhost:8554/front"}),
        audio=FakeAudio({"enabled": True, "available": True, "reason": None}),
        runtime=FakeRuntime(),
        health=_healthy_health(),
    )
    client = TestClient(app)
    before = config.model_dump(mode="json")

    snapshot = client.get("/api/cameras/cam1/snapshot")
    assert snapshot.status_code == 200
    assert snapshot.headers["content-type"].startswith("image/jpeg")

    live = client.get("/api/cameras/cam1/live/diagnostics")
    assert live.status_code == 200
    assert "stream_registered" in live.json() and "codecs" in live.json()

    audio = client.get("/api/settings/audio")
    assert audio.status_code == 200 and audio.json()["status"]

    notified = client.post("/api/settings/notification-targets/t1/test")
    assert notified.status_code == 200 and notified.json()["sent"] is True

    after = config.model_dump(mode="json")
    assert before == after
    camera = config.cameras[0]
    assert camera.stream_url == "rtsp://localhost:8554/front"
    assert camera.enabled is True
    assert camera.continuous_recording is False


def test_diagnostics_redacts_stream_urls_tokens_and_credentials(tmp_path: Path) -> None:
    """TR-13 (AC4): no stream URL, token, or userinfo survives the response."""
    manager = FakeManager(
        streams={"cam1": SECRET},
        health={
            "status": "unavailable",
            "classification": "unreachable",
            "error": SECRET,
            "consecutive_failures": 2,
            "retry_after_seconds": 30.0,
        },
    )
    app, _ = _app(
        tmp_path,
        entry=_entry(last_error=f"capture failed {SECRET}"),
        manager=manager,
        audio=FakeAudio({"enabled": True, "available": False, "reason": "model_not_found"}),
        runtime=FakeRuntime(destination=SECRET),
        stream_url=SECRET,
    )
    client = TestClient(app)

    response = client.get("/api/cameras/cam1/diagnostics")
    assert response.status_code == 200, response.text
    text = response.text
    for secret in ("SECRET", "pass@", "10.0.0.5", "rtsp://user"):
        assert secret not in text, secret
    body = response.json()
    assert body["stream"]["source_scheme"] == "rtsp"
    assert body["rtsp"]["rtsp_url"] == "rtsp://127.0.0.1:8554"
    assert text.count("rtsp://") == 1


def test_diagnostics_reports_unsupported_and_audio_unavailable(tmp_path: Path) -> None:
    """TR-14 (AC5): unsupported recorder and unavailable audio stay truthful."""
    unsupported = _entry(
        supported=False,
        state="unsupported",
        running=False,
        healthy=False,
        unsupported_reason="provider_unsupported",
    )
    app, _ = _app(
        tmp_path,
        entry=unsupported,
        manager=FakeManager(streams={"cam1": "rtsp://localhost:8554/front"}),
        audio=FakeAudio({"enabled": True, "available": True, "reason": None}),
        health=_healthy_health(),
    )
    body = TestClient(app).get("/api/cameras/cam1/diagnostics").json()
    assert body["summary"]["state"] == "unsupported", body["summary"]
    assert body["recorder"]["unsupported_reason"] == "provider_unsupported"

    healthy_dir = tmp_path / "healthy"
    healthy_dir.mkdir()
    app2, _ = _app(
        healthy_dir,
        entry=_entry(),
        manager=FakeManager(streams={"cam1": "rtsp://localhost:8554/front"}),
        audio=FakeAudio(
            {"enabled": True, "available": False, "reason": "model_format_unsupported"}
        ),
        health=_healthy_health(),
    )
    body = TestClient(app2).get("/api/cameras/cam1/diagnostics").json()
    assert body["audio"]["reason"] == "model_format_unsupported"
    assert body["audio"]["available"] is False
    assert body["audio"]["record_audio"] is True
    assert body["summary"]["state"] == "ok", body["summary"]


def test_diagnostics_logs_are_camera_scoped_and_redacted(tmp_path: Path) -> None:
    """TR-15 (AC4): the log tail is camera-scoped and scrubbed on read."""
    app, _ = _app(tmp_path, entry=_entry())
    with TestClient(app) as client:
        buffer = app.state.diagnostics_log
        buffer.clear()
        logger = logging.getLogger("lookout.adapters.continuous_recorder")
        logger.warning("cam1 failed %s", SECRET)
        logger.warning("cam2 ok")

        response = client.get("/api/cameras/cam1/diagnostics/logs")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["count"] == 1, body
        assert len(body["entries"]) == 1
        assert "cam1" in body["entries"][0]["message"]
        for secret in ("SECRET", "pass@", "10.0.0.5"):
            assert secret not in response.text, secret
        missing = client.get("/api/cameras/missing/diagnostics/logs")
        assert missing.status_code == 404


def test_diagnostics_never_fabricates_ok_for_missing_fields(tmp_path: Path) -> None:
    """TR-19 (AC5): every missing source is unavailable, never ``ok``."""
    app, _ = _app(tmp_path, entry=None, manager=None, audio=None, health=None)
    body = TestClient(app).get("/api/cameras/cam1/diagnostics").json()

    for name in (
        "recorder",
        "buffer",
        "sampling",
        "detection",
        "rtsp",
        "stream",
        "audio",
        "events",
    ):
        assert body[name]["available"] is False, name
    assert body["sampling"]["status"] is None
    assert body["summary"]["state"] == "unknown", body["summary"]
    assert body["notifications"]["configured"] is False
    assert body["recorder"]["state"] != "ok"
