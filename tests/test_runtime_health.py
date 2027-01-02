"""Tests for the deep runtime health probe, watchdog and /health route."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.runtime_health import (
    RuntimeHealthConfig,
    RuntimeHealthMonitor,
    RuntimeHealthProbe,
    read_process_metrics,
)
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig


def _camera(camera_id: str = "door", provider: str = "ring") -> SimpleNamespace:
    return SimpleNamespace(id=camera_id, enabled=True, native_provider=provider)


def _config(cameras: list[Any] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        cameras=cameras if cameras is not None else [_camera()],
        wyze=SimpleNamespace(native_ingestion=False),
        ring=SimpleNamespace(native_ingestion=True),
        runtime_health=RuntimeHealthConfig(),
    )


class _Repo:
    def __init__(
        self,
        events: list[Any] | None = None,
        *,
        probe_error: Exception | None = None,
    ) -> None:
        self.events = events or []
        self.probe_error = probe_error

    async def find(self, **_kwargs: Any) -> list[Any]:
        return list(self.events)

    async def probe_writable(self) -> None:
        if self.probe_error is not None:
            raise self.probe_error


def _healthy_metrics() -> dict[str, Any]:
    return {
        "pid_count": 10,
        "pid_max": 2048,
        "pid_percent": 10 / 2048,
        "zombie_count": 0,
        "zombies_by_comm": {},
    }


def _running_poller(
    *,
    last_poll: datetime,
    last_success: datetime | None,
    cameras: dict[str, Any] | None = None,
    running: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        running=running,
        health={
            "running": running,
            "last_poll": last_poll.isoformat(),
            "last_success": last_success.isoformat() if last_success else None,
            "consecutive_failures": 0,
            "cameras": cameras or {},
        },
    )


def _state(
    *,
    poller: Any = None,
    now: datetime | None = None,
    config: Any = None,
    manager: Any = None,
) -> SimpleNamespace:
    now = now or datetime.now(UTC)
    return SimpleNamespace(
        config=config or _config(),
        is_configured=True,
        native_event_poller=poller,
        native_stream_manager=manager,
        started_at=now,
    )


async def _collect(
    state: SimpleNamespace,
    *,
    repository: Any = None,
    config: RuntimeHealthConfig | None = None,
    metrics: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    probe = RuntimeHealthProbe(
        config=config
        or (state.config.runtime_health if state.config is not None else RuntimeHealthConfig()),
        state=state,
        repository=repository or _Repo(),
        clock=lambda: now,
        process_reader=lambda: metrics or _healthy_metrics(),
    )
    return await probe.collect()


def test_process_metrics_reads_cgroup_and_proc_zombies(tmp_path: Path) -> None:
    """TR-3: cgroup PID counts and zombie comm names are parsed safely."""
    proc_root = tmp_path / "proc"
    (proc_root / "101").mkdir(parents=True)
    (proc_root / "102").mkdir(parents=True)
    (proc_root / "103").mkdir(parents=True)
    (proc_root / "self").mkdir()
    (proc_root / "101" / "stat").write_text(
        "101 (ffmpeg) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16\n", encoding="utf-8"
    )
    (proc_root / "102" / "stat").write_text(
        "102 (ffmpeg) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16\n", encoding="utf-8"
    )
    (proc_root / "103" / "stat").write_text(
        "103 (ffmpeg worker) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16\n", encoding="utf-8"
    )

    cgroup_root = tmp_path / "cgroup"
    cgroup_root.mkdir()
    (cgroup_root / "pids.current").write_text("42\n", encoding="utf-8")
    (cgroup_root / "pids.max").write_text("2048\n", encoding="utf-8")

    metrics = read_process_metrics(proc_root=proc_root, cgroup_root=cgroup_root)

    assert metrics["zombie_count"] == 2 and metrics["zombies_by_comm"]["ffmpeg"] == 2
    assert metrics["pid_count"] == 42
    assert metrics["pid_max"] == 2048


async def test_health_503_when_native_poller_not_running() -> None:
    """TR-4: a stopped poller makes /health unhealthy."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now, running=False)
    state = _state(poller=poller, now=now)
    payload = await _collect(state, repository=_Repo([SimpleNamespace(timestamp=now)]), now=now)

    assert (
        payload["status"] == "unhealthy" and "native_event_poller_not_running" in payload["reasons"]
    )


