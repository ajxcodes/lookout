"""Deep runtime health probe, process metrics, and the no-event watchdog."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout import __version__
from lookout.adapters.native_stream_manager import (
    consumer_diagnostics,
    redact_error,
    rtsp_diagnostics,
)
from lookout.config.compat import CONFIG_LOAD_FAILED_REASON
from lookout.config.schema import RuntimeHealthConfig
from lookout.domain.local_detection import uses_cloud_events

logger = logging.getLogger(__name__)

WATCHDOG_MESSAGE_PREFIX = "Lookout watchdog: no events ingested for"
CAMERA_WATCHDOG_MESSAGE_PREFIX = "Lookout watchdog: camera"

REASON_PID_LIMIT = "pid_limit"
REASON_ZOMBIE_LIMIT = "zombie_limit"
REASON_DATABASE_UNWRITABLE = "database_unwritable"
REASON_DATABASE_PROBE_TIMEOUT = "database_probe_timeout"
REASON_NO_EVENTS_INGESTED = "no_events_ingested"
REASON_AI_CASCADE_DEGRADED = "ai_cascade_degraded"
REASON_RTSP_PORT_IN_USE = "rtsp_port_in_use"
REASON_RTSP_PORT_FALLBACK = "rtsp_port_fallback"
REASON_RECORDING_RTSP_PORT_CONFLICT = "continuous_recording_rtsp_port_conflict"
_DEGRADED_REASONS = frozenset({REASON_AI_CASCADE_DEGRADED, REASON_RTSP_PORT_FALLBACK})
_DEGRADED_REASON_PREFIXES = (
    "notification_target_unsupported:",
    "notification_dispatch_failed:",
    "storage_over_quota:",
    "storage_event_clips_over_quota:",
)
_DEGRADED_EXACT_REASONS = frozenset({"notifications_unconfigured"})


def _is_degraded_reason(reason: str) -> bool:
    return (
        reason in _DEGRADED_REASONS
        or reason in _DEGRADED_EXACT_REASONS
        or reason.startswith(_DEGRADED_REASON_PREFIXES)
    )


Clock = Callable[[], datetime]
ProcessReader = Callable[[], Any]


def _as_utc(value: Any) -> datetime | None:
    """Normalize a datetime or ISO string to timezone-aware UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _age_seconds(value: Any, now: datetime) -> float | None:
    moment = _as_utc(value)
    if moment is None:
        return None
    return max(0.0, (now - moment).total_seconds())


def camera_silence(
    camera_id: str,
    poller_health: dict[str, Any],
    *,
    now: datetime,
    started_at: Any,
    threshold_seconds: float,
    applies: bool = True,
) -> dict[str, Any]:
    """Evaluate one camera's ingestion silence.

    The silence anchor is ``last_ingested_at``, else ``first_poll_at``, else the
    process ``started_at``, else ``now``. A camera that has never ingested is
    therefore measured from its first poll attempt (falling back to process
    start), so a newly adopted camera gets a full threshold of grace. The result
    is advisory unless ``applies`` is true (native provider, not paused, seen by
    the poller).
    """
    health = poller_health if isinstance(poller_health, dict) else {}
    last_fetched = _as_utc(health.get("last_fetched_at"))
    last_ingested = _as_utc(health.get("last_ingested_at"))
    first_poll = _as_utc(health.get("first_poll_at"))
    anchor = last_ingested or first_poll or _as_utc(started_at) or now
    silence_age = max(0.0, (now - anchor).total_seconds())
    silent = bool(applies) and silence_age > float(threshold_seconds)
    message = None
    if silent:
        message = (
            f"{CAMERA_WATCHDOG_MESSAGE_PREFIX} '{camera_id}' has not ingested an event for "
            f"{int(silence_age)}s (threshold {float(threshold_seconds):.0f}s)"
        )
    return {
        "silent": silent,
        "alert": silent,
        "last_fetched_at": last_fetched.isoformat() if last_fetched is not None else None,
        "last_fetched_age_seconds": _age_seconds(last_fetched, now),
        "last_ingested_at": last_ingested.isoformat() if last_ingested is not None else None,
        "last_ingested_age_seconds": _age_seconds(last_ingested, now),
        "silence_age_seconds": silence_age,
        "threshold_seconds": float(threshold_seconds),
        "silence_threshold_seconds": float(threshold_seconds),
        "message": message,
    }


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_pid_max(text: str | None) -> int | None:
    if text is None or text == "" or text == "max":
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _count_proc_entries(proc_root: Path) -> int:
    try:
        return sum(1 for entry in proc_root.iterdir() if entry.name.isdigit())
    except OSError:
        return 0


def _scan_zombies(proc_root: Path) -> Counter[str]:
    zombies: Counter[str] = Counter()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return zombies
    for entry in entries:
        if not entry.name.isdigit():
            continue
        text = _read_text(entry / "stat")
        if not text:
            continue
        # ``comm`` may contain spaces and parentheses; split on the last ")".
        left = text.find("(")
        right = text.rfind(")")
        if left < 0 or right < left:
            continue
        comm = text[left + 1 : right]
        rest = text[right + 1 :].strip().split()
        if rest and rest[0] == "Z":
            zombies[comm] += 1
    return zombies