async def test_health_503_when_native_poller_missing() -> None:
    """A missing poller is reported even when the poller was never created."""
    now = datetime.now(UTC)
    payload = await _collect(
        _state(poller=None, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )
    assert payload["status"] == "unhealthy" and "native_event_poller_missing" in payload["reasons"]


async def test_configured_non_native_deployment_reports_healthy() -> None:
    """AC5/AC11: RTSP-only deployments have no poller to age-check."""
    now = datetime.now(UTC)
    camera = SimpleNamespace(id="door", enabled=True, native_provider=None)
    config = SimpleNamespace(
        cameras=[camera],
        wyze=SimpleNamespace(native_ingestion=False),
        ring=SimpleNamespace(native_ingestion=False),
        runtime_health=RuntimeHealthConfig(),
    )
    state = SimpleNamespace(
        config=config,
        is_configured=True,
        native_event_poller=None,
        native_stream_manager=None,
        started_at=now - timedelta(seconds=300),
    )
    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert payload["status"] == "ok", payload
    assert "last_poll_stale" not in payload["reasons"]
    assert "last_success_stale" not in payload["reasons"]
    assert payload["checks"]["poller"]["required"] is False


async def test_health_503_when_last_poll_is_stale() -> None:
    """TR-5: a running-but-stalled poller is detected by attempt age."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now - timedelta(seconds=1000), last_success=now)
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )
    assert payload["status"] == "unhealthy" and "last_poll_stale" in payload["reasons"]


async def test_health_503_when_last_success_is_stale() -> None:
    """TR-26: a fresh attempt with an old success is still unhealthy."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now - timedelta(seconds=1000))
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )
    assert payload["status"] == "unhealthy" and "last_success_stale" in payload["reasons"]


async def test_health_503_when_camera_is_in_backoff() -> None:
    """TR-6: camera-level backoff is surfaced as a per-camera reason."""
    now = datetime.now(UTC)
    poller = _running_poller(
        last_poll=now,
        last_success=now,
        cameras={
            "door": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "consecutive_failures": 3,
                "next_retry_at": (now + timedelta(seconds=60)).isoformat(),
                "retry_after_seconds": 60.0,
            }
        },
    )
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )
    assert payload["status"] == "unhealthy" and "camera_backoff:door" in payload["reasons"]


async def test_health_503_when_database_probe_fails() -> None:
    """TR-7: an unwritable SQLite database fails the probe."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now)
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)], probe_error=OSError("read-only")),
        now=now,
    )
    assert payload["status"] == "unhealthy" and "database_unwritable" in payload["reasons"]


async def test_health_503_when_sqlite_fell_back_to_memory() -> None:
    """TR-24: a repository fallback is visible instead of hidden."""
    now = datetime.now(UTC)
    state = _state(poller=_running_poller(last_poll=now, last_success=now), now=now)
    state.repository_fallback_error = "unable to open database file"
    payload = await _collect(state, repository=_Repo([SimpleNamespace(timestamp=now)]), now=now)
    assert payload["status"] == "unhealthy" and "database_unwritable" in payload["reasons"]


async def test_health_503_when_pid_usage_exceeds_threshold() -> None:
    """TR-8: cgroup PID pressure trips the pid_limit reason."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now)
    metrics = _healthy_metrics()
    metrics["pid_percent"] = 0.95
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        metrics=metrics,
        now=now,
    )
    assert payload["status"] == "unhealthy" and "pid_limit" in payload["reasons"]


async def test_health_503_when_zombie_count_exceeds_threshold() -> None:
    """TR-9: zombie accumulation trips the zombie_limit reason."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now)
    metrics = _healthy_metrics()
    metrics["zombie_count"] = 99
    metrics["zombies_by_comm"] = {"ffmpeg": 99}
    payload = await _collect(
        _state(poller=poller, now=now),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        metrics=metrics,
        now=now,
    )
    assert payload["status"] == "unhealthy" and "zombie_limit" in payload["reasons"]


async def test_health_503_when_no_event_ingested_past_threshold() -> None:
    """TR-10: no events past the configured age trips the watchdog."""
    now = datetime.now(UTC)
    poller = _running_poller(last_poll=now, last_success=now)
    state = _state(poller=poller, now=now - timedelta(seconds=43201))
    payload = await _collect(state, repository=_Repo([]), now=now)
    assert payload["status"] == "unhealthy" and "no_events_ingested" in payload["reasons"]


async def test_health_payload_reports_camera_ages_without_secrets() -> None:
    """TR-11: per-camera ages are exposed and error text is redacted."""
    now = datetime.now(UTC)
    poller = _running_poller(
        last_poll=now,
        last_success=now,
        cameras={
            "door": {
                "last_poll_at": (now - timedelta(seconds=5)).isoformat(),
                "last_success_at": (now - timedelta(seconds=6)).isoformat(),
                "consecutive_failures": 0,
                "retry_after_seconds": 0.0,
            }
        },
    )
    manager = SimpleNamespace(
        stream_health=lambda _camera_id: {
            "status": "degraded",
            "classification": "unreachable",
            "error": "connect failed token=SECRET uid=SECRET",
            "consecutive_failures": 0,
            "retry_after_seconds": 0.0,
        }
    )
    payload = await _collect(
        _state(poller=poller, now=now, manager=manager),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert "SECRET" not in json.dumps(payload)
    assert payload["cameras"]["door"]["last_poll_age_seconds"] >= 0


async def test_unconfigured_state_returns_shallow_contract() -> None:
    """An unconfigured deployment keeps the exact legacy three-key payload."""
    state = SimpleNamespace(
        config=None,
        is_configured=False,
        native_event_poller=None,
        native_stream_manager=None,
        started_at=datetime.now(UTC),
    )
    payload = await _collect(state, repository=_Repo())
    assert set(payload) == {"status", "configured", "version"}
    assert payload["status"] == "ok" and payload["configured"] is False


async def test_monitor_logs_no_event_watchdog_once_per_alert_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-25: the watchdog is rate-limited to one alert per interval."""
    now = datetime.now(UTC)

    class _Probe:
        clock = staticmethod(lambda: now)

        async def collect(self) -> dict[str, Any]:
            return {
                "status": "unhealthy",
                "watchdog": {
                    "no_events": True,
                    "alert": True,
                    "message": "Lookout watchdog: no events ingested for 50000s",
                },
            }

    monitor = RuntimeHealthMonitor(
        _Probe(),  # type: ignore[arg-type]
        check_interval_seconds=30.0,
        alert_interval_seconds=3600.0,
        clock=lambda: now,
    )
    with caplog.at_level(logging.ERROR):
        await monitor.check_once()
        await monitor.check_once()

    assert "no events ingested" in caplog.text.lower()
    assert caplog.text.lower().count("no events ingested") == 1


def test_health_route_returns_200_for_configured_non_native_deployment() -> None:
    """AC5/AC11: the route stays 200 for a healthy RTSP-only deployment."""
    now = datetime.now(UTC)
    config = LookoutConfig(
        cameras=[CameraConfig(id="door", name="Door", stream_url="rtsp://example/door")]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    app.state.started_at = now - timedelta(seconds=300)
    app.state.runtime_health_probe = RuntimeHealthProbe(
        config=config.runtime_health,
        state=app.state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        clock=lambda: now,
        process_reader=_healthy_metrics,
    )
    response = TestClient(app).get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_route_returns_503_for_unhealthy_probe() -> None:
    """TR-28: the HTTP route propagates the probe's unhealthy status."""
    config = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="rtsp://example/door",
                native_provider="ring",
            )
        ]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())

    class _UnhealthyProbe:
        async def collect(self) -> dict[str, Any]:
            return {"status": "unhealthy", "configured": True, "reasons": ["pid_limit"]}

    app.state.runtime_health_probe = _UnhealthyProbe()
    response = TestClient(app).get("/health")

    assert response.status_code == 503


def test_health_route_serves_cached_monitor_snapshot() -> None:
    """The route serves the monitor's snapshot so it never blocks on a probe."""
    config = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="rtsp://example/door",
                native_provider="ring",
            )
        ]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())

    class _ExplodingProbe:
        async def collect(self) -> dict[str, Any]:
            raise AssertionError("the live probe must not run when a snapshot is cached")

    app.state.runtime_health_probe = _ExplodingProbe()
    app.state.runtime_health_snapshot = {
        "status": "unhealthy",
        "configured": True,
        "reasons": ["pid_limit"],
    }
    response = TestClient(app).get("/health")

    assert response.status_code == 503
    assert response.json()["reasons"] == ["pid_limit"]


async def test_health_payload_includes_native_event_counters() -> None:
    """TR-21 (AC6): runtime health exposes per-camera and aggregate event counters."""
    now = datetime.now(UTC)
    poller = SimpleNamespace(
        running=True,
        health={
            "running": True,
            "last_poll": now.isoformat(),
            "last_success": now.isoformat(),
            "started_at": now.isoformat(),
            "consecutive_failures": 0,
            "cameras": {
                "door": {
                    "last_poll_at": now.isoformat(),
                    "last_success_at": now.isoformat(),
                    "last_error": None,
                    "consecutive_failures": 0,
                    "next_retry_at": None,
                    "retry_after_seconds": 0.0,
                    "fetched": 5,
                    "deduped": 2,
                    "filtered": 1,
                    "ingested": 2,
                    "dropped": 0,
                }
            },
        },
    )
    state = _state(poller=poller, now=now)
    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )
    assert (
        payload["cameras"]["door"]["fetched"] == 5
        and payload["checks"]["poller"]["event_counters"]["ingested"] == 2
    )


def _native_camera_poller(
    *,
    now: datetime,
    cameras: dict[str, Any],
    paused_providers: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        running=True,
        health={
            "running": True,
            "last_poll": now.isoformat(),
            "last_success": now.isoformat(),
            "started_at": (now - timedelta(hours=6)).isoformat(),
            "consecutive_failures": 0,
            "paused_providers": list(paused_providers or []),
            "cameras": cameras,
        },
    )