def read_process_metrics(
    *,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> dict[str, Any]:
    """Read PID and zombie metrics from cgroup v2/v1 with a ``/proc`` fallback."""
    pid_count = _read_int(cgroup_root / "pids.current")
    if pid_count is None:
        pid_count = _read_int(cgroup_root / "pids" / "pids.current")
    if pid_count is None:
        pid_count = _count_proc_entries(proc_root)

    pid_max = _parse_pid_max(_read_text(cgroup_root / "pids.max"))
    if pid_max is None:
        pid_max = _parse_pid_max(_read_text(cgroup_root / "pids" / "pids.max"))

    pid_percent = (pid_count / pid_max) if pid_max else None
    zombies = _scan_zombies(proc_root)
    return {
        "pid_count": pid_count,
        "pid_max": pid_max,
        "pid_percent": pid_percent,
        "zombie_count": sum(zombies.values()),
        "zombies_by_comm": dict(zombies),
    }


class RuntimeHealthProbe:
    """Collect the deep ``GET /health`` payload for a configured deployment."""

    def __init__(
        self,
        *,
        config: RuntimeHealthConfig | None,
        state: Any,
        repository: Any,
        clock: Clock | None = None,
        process_reader: ProcessReader | None = None,
    ) -> None:
        self.config = config or RuntimeHealthConfig()
        self.state = state
        self.repository = repository
        self.clock: Clock = clock or (lambda: datetime.now(UTC))
        self.process_reader: ProcessReader = process_reader or read_process_metrics

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _shallow(self) -> dict[str, Any]:
        load_error = getattr(self.state, "config_load_error", None)
        if isinstance(load_error, dict) and load_error:
            fields = [str(field) for field in (load_error.get("fields") or [])]
            reasons = (
                [f"{CONFIG_LOAD_FAILED_REASON}:{field}" for field in fields]
                if fields
                else [CONFIG_LOAD_FAILED_REASON]
            )
            return {
                "status": "degraded",
                "configured": False,
                "version": __version__,
                "reasons": reasons,
                "checks": {
                    "config": {
                        "ok": False,
                        "path": load_error.get("path"),
                        "fields": fields,
                        "reason": load_error.get("cause"),
                        "detail": load_error.get("detail"),
                    },
                    "notifications": {
                        "ok": False,
                        "configured": False,
                        "reasons": [CONFIG_LOAD_FAILED_REASON],
                    },
                },
            }
        return {
            "status": "ok",
            "configured": bool(getattr(self.state, "is_configured", False)),
            "version": __version__,
        }

    def _notification_status(self) -> dict[str, Any] | None:
        """Return the notification runtime snapshot; never raise into ``/health``."""
        runtime = getattr(self.state, "notification_runtime", None)
        if runtime is None:
            return None
        try:
            snapshot = runtime.status()
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        return snapshot if isinstance(snapshot, dict) else None

    def _shallow_with_notifications(self) -> dict[str, Any]:
        payload = self._shallow()
        reasons = list(payload.get("reasons") or [])
        snapshot = self._notification_status()
        if snapshot is not None:
            checks = payload.setdefault("checks", {})
            checks["notifications"] = snapshot
            for reason in snapshot.get("reasons") or []:
                if reason not in reasons:
                    reasons.append(reason)
        ai_health = self._ai_health() if getattr(self.state, "config", None) is not None else None
        if isinstance(ai_health, dict):
            checks = payload.setdefault("checks", {})
            checks["ai"] = ai_health
            if ai_health.get("degraded") is True and REASON_AI_CASCADE_DEGRADED not in reasons:
                reasons.append(REASON_AI_CASCADE_DEGRADED)
        face_health = self._face_health()
        if isinstance(face_health, dict):
            checks = payload.setdefault("checks", {})
            checks["face_recognition"] = face_health
        photo_health = self._photo_health()
        if isinstance(photo_health, dict):
            checks = payload.setdefault("checks", {})
            checks["photo_recognition"] = photo_health
        if reasons:
            payload["reasons"] = reasons
            if payload.get("status") == "ok":
                payload["status"] = "degraded"
        return payload

    def _cameras(self) -> list[Any]:
        config = getattr(self.state, "config", None)
        cameras = getattr(config, "cameras", None) or []
        return [camera for camera in cameras if getattr(camera, "enabled", True)]

    def _ai_health(self) -> dict[str, Any] | None:
        """Return the cascade adapter's health snapshot when it exposes one.

        Duck-typed on purpose: a deployment with no AI adapter, or one whose
        probe raises, must never break ``/health``.
        """
        adapter = getattr(self.state, "vision_adapter", None)
        health = getattr(adapter, "health", None)
        if not callable(health):
            return None
        try:
            snapshot = health()
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        return snapshot if isinstance(snapshot, dict) else None

    async def _audio_capabilities(self, cameras: list[Any]) -> dict[str, Any]:
        """Collect cached per-camera audio capabilities without network probes."""
        detector = getattr(self.state, "audio_capability_detector", None)
        detect = getattr(detector, "detect", None)
        if not callable(detect):
            return {}
        config = getattr(self.state, "config", None)
        storage = getattr(config, "storage", None) if config is not None else None
        storage_base = (
            getattr(storage, "base_path", None)
            if storage is not None
            else getattr(self.state, "media_dir", None)
        ) or getattr(self.state, "media_dir", None)
        recorder_entries: dict[str, Any] = {}
        recorder = getattr(self.state, "continuous_recorder", None)
        if recorder is not None:
            status_fn = getattr(recorder, "status", None)
            if callable(status_fn):
                try:
                    recorder_status = status_fn()
                    if inspect.isawaitable(recorder_status):
                        recorder_status = await recorder_status
                    if isinstance(recorder_status, dict):
                        recorder_entries = recorder_status
                except Exception:  # noqa: BLE001 - best-effort recorder lookup
                    recorder_entries = {}

        capabilities: dict[str, Any] = {}
        for camera in cameras:
            camera_id = str(getattr(camera, "id", camera))
            entry = recorder_entries.get(camera_id)
            candidates: list[tuple[str, str]] = []
            if storage_base is not None and str(storage_base).strip():
                events_dir = Path(storage_base) / "events"
                try:
                    matches = [
                        path for path in events_dir.glob(f"{camera_id}_*.mp4") if path.is_file()
                    ]
                    if matches:
                        newest = max(matches, key=lambda path: path.stat().st_mtime)
                        candidates.append(("clip", str(newest)))
                except OSError:
                    pass
            if isinstance(entry, dict):
                segment = entry.get("last_segment_path")
                if isinstance(segment, str) and segment.strip():
                    try:
                        if Path(segment).is_file():
                            candidates.append(("segment", segment))
                    except OSError:
                        pass
            try:
                result = await asyncio.to_thread(detect, camera_id, candidates)
            except Exception:  # noqa: BLE001 - capability probes are best effort
                continue
            if isinstance(result, dict):
                entry_payload = dict(result)
                entry_payload.pop("cached", None)
                capabilities[camera_id] = entry_payload
        return capabilities

    def _audio_health(self, capabilities: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Return the acoustic classifier capability; never raise into ``/health``.

        Duck-typed on the optional ``status()`` method so a mock/stub classifier
        without a capability report is simply absent from the payload.
        """
        classifier = getattr(self.state, "audio_classifier", None)
        status_fn = getattr(classifier, "status", None)
        if not callable(status_fn):
            if not capabilities:
                return None
            return {
                "ok": True,
                "enabled": None,
                "available": None,
                "reason": None,
                "model_path": None,
                "class_map_path": None,
                "class_count": None,
                "last_validation": None,
                "capabilities": {str(k): dict(v) for k, v in capabilities.items()},
            }
        try:
            snapshot = status_fn()
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        if not isinstance(snapshot, dict):
            if not capabilities:
                return None
            return {
                "ok": True,
                "enabled": None,
                "available": None,
                "reason": None,
                "model_path": None,
                "class_map_path": None,
                "class_count": None,
                "last_validation": None,
                "capabilities": {str(k): dict(v) for k, v in capabilities.items()},
            }
        enabled = bool(snapshot.get("enabled", True))
        available = bool(snapshot.get("available", False))
        validation = getattr(self.state, "audio_validation", None)
        last_validation: dict[str, Any] | None = None
        if isinstance(validation, dict):
            last_validation = {
                "checked_at": validation.get("checked_at"),
                "valid": validation.get("valid"),
                "reason": validation.get("reason"),
            }
        payload: dict[str, Any] = {
            "ok": bool(available or not enabled),
            "enabled": enabled,
            "available": available,
            "reason": snapshot.get("reason"),
            "model_path": snapshot.get("model_path"),
            "class_map_path": snapshot.get("class_map_path"),
            "class_count": snapshot.get("class_count"),
            "last_validation": last_validation,
        }
        if capabilities:
            payload["capabilities"] = {str(k): dict(v) for k, v in capabilities.items()}
        return payload

    def _face_health(self) -> dict[str, Any] | None:
        """Return face-recognition status; never raise into ``/health``."""
        if getattr(self.state, "config", None) is None:
            return None
        adapter = getattr(self.state, "face_recognition", None)
        status_fn = getattr(adapter, "status", None)
        if not callable(status_fn):
            return None
        try:
            snapshot = status_fn()
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        if not isinstance(snapshot, dict):
            return None
        enabled = bool(snapshot.get("enabled", True))
        available = bool(snapshot.get("available", False))
        return {
            "ok": bool(available or not enabled),
            "enabled": enabled,
            "available": available,
            "backend": snapshot.get("backend"),
            "reason": snapshot.get("reason"),
            "model_name": snapshot.get("model_name"),
            "detector_model_path": snapshot.get("detector_model_path"),
            "embedding_model_path": snapshot.get("embedding_model_path"),
            "detector_available": snapshot.get("detector_available"),
            "embedding_available": snapshot.get("embedding_available"),
            "detector_reason": snapshot.get("detector_reason"),
            "embedding_reason": snapshot.get("embedding_reason"),
            "execution_provider": snapshot.get("execution_provider"),
            "gallery_embeddings": snapshot.get("gallery_embeddings"),
        }

    def _photo_health(self) -> dict[str, Any] | None:
        """Return photo-recognition backend status; never raise into ``/health``."""
        if getattr(self.state, "config", None) is None:
            return None
        adapter = getattr(self.state, "photo_matcher", None)
        status_fn = getattr(adapter, "status", None)
        if not callable(status_fn):
            return None
        try:
            snapshot = status_fn()
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        if not isinstance(snapshot, dict):
            return None
        enabled = bool(snapshot.get("enabled", True))
        available = bool(snapshot.get("available", False))
        return {
            "ok": bool(available or not enabled),
            "enabled": enabled,
            "available": available,
            "backend": snapshot.get("backend"),
            "reason": snapshot.get("reason"),
            "onnx_available": snapshot.get("onnx_available"),
            "fallback_reason": snapshot.get("fallback_reason"),
            "model_path": snapshot.get("model_path"),
            "similarity_threshold": snapshot.get("similarity_threshold"),
            "execution_provider": snapshot.get("execution_provider"),
        }

    def _native_required(self, cameras: list[Any]) -> bool:
        config = getattr(self.state, "config", None)
        global_local = bool(
            getattr(
                getattr(config, "continuous_recording", None),
                "local_detection_enabled",
                False,
            )
        )
        return any(
            str(getattr(camera, "native_provider", "") or "").lower() in ("wyze", "ring")
            and uses_cloud_events(
                getattr(camera, "detection_mode", None),
                global_local_enabled=global_local,
            )
            for camera in cameras
        )

    def _poller_health(self, poller: Any) -> dict[str, Any]:
        health = getattr(poller, "health", None)
        if isinstance(health, dict):
            return health
        return {}

    def _camera_health(self, poller_health: dict[str, Any]) -> dict[str, Any]:
        cameras = poller_health.get("cameras")
        if isinstance(cameras, dict):
            return {str(key): value for key, value in cameras.items() if isinstance(value, dict)}
        return {}

    def _stream_manager(self) -> Any:
        return getattr(self.state, "native_stream_manager", None)

    def _stream_health(self, camera_id: str) -> dict[str, Any]:
        manager = self._stream_manager()
        if manager is None:
            return {}
        getter = getattr(manager, "stream_health", None)
        if not callable(getter):
            return {}
        try:
            value = getter(camera_id)
        except Exception:
            return {}
        return value if isinstance(value, dict) else {}

    async def _read_process_metrics(self) -> dict[str, Any]:
        try:
            value = self.process_reader()
            if inspect.isawaitable(value):
                value = await value
        except Exception as exc:  # noqa: BLE001 - metrics must never break /health
            logger.debug("Process metrics unavailable: %s", exc)
            return {
                "pid_count": 0,
                "pid_max": None,
                "pid_percent": None,
                "zombie_count": 0,
                "zombies_by_comm": {},
            }
        return value if isinstance(value, dict) else {}

    async def _probe_database(self) -> dict[str, Any]:
        fallback_error = getattr(self.state, "repository_fallback_error", None)
        if fallback_error:
            return {"ok": False, "error": redact_error(fallback_error)}

        probe = getattr(self.repository, "probe_writable", None)
        if probe is None:
            manager = getattr(self.repository, "manager", None)
            probe = getattr(manager, "probe_writable", None)
        if not callable(probe):
            return {"ok": True, "error": None}

        try:
            result = probe()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=self.config.db_check_timeout_seconds)
        except TimeoutError:
            return {"ok": False, "error": REASON_DATABASE_PROBE_TIMEOUT}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalized into a health reason
            return {"ok": False, "error": redact_error(str(exc)) or "database is not writable"}
        return {"ok": True, "error": None}

    async def _latest_event(self, camera_id: str | None) -> Any:
        finder = getattr(self.repository, "find", None)
        if not callable(finder):
            return None
        kwargs: dict[str, Any] = {"limit": 1}
        if camera_id is not None:
            kwargs["camera_id"] = camera_id
        try:
            result = finder(**kwargs)
            if inspect.isawaitable(result):
                events = await asyncio.wait_for(
                    result, timeout=self.config.db_check_timeout_seconds
                )
            else:
                events = result
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - per-camera lookup is best effort
            logger.debug("Event lookup failed for %s: %s", camera_id, exc)
            return None
        if not events:
            return None
        event = events[0]
        return getattr(event, "timestamp", None) or (
            event.get("timestamp") if isinstance(event, dict) else None
        )

    @staticmethod
    def _camera_entry(
        camera_id: str,
        poller_health: dict[str, Any],
        stream_health: dict[str, Any],
        last_event_at: Any,
        now: datetime,
        *,
        started_at: Any = None,
        silence_threshold: float = 14400.0,
        silence_applies: bool = False,
    ) -> dict[str, Any]:
        last_poll = _as_utc(poller_health.get("last_poll_at"))
        last_success = _as_utc(poller_health.get("last_success_at"))
        event_moment = _as_utc(last_event_at)
        merged_failures = max(
            int(poller_health.get("consecutive_failures") or 0),
            int(stream_health.get("consecutive_failures") or 0),
        )
        next_retry = _as_utc(poller_health.get("next_retry_at"))
        poller_retry = float(poller_health.get("retry_after_seconds") or 0.0)
        if next_retry is not None and next_retry > now:
            poller_retry = max(poller_retry, (next_retry - now).total_seconds())
        retry_after = float(stream_health.get("retry_after_seconds") or poller_retry or 0.0)
        backoff_active = retry_after > 0.0 or (next_retry is not None and next_retry > now)
        raw_error = stream_health.get("error")
        entry = {
            "camera_id": camera_id,
            "last_poll_at": last_poll.isoformat() if last_poll is not None else None,
            "last_poll_age_seconds": _age_seconds(last_poll, now),
            "last_success_at": last_success.isoformat() if last_success is not None else None,
            "last_success_age_seconds": _age_seconds(last_success, now),
            "last_event_at": event_moment.isoformat() if event_moment is not None else None,
            "last_event_age_seconds": _age_seconds(event_moment, now),
            "consecutive_failures": merged_failures,
            "retry_after_seconds": retry_after,
            "backoff_active": backoff_active,
            "status": stream_health.get("status") or "ok",
            "classification": stream_health.get("classification") or "unknown",
            "error": redact_error(raw_error) if raw_error else None,
            "fetched": int(poller_health.get("fetched") or 0),
            "deduped": int(poller_health.get("deduped") or 0),
            "filtered": int(poller_health.get("filtered") or 0),
            "filtered_stale": int(poller_health.get("filtered_stale") or 0),
            "filtered_kind": int(poller_health.get("filtered_kind") or 0),
            "ingested": int(poller_health.get("ingested") or 0),
            "dropped": int(poller_health.get("dropped") or 0),
        }
        silence = camera_silence(
            camera_id,
            poller_health,
            now=now,
            started_at=started_at,
            threshold_seconds=silence_threshold,
            applies=silence_applies,
        )
        entry.update(silence)
        if not silence_applies:
            entry["silent"] = False
        return entry

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def _recording_health(self, recorder: Any) -> dict[str, Any]:
        """Summarize per-camera recorder buffer pressure and local detection."""
        block: dict[str, Any] = {
            "ok": True,
            "required": False,
            "cameras": {},
            "buffer_bytes": 0,
            "buffer_pressure_cameras": [],
            "local_candidates": 0,
            "deduped": 0,
            "sampling_errors": 0,
            "unhealthy_cameras": [],
            "failure_reasons": {},
        }
        if recorder is None:
            return block
        try:
            status = recorder.status()
            if inspect.isawaitable(status):
                status = await status
        except Exception as exc:  # noqa: BLE001 - health must never fail
            logger.debug("Recorder status collection failed: %s", exc)
            return block
        if not isinstance(status, dict) or not status:
            return block

        cameras: dict[str, Any] = {}
        pressure_cameras: list[str] = []
        unhealthy: list[str] = []
        failure_reasons: dict[str, str] = {}
        total_bytes = 0
        total_candidates = 0
        total_deduped = 0
        total_ai_runs = 0
        total_ai_classified = 0
        total_recorded = 0
        total_sampling_errors = 0
        required = False
        for camera_id, entry in status.items():
            if not isinstance(entry, dict):
                continue
            cid = str(camera_id)
            buffer: dict[str, Any] = (
                entry["buffer"] if isinstance(entry.get("buffer"), dict) else {}
            )
            local: dict[str, Any] = (
                entry["local_detection"] if isinstance(entry.get("local_detection"), dict) else {}
            )
            frames = int(buffer.get("frames") or 0)
            buffer_bytes = int(buffer.get("bytes") or 0)
            candidates = int(local.get("candidates") or 0)
            deduped = int(local.get("deduped") or 0)
            ai_runs = int(local.get("ai_runs") or 0)
            ai_classified = int(local.get("ai_classified") or 0)
            recorded = int(local.get("recorded") or 0)
            sampling_errors = int(local.get("sampling_errors") or 0)
            cameras[cid] = {
                "state": entry.get("state"),
                "running": bool(entry.get("running", False)),
                "failure_reason": entry.get("failure_reason"),
                "buffer_frames": frames,
                "buffer_bytes": buffer_bytes,
                "pressure": bool(buffer.get("pressure", False)),
                "latest_frame_age_seconds": buffer.get("latest_frame_age_seconds"),
                "local_candidates": candidates,
                "deduped": deduped,
                "mode": local.get("mode"),
                "detection_running": bool(local.get("running", False)),
                "ai_runs": ai_runs,
                "ai_classified": ai_classified,
                "ai_skipped": int(local.get("ai_skipped") or 0),
                "recorded": recorded,
                "sampling_errors": sampling_errors,
                "dropped_busy": int(local.get("dropped_busy") or 0),
                "consecutive_sampling_failures": int(
                    local.get("consecutive_sampling_failures") or 0
                ),
                "sampling_interval_seconds": local.get("sampling_interval_seconds"),
                "threshold": local.get("threshold"),
                "min_frames": local.get("min_frames"),
                "cooldown_seconds": local.get("cooldown_seconds"),
                "last_motion_at": local.get("last_motion_at"),
                "last_ai_at": local.get("last_ai_at"),
                "last_recorded_at": local.get("last_recorded_at"),
                "last_sampling_error": local.get("last_sampling_error"),
                "last_sampling_error_at": local.get("last_sampling_error_at"),
                "last_successful_sample_at": local.get("last_successful_sample_at"),
                "last_sampling_recovered_at": local.get("last_sampling_recovered_at"),
                "sampling_status": local.get("sampling_status"),
                "sampling_status_detail": local.get("sampling_status_detail"),
                "record_audio": entry.get("record_audio"),
                "restart_count": int(entry.get("restart_count") or 0),
                "backoff_seconds": entry.get("backoff_seconds"),
                "next_retry_at": entry.get("next_retry_at"),
                "last_recovery_at": entry.get("last_recovery_at"),
                "circuit_state": entry.get("circuit_state") or "closed",
            }
            total_bytes += buffer_bytes
            total_candidates += candidates
            total_deduped += deduped
            total_ai_runs += ai_runs
            total_ai_classified += ai_classified
            total_recorded += recorded
            total_sampling_errors += sampling_errors
            if entry.get("enabled") or local.get("enabled"):
                required = True
            if buffer.get("pressure"):
                pressure_cameras.append(cid)
            if (
                entry.get("enabled")
                and entry.get("supported", True)
                and entry.get("state") == "unhealthy"
            ):
                unhealthy.append(cid)
                failure_reasons[cid] = str(entry.get("failure_reason") or "")

        block.update(
            {
                "ok": not unhealthy,
                "required": required,
                "cameras": cameras,
                "buffer_bytes": total_bytes,
                "buffer_pressure_cameras": sorted(pressure_cameras),
                "local_candidates": total_candidates,
                "deduped": total_deduped,
                "sampling_errors": total_sampling_errors,
                "ai_runs": total_ai_runs,
                "ai_classified": total_ai_classified,
                "recorded": total_recorded,
                "unhealthy_cameras": sorted(unhealthy),
                "failure_reasons": failure_reasons,
            }
        )
        return block

    async def _storage_health(self, storage_service: Any) -> dict[str, Any] | None:
        """Return the per-camera quota block; never fail ``/health``."""
        if storage_service is None:
            return None
        collector = getattr(storage_service, "get_camera_usages", None)
        if not callable(collector):
            return None
        try:
            result = collector()
            if inspect.isawaitable(result):
                result = await result
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - health telemetry is best effort
            return None
        if not isinstance(result, list):
            return None
        cameras: dict[str, Any] = {}
        over_quota_cameras: list[str] = []
        total_bytes = 0
        for usage in result:
            camera_id = str(getattr(usage, "camera_id", "") or "")
            if not camera_id:
                continue
            entry = usage.to_dict() if hasattr(usage, "to_dict") else {}
            limits = entry.get("limits") if isinstance(entry, dict) else {}
            forecast = entry.get("forecast") if isinstance(entry, dict) else {}
            classes = entry.get("classes") if isinstance(entry, dict) else {}
            over = bool(entry.get("over_quota")) if isinstance(entry, dict) else False
            used = int(entry.get("total_bytes") or 0) if isinstance(entry, dict) else 0
            quota = None
            if isinstance(limits, dict) and limits.get("max_storage_gb") is not None:
                quota = int(float(limits["max_storage_gb"]) * (1024**3))
            state: dict[str, Any] = {}
            state_getter = getattr(storage_service, "camera_quota_state", None)
            if callable(state_getter):
                try:
                    state = state_getter(camera_id) or {}
                except Exception:  # noqa: BLE001 - cached state is best effort
                    state = {}
            cameras[camera_id] = {
                "used_bytes": used,
                "quota_bytes": quota,
                "over_quota": over,
                "over_quota_classes": (
                    list(entry.get("over_quota_classes") or []) if isinstance(entry, dict) else []
                ),
                "forecast_state": (forecast.get("state") if isinstance(forecast, dict) else None),
                "retention_days": (
                    limits.get("continuous_retention_days") if isinstance(limits, dict) else None
                ),
                "reason": state.get("reason") if isinstance(state, dict) else None,
                "event_clip_bytes": (
                    int((classes.get("event_clips") or {}).get("bytes") or 0)
                    if isinstance(classes, dict) and isinstance(classes.get("event_clips"), dict)
                    else 0
                ),
            }
            total_bytes += used
            if over:
                over_quota_cameras.append(camera_id)
        config = getattr(storage_service, "config", None)
        quota_bytes = getattr(config, "max_storage_bytes", None)
        unattributed = 0
        getter = getattr(storage_service, "get_unattributed_exports", None)
        if callable(getter):
            try:
                payload = getter()
                if isinstance(payload, dict):
                    unattributed = int(payload.get("bytes") or 0)
            except Exception:  # noqa: BLE001 - best effort
                unattributed = 0
        return {
            "ok": not over_quota_cameras,
            "total_bytes": total_bytes,
            "quota_bytes": quota_bytes,
            "over_quota_cameras": over_quota_cameras,
            "cameras": cameras,
            "unattributed_exports_bytes": unattributed,
        }

    async def collect(self) -> dict[str, Any]:
        config = getattr(self.state, "config", None)
        cameras = self._cameras()
        if config is None or not self.config.enabled or not cameras:
            return self._shallow_with_notifications()

        now = _as_utc(self.clock()) or datetime.now(UTC)
        reasons: list[str] = []

        metrics = await self._read_process_metrics()
        pid_count = int(metrics.get("pid_count") or 0)
        pid_max = metrics.get("pid_max")
        pid_percent = metrics.get("pid_percent")
        zombie_count = int(metrics.get("zombie_count") or 0)
        zombies_by_comm = metrics.get("zombies_by_comm") or {}
        process_ok = True
        if isinstance(pid_percent, (int, float)) and pid_percent > self.config.max_pid_percent:
            process_ok = False
            reasons.append(REASON_PID_LIMIT)
        if zombie_count > self.config.max_zombie_processes:
            process_ok = False
            reasons.append(REASON_ZOMBIE_LIMIT)

        database = await self._probe_database()
        if not database["ok"]:
            reasons.append(
                REASON_DATABASE_PROBE_TIMEOUT
                if database.get("error") == REASON_DATABASE_PROBE_TIMEOUT
                else REASON_DATABASE_UNWRITABLE
            )

        poller = getattr(self.state, "native_event_poller", None)
        poller_health = self._poller_health(poller)
        poller_running = bool(getattr(poller, "running", poller_health.get("running", False)))
        native_required = self._native_required(cameras)
        started_at = (
            _as_utc(getattr(self.state, "started_at", None))
            or _as_utc(poller_health.get("started_at"))
            or now
        )

        if native_required and poller is None:
            reasons.append("native_event_poller_missing")
        elif native_required and not poller_running:
            reasons.append("native_event_poller_not_running")

        last_poll = poller_health.get("last_poll")
        last_success = poller_health.get("last_success")
        last_poll_moment = _as_utc(last_poll)
        last_success_moment = _as_utc(last_success)
        poller_missing = native_required and poller is None
        # Poll-age checks only apply when a native poller is expected or one is
        # actually present. An RTSP-only/sidecar deployment has neither, so its
        # absent poll timestamps are not staleness.
        poller_expected = native_required or poller is not None
        if poller_expected and not poller_missing:
            poll_age = _age_seconds(last_poll, now)
            if last_poll is None:
                if (now - started_at).total_seconds() > self.config.max_poll_age_seconds:
                    reasons.append("last_poll_stale")
            elif poll_age is not None and poll_age > self.config.max_poll_age_seconds:
                reasons.append("last_poll_stale")

            success_age = _age_seconds(last_success, now)
            if last_success is None:
                if (now - started_at).total_seconds() > self.config.max_poll_age_seconds:
                    reasons.append("last_success_stale")
            elif success_age is not None and success_age > self.config.max_poll_age_seconds:
                reasons.append("last_success_stale")

        poller_cameras = self._camera_health(poller_health)
        paused_providers = {
            str(provider).lower() for provider in (poller_health.get("paused_providers") or [])
        }
        camera_payload: dict[str, Any] = {}
        watchdog_cameras: dict[str, Any] = {}
        silent_cameras: list[str] = []
        latest_event: datetime | None = None
        for camera in cameras:
            camera_id = str(getattr(camera, "id", camera))
            camera_poller = poller_cameras.get(camera_id, {})
            provider = str(getattr(camera, "native_provider", "") or "").lower()
            silence_applies = (
                provider in ("wyze", "ring")
                and provider not in paused_providers
                and bool(camera_poller)
            )
            stream = self._stream_health(camera_id)
            event_at = await self._latest_event(camera_id)
            event_moment = _as_utc(event_at)
            if event_moment is not None and (latest_event is None or event_moment > latest_event):
                latest_event = event_moment
            entry = self._camera_entry(
                camera_id,
                camera_poller,
                stream,
                event_at,
                now,
                started_at=started_at,
                silence_threshold=self.config.max_camera_silence_seconds,
                silence_applies=silence_applies,
            )
            camera_payload[camera_id] = entry
            if silence_applies:
                watchdog_cameras[camera_id] = entry
                if entry["silent"]:
                    silent_cameras.append(camera_id)
                    reasons.append(f"camera_silent:{camera_id}")
            if (
                entry["consecutive_failures"] >= self.config.max_consecutive_failures
                or entry["backoff_active"]
            ):
                reasons.append(f"camera_backoff:{camera_id}")

        if latest_event is None:
            latest_event = _as_utc(await self._latest_event(None))
        event_age = _age_seconds(latest_event, now)
        no_events = False
        if latest_event is None:
            no_events = (now - started_at).total_seconds() > self.config.max_event_age_seconds
        elif event_age is not None and event_age > self.config.max_event_age_seconds:
            no_events = True
        if no_events:
            reasons.append(REASON_NO_EVENTS_INGESTED)

        ingest_ok = not no_events and not silent_cameras
        watchdog_message = None
        if no_events:
            measured = int(event_age) if event_age is not None else "unknown"
            watchdog_message = (
                f"{WATCHDOG_MESSAGE_PREFIX} {measured}s "
                f"(threshold {self.config.max_event_age_seconds:.0f}s)"
            )

        # Embedded go2rtc RTSP listener state (#240): a failed bind is a hard
        # reason; a verified fallback port is a degraded (200) reason.
        manager = self._stream_manager()
        if manager is not None:
            if getattr(manager, "rtsp_bound", None) is False:
                reasons.append(REASON_RTSP_PORT_IN_USE)
            elif getattr(manager, "running", False) and bool(
                getattr(manager, "rtsp_port_conflict", False)
            ):
                reasons.append(REASON_RTSP_PORT_FALLBACK)

        recording = await self._recording_health(getattr(self.state, "continuous_recorder", None))
        unhealthy_cameras = recording.pop("unhealthy_cameras", [])
        recording_failure_reasons = recording.pop("failure_reasons", {}) or {}
        for camera_id in unhealthy_cameras:
            if recording_failure_reasons.get(str(camera_id)) == "rtsp_port_conflict":
                reasons.append(f"{REASON_RECORDING_RTSP_PORT_CONFLICT}:{camera_id}")
            else:
                reasons.append(f"continuous_recording_unhealthy:{camera_id}")
        # Merge the detection block into the sibling per-camera payload so the
        # #176 watchdog and the recording summary expose the same evidence.
        recording_cameras = recording.get("cameras")
        if isinstance(recording_cameras, dict):
            for camera_id, detection in recording_cameras.items():
                camera_entry = camera_payload.get(str(camera_id))
                if isinstance(camera_entry, dict) and isinstance(detection, dict):
                    camera_entry["local_detection"] = dict(detection)

        ai_health = self._ai_health()
        if isinstance(ai_health, dict) and ai_health.get("degraded") is True:
            reasons.append(REASON_AI_CASCADE_DEGRADED)
        audio_capabilities = await self._audio_capabilities(cameras)
        audio_health = self._audio_health(audio_capabilities)
        face_health = self._face_health()
        photo_health = self._photo_health()
        storage_health = await self._storage_health(getattr(self.state, "storage_service", None))
        if isinstance(storage_health, dict):
            for camera_id in storage_health.get("over_quota_cameras") or []:
                entry = (storage_health.get("cameras") or {}).get(str(camera_id), {})
                classes = set(entry.get("over_quota_classes") or [])
                new_reasons: list[str] = []
                if classes - {"event_clips"} or not classes:
                    new_reasons.append(f"storage_over_quota:{camera_id}")
                if "event_clips" in classes:
                    new_reasons.append(f"storage_event_clips_over_quota:{camera_id}")
                for reason in new_reasons:
                    if reason not in reasons:
                        reasons.append(reason)
                camera_entry = camera_payload.get(str(camera_id))
                if isinstance(camera_entry, dict):
                    camera_entry["over_quota"] = True
                    camera_entry["storage"] = dict(entry)
        notification_status = self._notification_status()
        if notification_status is not None:
            for reason in notification_status.get("reasons") or []:
                if reason not in reasons:
                    reasons.append(reason)
        hard_reasons = [reason for reason in reasons if not _is_degraded_reason(reason)]
        status = "unhealthy" if hard_reasons else ("degraded" if reasons else "ok")

        payload: dict[str, Any] = {
            "status": status,
            "configured": bool(getattr(self.state, "is_configured", False)),
            "version": __version__,
            "checks": {
                "processes": {
                    "ok": process_ok,
                    "pid_count": pid_count,
                    "pid_max": pid_max,
                    "pid_percent": pid_percent,
                    "zombie_count": zombie_count,
                    "zombies_by_comm": zombies_by_comm,
                },
                "database": {"ok": bool(database["ok"]), "error": database.get("error")},
                "poller": {
                    "ok": (not native_required) or (poller_running and not poller_missing),
                    "required": native_required,
                    "running": poller_running,
                    "last_poll": last_poll_moment.isoformat()
                    if last_poll_moment is not None
                    else None,
                    "last_poll_age_seconds": _age_seconds(last_poll, now),
                    "last_success": last_success_moment.isoformat()
                    if last_success_moment is not None
                    else None,
                    "last_success_age_seconds": _age_seconds(last_success, now),
                    "consecutive_failures": int(poller_health.get("consecutive_failures") or 0),
                    "event_counters": {
                        counter: sum(
                            int(camera.get(counter) or 0) for camera in poller_cameras.values()
                        )
                        for counter in (
                            "fetched",
                            "deduped",
                            "filtered",
                            "filtered_stale",
                            "filtered_kind",
                            "ingested",
                            "dropped",
                        )
                    },
                },
                "ingest": {
                    "ok": ingest_ok,
                    "last_event_at": latest_event.isoformat() if latest_event is not None else None,
                    "last_event_age_seconds": event_age,
                    "threshold_seconds": self.config.max_event_age_seconds,
                    "silent_cameras": silent_cameras,
                },
                "recording": recording,
            },
            "cameras": camera_payload,
            "watchdog": {
                "no_events": no_events,
                "alert": no_events or bool(silent_cameras),
                "threshold_seconds": self.config.max_event_age_seconds,
                "message": watchdog_message,
                "cameras": watchdog_cameras,
                "silent_cameras": silent_cameras,
            },
            "reasons": reasons,
        }
        if notification_status is not None:
            payload["checks"]["notifications"] = notification_status
        if manager is not None:
            payload["checks"]["stream_manager"] = {
                **rtsp_diagnostics(manager),
                **consumer_diagnostics(manager),
            }
        if isinstance(ai_health, dict):
            payload["checks"]["ai"] = ai_health
        if isinstance(audio_health, dict):
            payload["checks"]["audio"] = audio_health
        if isinstance(face_health, dict):
            payload["checks"]["face_recognition"] = face_health
        if isinstance(photo_health, dict):
            payload["checks"]["photo_recognition"] = photo_health
        if isinstance(storage_health, dict):
            payload["checks"]["storage"] = storage_health
        return payload


class RuntimeHealthMonitor:
    """Periodically collect runtime health, cache it, and rate-limit watchdog alerts."""

    def __init__(
        self,
        probe: RuntimeHealthProbe,
        *,
        state: Any = None,
        check_interval_seconds: float = 30.0,
        alert_interval_seconds: float = 3600.0,
        clock: Clock | None = None,
    ) -> None:
        self.probe = probe
        self.state = state
        self.check_interval_seconds = max(0.1, float(check_interval_seconds))
        self.alert_interval_seconds = max(0.0, float(alert_interval_seconds))
        self.clock: Clock = clock or probe.clock
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_status: str | None = None
        self._last_alert_at: datetime | None = None
        self._camera_alert_at: dict[str, datetime] = {}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop_event.set()
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            await self.check_once()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.check_interval_seconds)

    async def check_once(self) -> dict[str, Any] | None:
        """Collect one snapshot, cache it, and emit transition/watchdog logs."""
        try:
            payload = await self.probe.collect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a probe bug must not kill the monitor
            logger.warning("Runtime health probe failed: %s", exc)
            return None

        if self.state is not None:
            with contextlib.suppress(Exception):
                self.state.runtime_health_snapshot = payload

        status = str(payload.get("status") or "ok")
        if status in ("unhealthy", "degraded") and status != self._last_status:
            logger.warning("Lookout runtime health degraded: %s", payload.get("reasons"))
        elif status == "ok" and self._last_status in ("unhealthy", "degraded"):
            logger.info("Lookout runtime health recovered")
        self._last_status = status

        watchdog = payload.get("watchdog")
        if isinstance(watchdog, dict) and watchdog.get("no_events"):
            now = _as_utc(self.clock()) or datetime.now(UTC)
            if (
                self._last_alert_at is None
                or (now - self._last_alert_at).total_seconds() >= self.alert_interval_seconds
            ):
                message = watchdog.get("message") or WATCHDOG_MESSAGE_PREFIX
                logger.error("%s", message)
                self._last_alert_at = now
        if isinstance(watchdog, dict):
            self._log_camera_silence(watchdog.get("cameras"))
        return payload

    def _log_camera_silence(self, cameras: Any) -> None:
        """Log each newly silent camera at most once per alert interval.

        Recovered cameras are dropped from the rate-limit map so a later
        recurrence logs again immediately.
        """
        if not isinstance(cameras, dict):
            return
        now = _as_utc(self.clock()) or datetime.now(UTC)
        for camera_id, state in cameras.items():
            silent = isinstance(state, dict) and bool(state.get("silent"))
            if not silent:
                self._camera_alert_at.pop(camera_id, None)
                continue
            last_alert = self._camera_alert_at.get(camera_id)
            if last_alert is not None and (
                (now - last_alert).total_seconds() < self.alert_interval_seconds
            ):
                continue
            message = (
                state.get("message") if isinstance(state, dict) else None
            ) or f"{CAMERA_WATCHDOG_MESSAGE_PREFIX} '{camera_id}' is silent"
            logger.error("%s", message)
            self._camera_alert_at[camera_id] = now


__all__ = [
    "CAMERA_WATCHDOG_MESSAGE_PREFIX",
    "RuntimeHealthConfig",
    "RuntimeHealthMonitor",
    "RuntimeHealthProbe",
    "WATCHDOG_MESSAGE_PREFIX",
    "camera_silence",
    "read_process_metrics",
]