async def test_health_flags_per_camera_silence_while_another_camera_is_active() -> None:
    """TR-1: one silent camera is unhealthy even when another camera is active."""
    now = datetime.now(UTC)
    poller = _native_camera_poller(
        now=now,
        cameras={
            "door": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "first_poll_at": (now - timedelta(hours=5, minutes=55)).isoformat(),
                "last_fetched_at": now.isoformat(),
                "last_ingested_at": now.isoformat(),
                "filtered_stale": 1,
                "filtered_kind": 2,
            },
            "office": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "first_poll_at": (now - timedelta(hours=5, minutes=55)).isoformat(),
                "last_fetched_at": (now - timedelta(minutes=1)).isoformat(),
                "last_ingested_at": (now - timedelta(hours=5)).isoformat(),
                "filtered_stale": 3,
                "filtered_kind": 4,
            },
        },
    )
    config = SimpleNamespace(
        cameras=[_camera("door"), _camera("office")],
        wyze=SimpleNamespace(native_ingestion=False),
        ring=SimpleNamespace(native_ingestion=True),
        runtime_health=RuntimeHealthConfig(max_camera_silence_seconds=14400.0),
    )
    payload = await _collect(
        _state(poller=poller, now=now, config=config),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert payload["status"] == "unhealthy"
    assert "camera_silent:office" in payload["reasons"]
    assert payload["watchdog"]["cameras"]["office"]["silent"] is True
    assert payload["watchdog"]["cameras"]["door"]["silent"] is False
    assert payload["watchdog"]["silent_cameras"] == ["office"]
    assert payload["watchdog"]["no_events"] is False
    assert payload["watchdog"]["alert"] is True


async def test_per_camera_silence_anchors_to_first_poll_and_skips_rtsp_and_paused_cameras() -> None:
    """TR-2: never-ingested anchors to first poll; RTSP and paused are exempt."""
    now = datetime.now(UTC)
    poller = _native_camera_poller(
        now=now,
        paused_providers=["wyze"],
        cameras={
            "door": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "first_poll_at": (now - timedelta(hours=5)).isoformat(),
            },
            "office": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "first_poll_at": (now - timedelta(hours=1)).isoformat(),
            },
            "paused": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "last_ingested_at": (now - timedelta(hours=5)).isoformat(),
            },
        },
    )
    config = SimpleNamespace(
        cameras=[
            _camera("door", "ring"),
            _camera("office", "ring"),
            _camera("rtsp", None),
            _camera("paused", "wyze"),
        ],
        wyze=SimpleNamespace(native_ingestion=True),
        ring=SimpleNamespace(native_ingestion=True),
        runtime_health=RuntimeHealthConfig(max_camera_silence_seconds=14400.0),
    )
    state = SimpleNamespace(
        config=config,
        is_configured=True,
        native_event_poller=poller,
        native_stream_manager=None,
        started_at=now - timedelta(hours=6),
    )
    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert payload["cameras"]["door"]["silent"] is True
    assert payload["cameras"]["office"]["silent"] is False
    assert payload["cameras"]["rtsp"]["silent"] is False
    assert "camera_silent:rtsp" not in payload["reasons"]
    assert payload["cameras"]["paused"]["silent"] is False
    assert "camera_silent:paused" not in payload["reasons"]
    assert "camera_silent:door" in payload["reasons"]


async def test_monitor_logs_per_camera_silence_once_per_alert_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-3: per-camera silence is rate-limited to one alert per interval."""
    now = datetime.now(UTC)

    class _Probe:
        clock = staticmethod(lambda: now)

        async def collect(self) -> dict[str, Any]:
            return {
                "status": "unhealthy",
                "watchdog": {
                    "no_events": False,
                    "alert": True,
                    "cameras": {
                        "office": {
                            "silent": True,
                            "message": (
                                "Lookout watchdog: camera 'office' has not ingested an event "
                                "for 18000s (threshold 14400s)"
                            ),
                        }
                    },
                    "silent_cameras": ["office"],
                },
            }

    monitor = RuntimeHealthMonitor(
        _Probe(),  # type: ignore[arg-type]
        check_interval_seconds=30.0,
        alert_interval_seconds=3600.0,
        clock=lambda: now,
    )
    with caplog.at_level(logging.ERROR):
        await monitor.check_once()
        await monitor.check_once()

    assert caplog.text.lower().count("camera 'office'") == 1


async def test_health_event_counters_include_filtered_split() -> None:
    """TR-4: aggregate event counters expose filtered_stale/filtered_kind."""
    now = datetime.now(UTC)
    poller = _native_camera_poller(
        now=now,
        cameras={
            "door": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "last_ingested_at": now.isoformat(),
                "filtered": 3,
                "filtered_stale": 1,
                "filtered_kind": 2,
            },
            "office": {
                "last_poll_at": now.isoformat(),
                "last_success_at": now.isoformat(),
                "last_ingested_at": now.isoformat(),
                "filtered": 7,
                "filtered_stale": 3,
                "filtered_kind": 4,
            },
        },
    )
    config = SimpleNamespace(
        cameras=[_camera("door"), _camera("office")],
        wyze=SimpleNamespace(native_ingestion=False),
        ring=SimpleNamespace(native_ingestion=True),
        runtime_health=RuntimeHealthConfig(),
    )
    payload = await _collect(
        _state(poller=poller, now=now, config=config),
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    counters = payload["checks"]["poller"]["event_counters"]
    assert counters["filtered_stale"] == 4
    assert counters["filtered_kind"] == 6
    assert counters["filtered"] == 10


def _alias_app(
    *,
    snapshot: dict[str, Any] | None = None,
    healthy_probe: bool = False,
) -> Any:
    now = datetime.now(UTC)
    config = LookoutConfig(
        cameras=[
            CameraConfig(
                id="door",
                name="Door",
                stream_url="rtsp://example/door",
                native_provider="ring",
            )
        ]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    app.state.started_at = now - timedelta(seconds=300)
    if snapshot is not None:
        app.state.runtime_health_probe = SimpleNamespace()
        app.state.runtime_health_snapshot = snapshot
    if healthy_probe:
        app.state.runtime_health_probe = RuntimeHealthProbe(
            config=config.runtime_health,
            state=app.state,
            repository=_Repo([SimpleNamespace(timestamp=now)]),
            clock=lambda: now,
            process_reader=_healthy_metrics,
        )
        app.state.native_event_poller = _running_poller(last_poll=now, last_success=now)
    return app


def test_api_health_alias_matches_health_status_and_payload() -> None:
    """TR-10: /api/health is an exact alias of /health for both status paths."""
    unhealthy_app = _alias_app(snapshot={"status": "unhealthy", "reasons": ["pid_limit"]})
    unhealthy_client = TestClient(unhealthy_app)
    health = unhealthy_client.get("/health")
    alias = unhealthy_client.get("/api/health")
    assert health.status_code == 503
    assert alias.status_code == 503
    assert alias.json() == health.json()

    healthy_client = TestClient(_alias_app(healthy_probe=True))
    health = healthy_client.get("/health")
    alias = healthy_client.get("/api/health")
    assert health.status_code == 200
    assert alias.status_code == 200
    assert alias.json() == health.json()


class _RecordingRecorder:
    def status(self) -> dict[str, Any]:
        return {
            "cam1": {
                "enabled": True,
                "supported": True,
                "state": "recording",
                "running": True,
                "buffer": {
                    "frames": 12,
                    "bytes": 1234,
                    "pressure": True,
                    "latest_frame_age_seconds": 0.4,
                },
                "local_detection": {"candidates": 2, "deduped": 1},
            }
        }


async def test_health_reports_recording_and_buffer_pressure() -> None:
    now = datetime.now(UTC)
    state = _state(now=now)
    state.continuous_recorder = _RecordingRecorder()
    payload = await _collect(state, now=now)

    recording = payload["checks"]["recording"]
    assert payload["checks"]["recording"]["buffer_bytes"] == 1234
    assert recording["buffer_pressure_cameras"] == ["cam1"]
    assert recording["local_candidates"] == 2
    assert recording["deduped"] == 1
    assert recording["cameras"]["cam1"]["buffer_frames"] == 12


class _DetectionRecorder:
    def __init__(self, last_motion: datetime) -> None:
        self.last_motion = last_motion

    def status(self) -> dict[str, Any]:
        stamp = self.last_motion.isoformat()
        return {
            "door": {
                "enabled": True,
                "supported": True,
                "state": "recording",
                "running": True,
                "buffer": {"frames": 4, "bytes": 512, "pressure": False},
                "local_detection": {
                    "enabled": True,
                    "mode": "both",
                    "running": True,
                    "candidates": 3,
                    "deduped": 1,
                    "ai_runs": 2,
                    "ai_classified": 1,
                    "ai_skipped": 0,
                    "recorded": 2,
                    "last_motion_at": stamp,
                    "last_ai_at": stamp,
                    "last_recorded_at": stamp,
                    "last_sampling_error": None,
                },
            }
        }


async def test_health_reports_local_detection_counters() -> None:
    now = datetime.now(UTC)
    camera = SimpleNamespace(
        id="door", enabled=True, native_provider="ring", detection_mode="local"
    )
    config = SimpleNamespace(
        cameras=[camera],
        wyze=SimpleNamespace(native_ingestion=False),
        ring=SimpleNamespace(native_ingestion=True),
        runtime_health=RuntimeHealthConfig(),
    )
    state = _state(now=now, config=config)
    state.continuous_recorder = _DetectionRecorder(now)

    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    recording = payload["checks"]["recording"]
    camera_block = recording["cameras"]["door"]
    assert recording["required"] is True
    assert camera_block["mode"] == "both"
    assert camera_block["detection_running"] is True
    assert camera_block["ai_runs"] == 2
    assert camera_block["ai_classified"] == 1
    assert camera_block["recorded"] == 2
    assert camera_block["last_motion_at"] == now.isoformat()
    assert camera_block["last_ai_at"] == now.isoformat()
    assert camera_block["last_recorded_at"] == now.isoformat()

    sibling = payload["cameras"]["door"]["local_detection"]
    assert sibling["mode"] == "both"
    assert sibling["ai_runs"] == 2
    assert sibling["recorded"] == 2

    # A local-only native camera must not require a poller.
    assert payload["checks"]["poller"]["required"] is False


class _SamplingRecorder:
    def __init__(self, stamp: datetime) -> None:
        self.stamp = stamp

    def status(self) -> dict[str, Any]:
        stamp = self.stamp.isoformat()
        detail = "sampling healthy; last frame 1s ago; recovered from MediaCaptureError"
        return {
            "door": {
                "enabled": True,
                "supported": True,
                "state": "recording",
                "running": True,
                "buffer": {"frames": 4, "bytes": 512, "pressure": False},
                "local_detection": {
                    "enabled": True,
                    "mode": "local",
                    "running": True,
                    "candidates": 1,
                    "deduped": 0,
                    "dropped_busy": 0,
                    "sampling_errors": 3,
                    "consecutive_sampling_failures": 0,
                    "sampling_interval_seconds": 6.0,
                    "threshold": 0.015,
                    "min_frames": 1,
                    "cooldown_seconds": 30.0,
                    "ai_runs": 0,
                    "ai_classified": 0,
                    "ai_skipped": 0,
                    "recorded": 1,
                    "last_motion_at": stamp,
                    "last_ai_at": stamp,
                    "last_recorded_at": stamp,
                    "last_sampling_error": "MediaCaptureError",
                    "last_sampling_error_at": stamp,
                    "last_successful_sample_at": stamp,
                    "last_sampling_recovered_at": stamp,
                    "sampling_status": "ok",
                    "sampling_status_detail": detail,
                },
            }
        }


async def test_health_reports_sampling_errors_and_recovery() -> None:
    now = datetime.now(UTC)
    state = _state(now=now)
    state.continuous_recorder = _SamplingRecorder(now)

    payload = await _collect(state, now=now)

    stamp = now.isoformat()
    recording = payload["checks"]["recording"]
    camera_block = recording["cameras"]["door"]
    assert camera_block["sampling_errors"] == 3
    assert camera_block["consecutive_sampling_failures"] == 0
    assert camera_block["last_sampling_recovered_at"] == stamp
    assert camera_block["sampling_status"] == "ok"
    assert "recovered" in camera_block["sampling_status_detail"].lower()

    sibling = payload["cameras"]["door"]["local_detection"]
    assert sibling["sampling_errors"] == 3
    assert sibling["consecutive_sampling_failures"] == 0
    assert sibling["last_sampling_recovered_at"] == stamp
    assert sibling["sampling_status"] == "ok"
    assert "recovered" in sibling["sampling_status_detail"].lower()

    assert recording["sampling_errors"] == 3


class _DegradedVisionAdapter:
    def health(self) -> dict[str, Any]:
        return {
            "ok": False,
            "degraded": True,
            "degraded_tiers": ["ollama"],
            "serving_tier": "offline",
            "last_success_tier": None,
            "tiers": {"ollama": {"enabled": True, "ok": False}},
        }


async def test_health_reports_degraded_ai_cascade() -> None:
    """TR-9: an AI-only failure maps to a degraded, not unhealthy, payload."""
    now = datetime.now(UTC)
    config = _config(cameras=[SimpleNamespace(id="door", enabled=True, native_provider="")])
    state = _state(now=now, config=config)
    state.vision_adapter = _DegradedVisionAdapter()

    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert payload["status"] == "degraded"
    assert payload["checks"]["ai"]["degraded"] is True
    assert "ai_cascade_degraded" in payload["reasons"]


async def test_health_omits_ai_block_without_vision_adapter() -> None:
    """TR-10: deployments without an AI adapter keep the legacy checks."""
    now = datetime.now(UTC)
    config = _config(cameras=[SimpleNamespace(id="door", enabled=True, native_provider="")])
    state = _state(now=now, config=config)

    payload = await _collect(
        state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        now=now,
    )

    assert "ai" not in payload["checks"]
    assert payload["status"] == "ok"


def test_health_route_stays_200_when_only_ai_is_degraded() -> None:
    """TR-11: AI-only degradation must never turn the container healthcheck red."""
    config = LookoutConfig(
        cameras=[CameraConfig(id="door", name="Door", stream_url="rtsp://example/door")]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())

    class _ExplodingProbe:
        async def collect(self) -> dict[str, Any]:
            raise AssertionError("the live probe must not run when a snapshot is cached")

    app.state.runtime_health_probe = _ExplodingProbe()
    app.state.runtime_health_snapshot = {
        "status": "degraded",
        "configured": True,
        "reasons": ["ai_cascade_degraded"],
        "checks": {"ai": {"degraded": True}},
    }
    response = TestClient(app).get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


def _rtsp_manager(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "running": True,
        "requested_rtsp_port": 8554,
        "rtsp_port": 8554,
        "rtsp_port_source": "configured",
        "rtsp_bound": True,
        "rtsp_port_conflict": False,
        "last_bind_error": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_health_reports_rtsp_port_in_use_reason() -> None:
    """TR-17: an unbound listener is a hard rtsp_port_in_use reason."""
    now = datetime.now(UTC)
    manager = _rtsp_manager(
        rtsp_bound=False,
        rtsp_port_conflict=True,
        last_bind_error="listen tcp 127.0.0.1:8554: bind: address already in use",
    )
    state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
        manager=manager,
    )
    payload = await _collect(state, now=now)

    assert "rtsp_port_in_use" in payload["reasons"]
    assert payload["status"] == "unhealthy"
    assert payload["checks"]["stream_manager"]["rtsp_bound"] is False


async def test_health_reports_rtsp_fallback_as_degraded() -> None:
    """TR-18: a verified fallback port is a degraded (not hard) reason."""
    now = datetime.now(UTC)
    manager = _rtsp_manager(
        rtsp_bound=True,
        rtsp_port_conflict=True,
        requested_rtsp_port=8554,
        rtsp_port=19554,
        rtsp_port_source="fallback",
    )
    state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
        manager=manager,
    )
    payload = await _collect(state, now=now)

    assert "rtsp_port_fallback" in payload["reasons"]
    assert payload["status"] == "degraded"
    stream_manager = payload["checks"]["stream_manager"]
    assert stream_manager["requested_rtsp_port"] == 8554
    assert stream_manager["rtsp_port"] == 19554


async def test_health_clears_rtsp_fallback_after_preferred_port_rebind() -> None:
    """TR-10: rebinding to the preferred port clears the degraded fallback reason."""
    now = datetime.now(UTC)
    manager = _rtsp_manager(
        rtsp_bound=True,
        rtsp_port_conflict=True,
        requested_rtsp_port=8554,
        rtsp_port=19554,
        rtsp_port_source="fallback",
    )
    state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
        manager=manager,
    )
    before = await _collect(state, now=now)
    assert "rtsp_port_fallback" in before["reasons"]
    assert before["status"] == "degraded"

    manager.rtsp_port = 8554
    manager.rtsp_port_source = "configured"
    manager.rtsp_port_conflict = False
    manager.rtsp_bound = True

    after = await _collect(state, now=now)
    assert "rtsp_port_fallback" not in after["reasons"]
    assert after["status"] == "ok"


class _PortConflictRecorder:
    def status(self) -> dict[str, Any]:
        return {
            "cam1": {
                "enabled": True,
                "supported": True,
                "state": "unhealthy",
                "running": False,
                "failure_reason": "rtsp_port_conflict",
            }
        }


async def test_health_maps_recorder_port_conflict_reason() -> None:
    """TR-19: a recorder port conflict maps to its own health reason."""
    now = datetime.now(UTC)
    state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
    )
    state.continuous_recorder = _PortConflictRecorder()
    payload = await _collect(state, now=now)

    assert "continuous_recording_rtsp_port_conflict:cam1" in payload["reasons"]
    assert (
        payload["checks"]["recording"]["cameras"]["cam1"]["failure_reason"] == "rtsp_port_conflict"
    )


class _RecoveryFieldsRecorder:
    def status(self) -> dict[str, Any]:
        return {
            "cam1": {
                "enabled": True,
                "supported": True,
                "state": "unhealthy",
                "running": False,
                "restart_count": 3,
                "backoff_seconds": 4.0,
                "next_retry_at": "2027-01-01T00:00:05+00:00",
                "last_recovery_at": "2027-01-01T00:00:01+00:00",
                "circuit_state": "closed",
            },
            "cam2": {
                "enabled": True,
                "supported": True,
                "state": "recording",
                "running": True,
            },
        }


def test_health_exposes_recorder_recovery_fields() -> None:
    now = datetime.now(UTC)
    config = LookoutConfig(
        cameras=[
            CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://x/cam1"),
            CameraConfig(id="cam2", name="Cam 2", stream_url="rtsp://x/cam2"),
        ]
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    app.state.continuous_recorder = _RecoveryFieldsRecorder()
    app.state.runtime_health_probe = RuntimeHealthProbe(
        config=config.runtime_health,
        state=app.state,
        repository=_Repo([SimpleNamespace(timestamp=now)]),
        clock=lambda: now,
        process_reader=_healthy_metrics,
    )

    response = TestClient(app).get("/health")
    assert response.status_code in (200, 503)
    cameras = response.json()["checks"]["recording"]["cameras"]
    cam1 = cameras["cam1"]
    assert cam1["restart_count"] == 3
    assert cam1["backoff_seconds"] == 4.0
    assert cam1["next_retry_at"] == "2027-01-01T00:00:05+00:00"
    assert cam1["last_recovery_at"] == "2027-01-01T00:00:01+00:00"
    assert cam1["circuit_state"] == "closed"
    cam2 = cameras["cam2"]
    assert cam2["restart_count"] == 0
    assert cam2["backoff_seconds"] is None
    assert cam2["next_retry_at"] is None
    assert cam2["last_recovery_at"] is None
    assert cam2["circuit_state"] == "closed"


async def test_health_exposes_audio_capability() -> None:
    """TR-13 (AC3): an unavailable acoustic model is visible without a hard reason."""
    now = datetime.now(UTC)

    class _FakeAudio:
        def status(self) -> dict[str, Any]:
            return {
                "enabled": True,
                "available": False,
                "reason": "model_not_found",
                "model_path": "models/yamnet.onnx",
                "class_map_path": "models/yamnet_class_map.csv",
            }

    state = _state(
        poller=_running_poller(last_poll=now, last_success=now),
        now=now,
    )
    state.audio_classifier = _FakeAudio()

    payload = await _collect(state, repository=_Repo([SimpleNamespace(timestamp=now)]), now=now)

    assert payload["checks"]["audio"]["ok"] is False
    assert payload["checks"]["audio"]["reason"] == "model_not_found"
    assert "model_not_found" not in payload["reasons"]


class _FakeStorageUsage:
    camera_id = "door"

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_id": "door",
            "camera_name": "Door",
            "total_bytes": 5000,
            "over_quota": True,
            "over_quota_classes": ["continuous"],
            "limits": {"continuous_retention_days": 2, "max_storage_gb": 0.000001},
            "forecast": {"state": "over_quota", "retention_days": 2},
            "classes": {"event_clips": {"bytes": 0}},
        }


class _FakeStorage:
    config = SimpleNamespace(max_storage_bytes=1000)

    async def get_camera_usages(self) -> list[Any]:
        return [_FakeStorageUsage()]

    def camera_quota_state(self, camera_id: str) -> dict[str, Any]:
        return {"reason": "protected_only"}

    def get_unattributed_exports(self) -> dict[str, int]:
        return {"count": 0, "bytes": 0}


class _BrokenStorage:
    async def get_camera_usages(self) -> list[Any]:
        raise RuntimeError("storage scan exploded")


async def test_health_storage_block_is_best_effort() -> None:
    """SS-27: storage telemetry contributes a degraded block but never breaks /health."""
    now = datetime.now(UTC)
    state = _state(
        now=now,
        config=_config([SimpleNamespace(id="door", enabled=True, native_provider=None)]),
    )
    state.storage_service = _FakeStorage()
    payload = await _collect(state, repository=_Repo([SimpleNamespace(timestamp=now)]), now=now)
    assert payload["checks"]["storage"]["ok"] is False
    assert payload["checks"]["storage"]["over_quota_cameras"] == ["door"]
    assert payload["checks"]["storage"]["cameras"]["door"]["reason"] == "protected_only"
    assert "storage_over_quota:door" in payload["reasons"]
    assert payload["status"] == "degraded"

    broken = _state(
        now=now,
        config=_config([SimpleNamespace(id="door", enabled=True, native_provider=None)]),
    )
    broken.storage_service = _BrokenStorage()
    fallback = await _collect(broken, repository=_Repo([SimpleNamespace(timestamp=now)]), now=now)
    assert "storage" not in fallback.get("checks", {})
    assert fallback["status"] in {"ok", "degraded", "unhealthy"}


async def test_health_reports_stream_manager_consumer_counts() -> None:
    """TR-8: /health reports cached consumer counts and defaults safely."""
    now = datetime.now(UTC)
    manager = _rtsp_manager(consumer_status=lambda: {"per_stream": {"door": 5}, "total": 5})
    state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
        manager=manager,
    )
    payload = await _collect(state, now=now)
    assert payload["checks"]["stream_manager"]["consumer_counts"] == {"door": 5}
    assert payload["checks"]["stream_manager"]["consumer_total"] == 5

    default_state = _state(
        now=now,
        poller=_running_poller(last_poll=now, last_success=now),
        manager=_rtsp_manager(),
    )
    default_payload = await _collect(default_state, now=now)
    assert default_payload["checks"]["stream_manager"]["consumer_counts"] == {}
    assert default_payload["checks"]["stream_manager"]["consumer_total"] == 0
