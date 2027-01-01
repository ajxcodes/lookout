"""Supervised continuous recorder: one FFmpeg subprocess per camera into shared pool."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import json
import logging
import math
import os
import random
import subprocess
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from PIL import Image

from lookout.adapters.native_stream_manager import redact_error
from lookout.adapters.subprocess_utils import terminate_and_reap
from lookout.config.schema import (
    RING_CONTINUOUS_UNSUPPORTED_REASON,
    ContinuousRecordingConfig,
    TranscodeConfig,
    resolve_record_audio,
)
from lookout.domain.frame_window import (
    TimeWindow,
    WindowPolicy,
    evenly_spaced,
    resolve_window,
    sampling_interval,
)
from lookout.domain.local_detection import (
    MotionGate,
    motion_threshold_for_sensitivity,
    resolve_detection_mode,
    uses_local_detection,
)

logger = logging.getLogger(__name__)

_DEFAULT_STDERR_DRAIN_TIMEOUT_SECONDS = 5.0
_MAX_CANDIDATE_TASKS = 2
_MOTION_THUMBNAIL_SIZE = (64, 64)
_DEFAULT_RING_DETECTION_INTERVAL_SECONDS = 6.0
_DEFAULT_CANDIDATE_COOLDOWN_SECONDS = 30.0
_DEFAULT_CAMERA_SENSITIVITY = 0.5
_SAMPLER_GATE_SLEEP_SECONDS = 1.0

# Slack within which a now-anchored clip is re-timed to the requested span. The
# discrete sample grid costs up to one sampling interval, so an exact span
# comparison would mark a healthy clip partial.
_SPAN_TOLERANCE_SECONDS = 0.5

# Audio-bearing continuous segments are written as fragmented MP4 so a segment
# that FFmpeg is still writing has a readable ``moov`` and flushed fragments.
# Without this, ``ffprobe`` reports ``moov atom not found`` until rotation and
# buffered clips cannot mux audio from the newest (in-progress) segment.
_AUDIO_SEGMENT_FORMAT_OPTIONS = (
    "flush_packets=1:movflags=+frag_keyframe+empty_moov+default_base_moof:frag_duration=250000"
)
# Age formatting bounds for the sampling-health wording. Seconds are shown
# below ``90``, minutes below ``90`` minutes, hours below ``48`` hours, and
# whole days above that so a stale camera reads at a glance.
_AGE_MAX_SECONDS = 90.0
_AGE_MAX_MINUTES = 90.0
_AGE_MAX_HOURS = 48.0
_SECONDS_PER_MINUTE = 60.0
_MINUTES_PER_HOUR = 60.0
_HOURS_PER_DAY = 24.0

# Sampling status tokens and fallbacks shared by status and health payloads.
_SAMPLING_STATUS_FAILING = "failing"
_SAMPLING_STATUS_OK = "ok"
_SAMPLING_STATUS_UNKNOWN = "unknown"
_SAMPLING_UNKNOWN_DETAIL = "awaiting first sample"
_SAMPLING_ERROR_FALLBACK = "capture_error"

# Continuous-recorder failure classification. These reasons let health/status
# distinguish an RTSP port collision from a missing go2rtc stream.
FAILURE_RTSP_PORT_CONFLICT = "rtsp_port_conflict"
FAILURE_STREAM_MISSING = "stream_missing"
FAILURE_AUTH = "auth_failed"
FAILURE_UNREACHABLE = "unreachable"
FAILURE_UNKNOWN = "unknown"

DEFAULT_RESTART_BACKOFF_MIN_SECONDS = 1.0
DEFAULT_RESTART_BACKOFF_MAX_SECONDS = 120.0
DEFAULT_RESTART_JITTER_FRACTION = 0.2
MAX_RESTART_BACKOFF_EXPONENT = 20


def restart_backoff_bounds(
    consecutive_failures: int,
    *,
    min_seconds: float,
    max_seconds: float,
    jitter_fraction: float,
) -> tuple[float, float]:
    """Return bounded ``(low, high)`` delays for a jittered exponential backoff."""
    minimum = max(0.0, float(min_seconds))
    maximum = max(minimum, float(max_seconds))
    jitter = min(1.0, max(0.0, float(jitter_fraction)))
    exponent = min(max(int(consecutive_failures) - 1, 0), MAX_RESTART_BACKOFF_EXPONENT)
    try:
        base = minimum * (2.0**exponent)
    except OverflowError:
        base = maximum
    if not math.isfinite(base):
        base = maximum
    base = min(maximum, base)
    low = max(minimum, base * (1.0 - jitter))
    high = min(maximum, base * (1.0 + jitter))
    return (min(low, high), max(low, high))


def compute_restart_backoff(
    consecutive_failures: int,
    *,
    min_seconds: float,
    max_seconds: float,
    jitter_fraction: float,
    sample: float | None = None,
) -> float:
    """Return one bounded restart delay, with optional deterministic jitter sample."""
    low, high = restart_backoff_bounds(
        consecutive_failures,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
        jitter_fraction=jitter_fraction,
    )
    if high <= low:
        return low
    if sample is None:
        sample_value = random.random()
    else:
        try:
            sample_value = float(sample)
        except (TypeError, ValueError):
            sample_value = 0.0
    if not math.isfinite(sample_value):
        sample_value = 0.0
    sample_value = min(1.0, max(0.0, sample_value))
    return low + (high - low) * sample_value


def classify_recorder_failure(stderr: str | None, *, rtsp_bound: bool | None = True) -> str:
    """Classify ffmpeg/failure text into an actionable recording failure reason."""
    text = (stderr or "").lower()
    if rtsp_bound is False or "address already in use" in text:
        return FAILURE_RTSP_PORT_CONFLICT
    if ("describe" in text and "404" in text) or "404 not found" in text:
        return FAILURE_STREAM_MISSING
    if "401" in text or "unauthorized" in text:
        return FAILURE_AUTH
    if (
        "connection refused" in text
        or "connection reset" in text
        or "timed out" in text
        or "timeout" in text
        or "could not connect" in text
        or "connection failure" in text
    ):
        return FAILURE_UNREACHABLE
    return FAILURE_UNKNOWN


def _awaitable_dict_cls() -> Any:
    try:
        from lookout.adapters.native_event_poller import _AwaitableDict

        return _AwaitableDict
    except Exception:  # pragma: no cover - fallback
        return dict[str, Any]


_AwaitableDict = _awaitable_dict_cls()


class _AwaitableResult(dict[str, Any]):
    def __await__(self) -> Any:
        async def _coro() -> _AwaitableResult:
            return self

        return _coro().__await__()


PreloadCallback = Callable[[set[str]], None | Awaitable[None]]


@dataclass
class FrameSample:
    """One buffered JPEG frame with wall-clock and monotonic timestamps."""

    at: datetime
    mono: float
    data: bytes


@dataclass
class LocalCandidate:
    """A motion candidate derived from the rolling frame buffer."""

    camera_id: str
    candidate_id: str
    at: datetime
    frame: bytes
    motion_score: float
    provider: str = ""
    clip_seconds: float = 0.0


@dataclass(frozen=True)
class ClipWindowInfo:
    """The actual encoded media span of one buffered clip."""

    path: Path
    window: TimeWindow
    partial: bool = False
    partial_reason: str | None = None
    audio_status: str | None = None
    audio_reason: str | None = None
    audio_duration_seconds: float | None = None


@dataclass
class _RecoveryState:
    """Tiny per-camera restart/circuit recovery state."""

    consecutive_failures: int = 0
    restart_count: int = 0
    circuit_state: str = "closed"
    backoff_seconds: float = 0.0
    next_retry_at: datetime | None = None
    last_recovery_at: datetime | None = None


@dataclass
class _LocalDetectionMetrics:
    candidates: int = 0
    deduped: int = 0
    dropped_busy: int = 0
    sampling_errors: int = 0
    last_candidate_at: datetime | None = None
    last_suppressed_reason: str | None = None
    ai_runs: int = 0
    ai_classified: int = 0
    ai_skipped: int = 0
    recorded: int = 0
    last_motion_at: datetime | None = None
    last_ai_at: datetime | None = None
    last_recorded_at: datetime | None = None
    last_sampling_error: str | None = None
    consecutive_sampling_failures: int = 0
    last_sampling_error_at: datetime | None = None
    last_successful_sample_at: datetime | None = None
    last_sampling_recovered_at: datetime | None = None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _ffprobe_for(ffmpeg_path: str) -> str:
    """Derive the ffprobe sibling for a configured ffmpeg binary."""
    path = Path(str(ffmpeg_path))
    name = path.name
    if name.startswith("ffmpeg"):
        return str(path.with_name(name.replace("ffmpeg", "ffprobe", 1)))
    return "ffprobe"


def _probe_duration(path: Path, *, ffmpeg_path: str = "ffmpeg") -> float | None:
    """Return the media duration in seconds, or ``None`` when it cannot be read."""
    try:
        completed = subprocess.run(
            [
                _ffprobe_for(ffmpeg_path),
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    raw = completed.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            parsed = json.loads(raw)
            duration = float(parsed["format"]["duration"])
        else:
            duration = float(raw)
    except (KeyError, TypeError, ValueError):
        return None
    return duration if duration > 0 else None


def _format_age_seconds(seconds: float) -> str:
    """Render a non-negative age as seconds, minutes, hours, or days."""
    value = max(0.0, float(seconds))
    if value < _AGE_MAX_SECONDS:
        return f"{int(value)}s"
    minutes = value / _SECONDS_PER_MINUTE
    if minutes < _AGE_MAX_MINUTES:
        return f"{int(minutes)}m"
    hours = minutes / _MINUTES_PER_HOUR
    if hours < _AGE_MAX_HOURS:
        return f"{hours:.1f}h"
    return f"{int(hours / _HOURS_PER_DAY)}d"


def _sampling_health(metrics: _LocalDetectionMetrics) -> tuple[str, str]:
    """Derive an actionable sampling status from the recorded metrics."""
    now = datetime.now(UTC)
    streak = metrics.consecutive_sampling_failures
    if streak > 0:
        token = metrics.last_sampling_error or _SAMPLING_ERROR_FALLBACK
        error_at = metrics.last_sampling_error_at
        age = _format_age_seconds((now - error_at).total_seconds() if error_at else 0.0)
        return (
            _SAMPLING_STATUS_FAILING,
            f"{streak} consecutive capture error(s); last {token} {age} ago; retrying with backoff",
        )
    last_success = metrics.last_successful_sample_at
    if last_success is not None:
        age = _format_age_seconds((now - last_success).total_seconds())
        if metrics.last_sampling_recovered_at is not None:
            token = metrics.last_sampling_error or _SAMPLING_ERROR_FALLBACK
            return (
                _SAMPLING_STATUS_OK,
                f"sampling healthy; last frame {age} ago; recovered from {token}",
            )
        return _SAMPLING_STATUS_OK, f"sampling healthy; last frame {age} ago"
    return _SAMPLING_STATUS_UNKNOWN, _SAMPLING_UNKNOWN_DETAIL


_PathBase = type(Path())


class _AwaitablePath(_PathBase):  # type: ignore[misc, valid-type]
    """A ``Path`` that can also be awaited, so sync and async callers agree."""

    def __await__(self) -> Any:
        async def _coro() -> _AwaitablePath:
            return self

        return _coro().__await__()


class FrameRing:
    """Bounded rolling deque of JPEG frames (age + count + byte bounded)."""

    def __init__(self, max_seconds: float, max_frames: int, max_bytes: int) -> None:
        self.max_seconds = max(0.0, float(max_seconds))
        self.max_frames = max(1, int(max_frames))
        self.max_bytes = max(1, int(max_bytes))
        self._samples: deque[FrameSample] = deque()
        self._bytes = 0
        self.dropped_age = 0
        self.dropped_pressure = 0

    def push(
        self,
        data: bytes,
        *,
        at: datetime | None = None,
        mono: float | None = None,
    ) -> FrameSample:
        """Append a frame and evict the oldest samples that violate the bounds."""
        moment = _utc(at) if isinstance(at, datetime) else datetime.now(UTC)
        sample = FrameSample(
            at=moment,
            mono=float(mono) if mono is not None else time.monotonic(),
            data=bytes(data),
        )
        self._samples.append(sample)
        self._bytes += len(sample.data)

        newest = self._samples[-1].at
        while len(self._samples) > 1:
            oldest = self._samples[0]
            if (newest - oldest.at).total_seconds() <= self.max_seconds:
                break
            self._evict(oldest, pressure=False)
        while len(self._samples) > self.max_frames:
            self._evict(self._samples[0], pressure=True)
        while self._bytes > self.max_bytes and len(self._samples) > 1:
            self._evict(self._samples[0], pressure=True)
        return sample

    def _evict(self, sample: FrameSample, *, pressure: bool) -> None:
        with contextlib.suppress(ValueError):
            self._samples.remove(sample)
        self._bytes = max(0, self._bytes - len(sample.data))
        if pressure:
            self.dropped_pressure += 1
        else:
            self.dropped_age += 1

    def latest(self) -> FrameSample | None:
        """Return the newest buffered sample."""
        return self._samples[-1] if self._samples else None

    def between(self, start: datetime, end: datetime) -> list[FrameSample]:
        """Return samples with ``start <= at <= end`` in buffer order."""
        lower = _utc(start)
        upper = _utc(end)
        return [sample for sample in self._samples if lower <= sample.at <= upper]

    def bounds(self) -> tuple[datetime, datetime] | None:
        """Return the earliest and latest buffered sample times."""
        if not self._samples:
            return None
        return self._samples[0].at, self._samples[-1].at

    def stats(self) -> dict[str, Any]:
        """Describe occupancy and pressure for status/health reporting."""
        latest = self.latest()
        oldest = self._samples[0] if self._samples else None
        seconds = 0.0
        if latest is not None and oldest is not None:
            seconds = max(0.0, (latest.at - oldest.at).total_seconds())
        latest_age: float | None = None
        if latest is not None:
            latest_age = max(0.0, (datetime.now(UTC) - latest.at).total_seconds())
        return {
            "frames": len(self._samples),
            "bytes": self._bytes,
            "max_seconds": self.max_seconds,
            "max_bytes": self.max_bytes,
            "capacity_used_percent": min(100.0, (self._bytes / self.max_bytes) * 100.0),
            "seconds": seconds,
            "latest_age_seconds": latest_age,
            "dropped_age": self.dropped_age,
            "dropped_pressure": self.dropped_pressure,
            "pressure": self._bytes >= 0.9 * self.max_bytes,
        }

    def clear(self) -> None:
        """Drop every buffered frame."""
        self._samples.clear()
        self._bytes = 0


class MotionScorer:
    """Per-camera 64x64 grayscale frame-difference scorer.

    The score is the normalized mean absolute difference between consecutive
    frames for a camera, in the 0..1 range. A camera's first frame scores 0.0.
    """

    def __init__(self, thumbnail_size: tuple[int, int] = _MOTION_THUMBNAIL_SIZE) -> None:
        self.thumbnail_size = thumbnail_size
        self._previous_thumbs: dict[str, bytes] = {}

    def score(self, camera_id: str, frame: bytes) -> float | None:
        """Return a normalized 0..1 frame-difference score, or ``None`` on error."""
        try:
            with Image.open(io.BytesIO(frame)) as image:
                thumb = image.convert("L").resize(self.thumbnail_size)
                pixels = thumb.tobytes()
        except Exception as exc:  # noqa: BLE001 - a bad frame is not fatal
            logger.debug("Motion scoring failed for %s: %s", camera_id, exc)
            return None
        previous = self._previous_thumbs.get(camera_id)
        self._previous_thumbs[camera_id] = pixels
        if previous is None or len(previous) != len(pixels):
            return 0.0
        total = sum(abs(current - prior) for current, prior in zip(pixels, previous, strict=False))
        return total / (255.0 * len(pixels))

    def reset(self, camera_id: str) -> None:
        """Drop the stored previous thumbnail for one camera."""
        self._previous_thumbs.pop(camera_id, None)

    def reset_all(self) -> None:
        """Drop every stored previous thumbnail."""
        self._previous_thumbs.clear()


class ContinuousRecorderService:
    """Supervised per-camera FFmpeg continuous segment recorder."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Resolve config-like object.
        config = kwargs.get("config")
        if config is None and args and hasattr(args[0], "cameras"):
            config = args[0]
        self.config = config

        continuous_config = kwargs.get("continuous_config")
        if continuous_config is None:
            continuous_config = kwargs.get("continuous_recording_config")
        if continuous_config is None and config is not None:
            continuous_config = getattr(config, "continuous_recording", None)
        if continuous_config is None:
            continuous_config = ContinuousRecordingConfig()
        self.continuous_config = continuous_config

        transcode_config = kwargs.get("transcode_config")
        if transcode_config is None and config is not None:
            transcode_config = getattr(config, "transcode", None)
        if transcode_config is None:
            transcode_config = TranscodeConfig()
        self.transcode_config = transcode_config

        # Storage base path.
        storage_base_path = (
            kwargs.get("storage_base_path") or kwargs.get("base_path") or kwargs.get("storage_path")
        )
        if storage_base_path is None and config is not None:
            storage = getattr(config, "storage", None)
            storage_base_path = getattr(storage, "base_path", None) if storage is not None else None
        if storage_base_path is None:
            storage_base_path = "./data"
        self.storage_base_path = Path(storage_base_path)

        # Native RTSP port.
        native_rtsp_port = (
            kwargs.get("native_rtsp_port") or kwargs.get("rtsp_port") or kwargs.get("native_rtsp")
        )
        if native_rtsp_port is None and config is not None:
            go2rtc = getattr(config, "go2rtc", None)
            native_rtsp_port = (
                getattr(go2rtc, "native_rtsp_port", None) if go2rtc is not None else None
            )
        if native_rtsp_port is None:
            native_rtsp_port = 8554
        self.native_rtsp_port = int(native_rtsp_port)
        # Optional manager owning the embedded go2rtc listener. When present its
        # effective (possibly fallback) port and bind state win at build time.
        self.native_stream_manager = kwargs.get("native_stream_manager")

        # Cameras.
        cameras = kwargs.get("cameras")
        if cameras is None and config is not None:
            cameras = getattr(config, "cameras", None)
        self.cameras = list(cameras or [])

        # Process factory.
        self.process_factory = (
            kwargs.get("process_factory")
            or kwargs.get("process_factory_callable")
            or kwargs.get("factory")
        )

        self.ffmpeg_path = (
            kwargs.get("ffmpeg_path")
            or getattr(self.transcode_config, "ffmpeg_path", None)
            or "ffmpeg"
        )
        self.max_threads = int(getattr(self.transcode_config, "max_threads", 2) or 2)
        self.nice_level = int(getattr(self.transcode_config, "nice_level", 10) or 10)

        self.segment_seconds = int(
            kwargs.get("segment_seconds")
            or getattr(self.continuous_config, "segment_seconds", 60)
            or 60
        )

        # Buffer clips are encoded from frames and carry no audio. The
        # composition root injects the matching muxer; ``None`` disables muxing
        # without coupling this adapter to a sibling adapter.
        self._audio_muxer: Any = kwargs.get("audio_muxer")

        self.health_check_seconds = float(kwargs.get("health_check_seconds", 10.0))
        self.stderr_drain_timeout = max(
            0.0,
            float(kwargs.get("stderr_drain_timeout", _DEFAULT_STDERR_DRAIN_TIMEOUT_SECONDS)),
        )
        self.restart_backoff_min_seconds = float(
            self._cfg(
                "restart_backoff_min_seconds",
                DEFAULT_RESTART_BACKOFF_MIN_SECONDS,
            )
        )
        self.restart_backoff_max_seconds = float(
            self._cfg(
                "restart_backoff_max_seconds",
                max(
                    DEFAULT_RESTART_BACKOFF_MAX_SECONDS,
                    self.restart_backoff_min_seconds,
                ),
            )
        )
        self.restart_jitter_fraction = float(
            self._cfg(
                "restart_jitter_fraction",
                DEFAULT_RESTART_JITTER_FRACTION,
            )
        )
        self.restart_circuit_failure_threshold = max(
            1,
            int(self._cfg("restart_circuit_failure_threshold", 5)),
        )
        self.restart_circuit_probe_seconds = max(
            0.0,
            float(self._cfg("restart_circuit_probe_seconds", 60.0)),
        )
        self.restart_stream_recycle_threshold = max(
            1,
            int(self._cfg("restart_stream_recycle_threshold", 2)),
        )
        self.recovery_sleep: Callable[[float], Awaitable[Any] | Any] | None = kwargs.get(
            "recovery_sleep"
        )
        self.restart_random: Callable[[], float] = kwargs.get("restart_random") or random.random
        self.on_preload_change: PreloadCallback | None = kwargs.get("on_preload_change")
        self.frame_provider: Callable[[str], Awaitable[bytes] | bytes] | None = kwargs.get(
            "frame_provider"
        )
        self.snapshot_provider: Callable[[str], Awaitable[bytes] | bytes] | None = kwargs.get(
            "snapshot_provider"
        )
        self.on_local_candidate: Callable[[LocalCandidate], Awaitable[None]] | None = kwargs.get(
            "on_local_candidate"
        )
        self.camera_storage_hook: Callable[[str], dict[str, Any] | None] | None = kwargs.get(
            "camera_storage_hook"
        )
        self.pressure_provider: Callable[[], bool] | None = kwargs.get("pressure_provider")

        # Optional config path for persistence (not required here).
        self.config_path = kwargs.get("config_path")

        # Runtime state.
        self._stop_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._processes: dict[str, Any] = {}
        self._state: dict[str, dict[str, Any]] = {}
        self._healthy_ids: set[str] = set()
        self._rings: dict[str, FrameRing] = {}
        self._samplers: dict[str, asyncio.Task[None]] = {}
        self._sampler_blocked: set[str] = set()
        self._candidate_tasks: set[asyncio.Task[None]] = set()
        self._motion_gates: dict[str, MotionGate] = {}
        self._motion_gate_signatures: dict[str, tuple[float, int, float]] = {}
        self._local_metrics: dict[str, _LocalDetectionMetrics] = {}
        self._motion_scorer = MotionScorer()
        self._last_hook_segment: dict[str, str] = {}
        self._recovery: dict[str, _RecoveryState] = {}

        # Prepare state for known cameras.
        self._refresh_camera_set()

    # ------------------------------------------------------------------
    # Camera resolution / support
    # ------------------------------------------------------------------
    @staticmethod
    def _camera_id(cam: Any) -> str:
        return str(getattr(cam, "id", cam))

    @staticmethod
    def _provider_of(cam: Any) -> str:
        for attr in ("native_provider", "provider", "camera_type"):
            value = getattr(cam, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        return ""

    def _is_ring(self, cam: Any) -> bool:
        return self._provider_of(cam) == "ring"

    def _global_enabled(self) -> bool:
        return bool(getattr(self.continuous_config, "enabled", False))

    def _detection_mode(self, cam: Any) -> str:
        return resolve_detection_mode(
            getattr(cam, "detection_mode", None),
            global_local_enabled=self._local_detection_enabled(),
        )

    def _detection_enabled(self, cam: Any) -> bool:
        """Whether the local sampler/motion path runs for this camera."""
        if not getattr(cam, "enabled", True) or not self._buffer_enabled():
            return False
        return uses_local_detection(
            getattr(cam, "detection_mode", None),
            global_local_enabled=self._local_detection_enabled(),
        )

    def _buffer_eligible(self, cam: Any) -> bool:
        """Whether a camera may own a rolling frame ring and sampler."""
        if not getattr(cam, "enabled", True) or not self._buffer_enabled():
            return False
        return self._is_recorded(cam) or self._detection_enabled(cam)

    def _configured_detection_interval(self, cam: Any) -> float:
        """Return the explicitly configured interval, or ``0`` when inheriting."""
        raw = getattr(cam, "detection_interval_seconds", 0.0)
        try:
            interval = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return interval if interval > 0 else 0.0

    def _detection_interval_seconds(self, cam: Any) -> float:
        configured = self._configured_detection_interval(cam)
        if configured > 0:
            return configured
        if self._is_ring(cam):
            return _DEFAULT_RING_DETECTION_INTERVAL_SECONDS
        return 1.0 / self._buffer_fps()

    def _detection_cooldown_seconds(self, cam: Any) -> float:
        raw = getattr(cam, "detection_cooldown_seconds", None)
        if raw is not None:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                pass
        return float(self._cfg("candidate_cooldown_seconds", _DEFAULT_CANDIDATE_COOLDOWN_SECONDS))

    def _detection_min_frames(self, cam: Any) -> int:
        if self._is_ring(cam):
            return 1
        return max(1, int(self._cfg("motion_min_frames", 2)))

    def _detection_threshold(self, cam: Any) -> float:
        sensitivity = getattr(cam, "sensitivity", _DEFAULT_CAMERA_SENSITIVITY)
        base = float(self._cfg("motion_threshold", 0.015))
        return motion_threshold_for_sensitivity(sensitivity, base)

    def _detection_clip_seconds(self, cam: Any) -> float:
        raw = getattr(cam, "detection_clip_seconds", None)
        if raw is not None:
            try:
                value = float(raw)
                if value > 0:
                    return value
            except (TypeError, ValueError):
                pass
        try:
            return float(getattr(cam, "record_duration", 10.0) or 10.0)
        except (TypeError, ValueError):
            return 10.0

    def _gate_for(self, cam: Any) -> MotionGate:
        cid = self._camera_id(cam)
        signature = (
            self._detection_threshold(cam),
            self._detection_min_frames(cam),
            self._detection_cooldown_seconds(cam),
        )
        if self._motion_gate_signatures.get(cid) != signature:
            self._motion_gates[cid] = MotionGate(
                threshold=signature[0],
                min_frames=signature[1],
                cooldown_seconds=signature[2],
            )
            self._motion_gate_signatures[cid] = signature
        return self._motion_gates[cid]

    def _effective_enabled(self, cam: Any) -> bool:
        if not getattr(cam, "enabled", True):
            return False
        per = getattr(cam, "continuous_recording", None)
        if per is None:
            # Do not inherit global True for Ring cameras.
            if self._is_ring(cam):
                return False
            return self._global_enabled()
        return bool(per)

    def _support_state(self, cam: Any) -> tuple[bool, str | None]:
        if not self._effective_enabled(cam):
            return (False, None)
        if self._is_ring(cam):
            return (False, RING_CONTINUOUS_UNSUPPORTED_REASON)
        return (True, None)

    def is_supported(self, cam: Any) -> bool:
        return self._support_state(cam)[0]

    def unsupported_reason(self, cam: Any) -> str | None:
        return self._support_state(cam)[1]

    def _is_recorded(self, cam: Any) -> bool:
        """Whether camera is eligible for supervision (effective enabled + supported)."""
        return self._effective_enabled(cam) and self.is_supported(cam)

    def resolve_recorded(self, cam: Any) -> bool:
        return self._is_recorded(cam)

    def _recorded_cameras(self) -> list[Any]:
        return [c for c in self.cameras if self._is_recorded(c)]

    def _reportable_cameras(self) -> list[Any]:
        # Report cameras that are effectively enabled for recording or explicitly configured.
        # Disabled inherited cameras are omitted (opted-out omission behavior).
        result: list[Any] = []
        for cam in self.cameras:
            per = getattr(cam, "continuous_recording", None)
            if self._effective_enabled(cam) or per is not None or self._detection_enabled(cam):
                result.append(cam)
        return result

    def _camera_by_id(self, camera_id: str) -> Any | None:
        for cam in self.cameras:
            if self._camera_id(cam) == camera_id:
                return cam
        return None

    def _refresh_camera_set(self) -> None:
        # Ensure state exists for reportable cameras; never expose template paths.
        for cam in self._reportable_cameras():
            cid = self._camera_id(cam)
            if cid not in self._state:
                supported, reason = self._support_state(cam)
                enabled = self._effective_enabled(cam)
                self._state[cid] = self._new_state(
                    cid,
                    enabled=enabled,
                    supported=supported,
                    unsupported_reason=reason,
                )
            else:
                # keep enabled/supported metadata fresh
                supported, reason = self._support_state(cam)
                st = self._state[cid]
                st["enabled"] = self._effective_enabled(cam)
                st["supported"] = supported
                st["unsupported_reason"] = reason
                if not supported and st.get("state") not in {"stopped"}:
                    st["state"] = (
                        "unsupported" if st["enabled"] or self._is_ring(cam) else "disabled"
                    )
                    st["running"] = False
                    st["healthy"] = False
            if self._detection_enabled(cam) and not self._is_recorded(cam):
                st = self._state[cid]
                st["state"] = "detection"
                st["running"] = False
                st["healthy"] = False

    def _new_state(
        self,
        camera_id: str,
        *,
        enabled: bool,
        supported: bool,
        unsupported_reason: str | None,
    ) -> dict[str, Any]:
        if not enabled and not self._is_ring_id(camera_id):
            state = "disabled"
        elif not supported:
            state = "unsupported" if (enabled or self._is_ring_id(camera_id)) else "disabled"
        else:
            state = "starting"
        return {
            "camera_id": camera_id,
            "enabled": enabled,
            "supported": supported,
            "unsupported_reason": unsupported_reason,
            "state": state,
            "running": False,
            "healthy": False,
            "last_segment": None,
            "last_segment_path": None,
            "last_segment_bytes": None,
            "last_segment_at": None,
            "segments_written": 0,
            "bytes_written": 0,
            "last_error": unsupported_reason if (enabled and not supported) else None,
            "failure_reason": None,
            "restart_count": 0,
            "backoff_seconds": 0.0,
            "next_retry_at": None,
            "last_recovery_at": None,
            "circuit_state": "closed",
            "over_quota": False,
            "storage": None,
            "storage_reason": None,
            "storage_checked_at": None,
        }

    def _is_ring_id(self, camera_id: str) -> bool:
        cam = self._camera_by_id(camera_id)
        return bool(cam is not None and self._is_ring(cam))

    # ------------------------------------------------------------------
    # Recovery state / backoff / stream recovery helpers
    # ------------------------------------------------------------------
    def _recovery_for(self, camera_id: str) -> _RecoveryState:
        cid = str(camera_id)
        recovery = self._recovery.get(cid)
        if recovery is None:
            recovery = _RecoveryState()
            self._recovery[cid] = recovery
        return recovery

    def _sync_recovery_state(
        self,
        camera_id: str,
        recovery: _RecoveryState | None = None,
    ) -> None:
        cid = str(camera_id)
        rec = recovery if recovery is not None else self._recovery_for(cid)
        state = self._state.setdefault(
            cid,
            self._new_state(cid, enabled=False, supported=False, unsupported_reason=None),
        )
        state["restart_count"] = int(rec.restart_count)
        state["backoff_seconds"] = float(rec.backoff_seconds)
        state["next_retry_at"] = (
            rec.next_retry_at.isoformat() if rec.next_retry_at is not None else None
        )
        state["last_recovery_at"] = (
            rec.last_recovery_at.isoformat() if rec.last_recovery_at is not None else None
        )
        state["circuit_state"] = rec.circuit_state

    def _clear_pending_retry(self, camera_id: str) -> None:
        cid = str(camera_id)
        recovery = self._recovery.get(cid)
        if recovery is not None:
            recovery.next_retry_at = None
            recovery.backoff_seconds = 0.0
            self._sync_recovery_state(cid, recovery)
            return
        state = self._state.get(cid)
        if state is not None:
            state["next_retry_at"] = None
            state["backoff_seconds"] = 0.0

    async def _sleep_for_recovery(self, delay: float) -> None:
        try:
            value = float(delay)
        except (TypeError, ValueError):
            value = 0.0
        if not math.isfinite(value) or value < 0.0:
            value = 0.0
        max_bound = max(
            self.restart_backoff_max_seconds,
            self.restart_circuit_probe_seconds,
        )
        if max_bound > 0.0:
            value = min(value, max_bound)
        sleeper = self.recovery_sleep
        if sleeper is not None:
            result = sleeper(value)
            if inspect.isawaitable(result):
                await result
            return
        await asyncio.sleep(value)

    def _schedule_recovery_failure(
        self,
        camera_id: str,
        cam: Any,
        recovery: _RecoveryState,
    ) -> None:
        recovery.consecutive_failures += 1
        now = datetime.now(UTC)
        if recovery.consecutive_failures >= self.restart_circuit_failure_threshold:
            probe_seconds = self.restart_circuit_probe_seconds
            recovery.circuit_state = "open"
            recovery.backoff_seconds = probe_seconds
            recovery.next_retry_at = now + timedelta(seconds=probe_seconds)
        else:
            delay = compute_restart_backoff(
                recovery.consecutive_failures,
                min_seconds=self.restart_backoff_min_seconds,
                max_seconds=self.restart_backoff_max_seconds,
                jitter_fraction=self.restart_jitter_fraction,
                sample=self.restart_random(),
            )
            recovery.circuit_state = "closed"
            recovery.backoff_seconds = delay
            recovery.next_retry_at = now + timedelta(seconds=delay)
        self._sync_recovery_state(camera_id, recovery)

    async def _probe_stream_ready(self, cam: Any) -> bool:
        manager = self.native_stream_manager
        if manager is None:
            return True
        cid = self._camera_id(cam)
        probe = getattr(manager, "probe_stream", None)
        if callable(probe):
            try:
                result = probe(cid)
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - probe failures keep the circuit open
                return False
        recycle = getattr(manager, "recycle_stream", None)
        if callable(recycle):
            try:
                result = recycle(cid)
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - probe failures keep the circuit open
                return False
        return True

    async def _recycle_stream_registration(self, cam: Any) -> bool:
        manager = self.native_stream_manager
        if manager is None:
            return False
        cid = self._camera_id(cam)
        recycle = getattr(manager, "recycle_stream", None)
        if callable(recycle):
            try:
                result = recycle(cid)
                if inspect.isawaitable(result):
                    result = await result
                return bool(result)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retry continues after best-effort recycle
                return False
        ensure = getattr(manager, "ensure_stream", None)
        if callable(ensure):
            try:
                result = ensure(cid, force=True)
                if inspect.isawaitable(result):
                    result = await result
                return True
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - retry continues after best-effort recycle
                return False
        return False

    def _probe_wait_seconds(self, recovery: _RecoveryState) -> float:
        probe_seconds = self.restart_circuit_probe_seconds
        if recovery.next_retry_at is not None:
            remaining = (recovery.next_retry_at - datetime.now(UTC)).total_seconds()
            return max(0.0, remaining)
        if recovery.backoff_seconds > 0.0:
            return recovery.backoff_seconds
        return probe_seconds

    # ------------------------------------------------------------------
    # Segment paths / stats
    # ------------------------------------------------------------------
    def _segment_dir(self, camera_id: str) -> Path:
        return self.storage_base_path / "continuous" / str(camera_id)

    def _segment_path(self, camera_id: str) -> Path:
        # Template path used only for ffmpeg output target (never exposed as status).
        # Flat layout keeps ffmpeg 5.1.9 (bookworm) compatible: no -strftime_mkdir.
        return self._segment_dir(camera_id) / "%Y-%m-%d_%H-%M-%S.mp4"

    def _find_latest_segment(self, camera_id: str) -> Path | None:
        root = self._segment_dir(camera_id)
        if not root.exists():
            return None
        try:
            segments = [p for p in root.rglob("*.mp4") if p.is_file()]
        except OSError:
            return None
        if not segments:
            return None
        try:
            return max(segments, key=lambda p: p.stat().st_mtime)
        except OSError:
            return None

    def _segment_signature(self, camera_id: str) -> tuple[str, int, int] | None:
        latest = self._find_latest_segment(camera_id)
        if latest is None:
            return None
        try:
            stat = latest.stat()
        except OSError:
            return None
        return (str(latest), int(stat.st_mtime_ns), int(stat.st_size))

    def _is_fresh_segment(
        self,
        current: tuple[str, int, int] | None,
        baseline: tuple[str, int, int] | None,
    ) -> bool:
        if current is None:
            return False
        if baseline is None:
            return True
        path, mtime_ns, size = current
        baseline_path, baseline_mtime_ns, baseline_size = baseline
        if path != baseline_path:
            return True
        if mtime_ns > baseline_mtime_ns:
            return True
        return size > baseline_size

    def _refresh_segment_stats(self, camera_id: str) -> None:
        state = self._state.setdefault(
            camera_id,
            self._new_state(camera_id, enabled=False, supported=False, unsupported_reason=None),
        )
        root = self._segment_dir(camera_id)
        segments: list[Path] = []
        if root.exists():
            try:
                segments = [p for p in root.rglob("*.mp4") if p.is_file()]
            except OSError:
                segments = []
        latest: Path | None = None
        if segments:
            try:
                latest = max(segments, key=lambda p: p.stat().st_mtime)
            except OSError:
                latest = None
        if latest is None:
            # Never fabricate a template path.
            state["last_segment"] = None
            state["last_segment_path"] = None
            state["last_segment_bytes"] = None
            state["last_segment_at"] = None
            state["segments_written"] = 0
            state["bytes_written"] = 0
            return

        total_bytes = 0
        for seg in segments:
            try:
                total_bytes += seg.stat().st_size
            except OSError:
                continue
        try:
            st = latest.stat()
            last_bytes: int | None = int(st.st_size)
            last_at: str | None = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
        except OSError:
            last_bytes = None
            last_at = None

        latest_str = str(latest)
        state["last_segment_path"] = latest_str
        state["last_segment"] = latest_str  # backward-compat alias, real path only
        state["last_segment_bytes"] = last_bytes
        state["last_segment_at"] = last_at
        state["segments_written"] = len(segments)
        state["bytes_written"] = total_bytes
        self._invoke_storage_hook(camera_id, latest_str, state)

    def _invoke_storage_hook(self, camera_id: str, latest_path: str, state: dict[str, Any]) -> None:
        """Run the quota hook once when a new segment rolls for a camera."""
        if self.camera_storage_hook is None:
            return
        if self._last_hook_segment.get(camera_id) == latest_path:
            return
        self._last_hook_segment[camera_id] = latest_path
        try:
            result = self.camera_storage_hook(camera_id)
        except Exception as exc:  # noqa: BLE001 - quota telemetry is best effort
            logger.warning("Camera storage hook failed for %s: %s", camera_id, exc)
            return
        if not isinstance(result, dict):
            return
        state["over_quota"] = bool(result.get("over_quota", False))
        state["storage"] = result
        state["storage_reason"] = result.get("reason")
        state["storage_checked_at"] = result.get("checked_at")

    # ------------------------------------------------------------------
    # Rolling frame buffer
    # ------------------------------------------------------------------
    def _cfg(self, name: str, default: Any) -> Any:
        value = getattr(self.continuous_config, name, None)
        return default if value is None else value

    def _buffer_enabled(self) -> bool:
        return bool(self._cfg("buffer_enabled", True))

    def _buffer_fps(self) -> float:
        return max(0.5, float(self._cfg("buffer_fps", 2.0)))

    def _window_policy(self) -> WindowPolicy:
        return WindowPolicy(
            pre_seconds=float(self._cfg("window_pre_seconds", 5.0)),
            post_seconds=float(self._cfg("window_post_seconds", 5.0)),
            max_side_seconds=float(self._cfg("window_max_side_seconds", 30.0)),
            step_seconds=float(self._cfg("window_step_seconds", 5.0)),
            quiet_seconds=float(self._cfg("window_quiet_seconds", 5.0)),
        )

    def _dedupe_window_seconds(self) -> float:
        return float(self._cfg("dedupe_window_seconds", 60.0))

    def _local_detection_enabled(self) -> bool:
        return bool(self._cfg("local_detection_enabled", False))

    def _ring_for(self, camera_id: str) -> FrameRing | None:
        """Return the camera's frame ring only when the camera is buffer-eligible."""
        cam = self._camera_by_id(str(camera_id))
        if cam is None or not self._buffer_eligible(cam):
            return None
        return self._rings.get(str(camera_id))

    def has_buffer(self, camera_id: str) -> bool:
        """Whether the camera currently owns a rolling frame buffer."""
        return self._ring_for(str(camera_id)) is not None

    def _ensure_ring(self, camera_id: str) -> FrameRing:
        ring = self._rings.get(camera_id)
        if ring is None:
            seconds = max(35, int(self._cfg("buffer_seconds", 45)))
            fps = self._buffer_fps()
            max_frames = max(2, int(seconds * fps * 2))
            ring = FrameRing(
                seconds,
                max_frames,
                int(self._cfg("buffer_max_bytes", 48 * 1024 * 1024)),
            )
            self._rings[camera_id] = ring
        return ring

    def _metrics_for(self, camera_id: str) -> _LocalDetectionMetrics:
        return self._local_metrics.setdefault(camera_id, _LocalDetectionMetrics())

    def ingest_frame(self, camera_id: str, frame: bytes, *, at: datetime | None = None) -> bool:
        """Push one frame into the camera's rolling buffer (synchronous)."""
        cid = str(camera_id)
        cam = self._camera_by_id(cid)
        if cam is None or not self._buffer_eligible(cam):
            return False
        if not frame:
            return False
        if self._is_ring(cam) and not self._detection_enabled(cam):
            return False
        ring = self._ensure_ring(cid)
        moment = _utc(at) if isinstance(at, datetime) else datetime.now(UTC)
        try:
            ring.push(frame, at=moment)
        except Exception as exc:  # noqa: BLE001 - buffering is best effort
            logger.debug("Frame buffer push failed for %s: %s", cid, exc)
            return False

        if not self._detection_enabled(cam) or self.on_local_candidate is None:
            return True
        score = self._motion_score(cid, frame)
        if score is None:
            return True
        gate = self._gate_for(cam)
        if not gate.observe(cid, score, moment):
            return True
        metrics = self._metrics_for(cid)
        metrics.candidates += 1
        metrics.last_candidate_at = moment
        metrics.last_motion_at = moment
        clip_seconds = self._detection_clip_seconds(cam)
        candidate = LocalCandidate(
            camera_id=cid,
            candidate_id=str(
                uuid5(
                    NAMESPACE_URL,
                    f"local:{cid}:{moment.isoformat()}:{metrics.candidates}",
                )
            ),
            at=moment,
            frame=bytes(frame),
            motion_score=score,
            provider=self._provider_of(cam),
            clip_seconds=clip_seconds,
        )
        if len(self._candidate_tasks) >= _MAX_CANDIDATE_TASKS:
            metrics.dropped_busy += 1
            return True
        try:
            task = asyncio.create_task(self._deliver_candidate(candidate))
        except RuntimeError:
            metrics.dropped_busy += 1
            return True
        self._candidate_tasks.add(task)
        task.add_done_callback(self._candidate_tasks.discard)
        return True

    def _motion_score(self, camera_id: str, frame: bytes) -> float | None:
        """Return a normalized 0..1 frame-difference score, or ``None`` on error."""
        return self._motion_scorer.score(str(camera_id), frame)

    async def _deliver_candidate(self, candidate: LocalCandidate) -> None:
        callback = self.on_local_candidate
        if callback is None:
            return
        try:
            await callback(candidate)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - delivery must not break the sampler
            logger.warning("Local candidate delivery failed for %s: %s", candidate.camera_id, exc)

    def _note_sampling_error(self, camera_id: str, token: str) -> None:
        """Count a failed sample and retain only a safe token/class name."""
        metrics = self._metrics_for(camera_id)
        metrics.sampling_errors += 1
        metrics.consecutive_sampling_failures += 1
        metrics.last_sampling_error = token
        metrics.last_sampling_error_at = datetime.now(UTC)

    def _note_sampling_success(self, camera_id: str) -> int:
        """Record a successful sample and return the failure streak it broke."""
        metrics = self._metrics_for(camera_id)
        streak = metrics.consecutive_sampling_failures
        now = datetime.now(UTC)
        if streak > 0:
            metrics.last_sampling_recovered_at = now
        metrics.consecutive_sampling_failures = 0
        metrics.last_successful_sample_at = now
        return streak

    def _sampling_gate(self, camera_id: str, cam: Any) -> tuple[str | None, float]:
        """Return ``(block_reason, sleep_seconds)`` when sampling must pause."""
        if self._is_ring(cam):
            return (None, 0.0)
        if self._is_recorded(cam):
            state = self._state.get(str(camera_id), {})
            if state.get("state") != "recording" or state.get("healthy") is False:
                return ("recorder_unhealthy", _SAMPLER_GATE_SLEEP_SECONDS)
        manager = self.native_stream_manager
        retry_after = getattr(manager, "retry_after", None)
        if callable(retry_after):
            try:
                remaining = float(retry_after(camera_id) or 0.0)
            except Exception:  # noqa: BLE001 - gate must fail open
                remaining = 0.0
            if remaining > 0:
                return ("stream_backoff", _SAMPLER_GATE_SLEEP_SECONDS)
        return (None, 0.0)

    async def _sample_loop(self, camera_id: str) -> None:
        """Sample frames from the camera's provider into its ring."""
        cam = self._camera_by_id(camera_id)
        if cam is None:
            return
        ring_mode = self._is_ring(cam)
        provider = self.snapshot_provider if ring_mode else self.frame_provider
        if provider is None:
            return
        base_interval = 1.0 / self._buffer_fps()
        interval = self._detection_interval_seconds(cam)
        configured_interval = self._configured_detection_interval(cam)
        failures = 0
        while not self._stop_event.is_set():
            ring = self._rings.get(camera_id)
            if ring is None:
                return
            started = time.monotonic()
            if ring_mode:
                sleep_after = interval
            else:
                pressure = bool(ring.stats()["pressure"])
                if not pressure and self.pressure_provider is not None:
                    with contextlib.suppress(Exception):
                        pressure = bool(self.pressure_provider())
                if configured_interval > 0:
                    # A detection-only stream camera honours its configured
                    # cadence; pressure may only slow the sampler further.
                    sleep_after = interval * 2.0 if pressure else interval
                else:
                    sleep_after = sampling_interval(base_interval, pressure=pressure)
            if failures:
                sleep_after = min(sleep_after * 2 ** min(failures, 4), 30.0)
            blocked_reason, gate_delay = self._sampling_gate(camera_id, cam)
            if blocked_reason is not None:
                if camera_id not in self._sampler_blocked:
                    self._sampler_blocked.add(camera_id)
                    logger.debug("Frame sampling paused for %s: %s", camera_id, blocked_reason)
                try:
                    await asyncio.sleep(gate_delay)
                except asyncio.CancelledError:
                    raise
                continue
            if camera_id in self._sampler_blocked:
                self._sampler_blocked.discard(camera_id)
                logger.debug("Frame sampling resumed for %s", camera_id)
            try:
                result = provider(camera_id)
                frame = await result if inspect.isawaitable(result) else result
                if frame:
                    self.ingest_frame(camera_id, bytes(frame))
                    streak = self._note_sampling_success(camera_id)
                    if streak:
                        logger.info(
                            "Frame sampling recovered for %s after %d consecutive failure(s)",
                            camera_id,
                            streak,
                        )
                    failures = 0
                else:
                    failures += 1
                    self._note_sampling_error(camera_id, "empty_frame")
                    if failures == 1:
                        logger.warning(
                            "Frame sampling failed for %s: %s; retrying with backoff",
                            camera_id,
                            "empty_frame",
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - sampling is best effort
                failures += 1
                token = type(exc).__name__
                self._note_sampling_error(camera_id, token)
                if failures == 1:
                    logger.warning(
                        "Frame sampling failed for %s: %s; retrying with backoff",
                        camera_id,
                        token,
                    )
                logger.debug("Frame sampling failed for %s: %s", camera_id, redact_error(exc))
            if ring_mode:
                # Start-to-start cadence: the ~5.8 s Ring snapshot latency is
                # part of the interval rather than added on top of it.
                elapsed = time.monotonic() - started
                delay = max(0.0, sleep_after - elapsed)
            else:
                delay = sleep_after
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise

    def _start_sampler(self, camera_id: str) -> None:
        if not self._buffer_enabled():
            return
        cam = self._camera_by_id(camera_id)
        if cam is None or not self._buffer_eligible(cam):
            return
        provider = self.snapshot_provider if self._is_ring(cam) else self.frame_provider
        if provider is None:
            return
        self._ensure_ring(camera_id)
        existing = self._samplers.get(camera_id)
        if existing is not None and not existing.done():
            return
        self._samplers[camera_id] = asyncio.create_task(self._sample_loop(camera_id))

    async def _stop_sampler(self, camera_id: str) -> None:
        self._sampler_blocked.discard(str(camera_id))
        task = self._samplers.pop(camera_id, None)
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    def buffer_stats(self, camera_id: str) -> dict[str, Any]:
        """Return buffer occupancy for one camera (empty when unbuffered)."""
        ring = self._rings.get(str(camera_id))
        if ring is None:
            return {
                "frames": 0,
                "bytes": 0,
                "max_seconds": float(self._cfg("buffer_seconds", 45)),
                "max_bytes": int(self._cfg("buffer_max_bytes", 48 * 1024 * 1024)),
                "capacity_used_percent": 0.0,
                "seconds": 0.0,
                "latest_age_seconds": None,
                "dropped_age": 0,
                "dropped_pressure": 0,
                "pressure": False,
            }
        return ring.stats()

    def window_policy(self) -> WindowPolicy:
        """Return the configured relative pre/post window policy."""
        return self._window_policy()

    def effective_window_policy(self, duration: float | None = None) -> WindowPolicy:
        """Return the policy a requested clip duration actually encodes.

        A non-default duration keeps the same total span: the base pre/post
        values are clamped to ``span / 2`` on the pre side and the remainder is
        assigned to the post side.
        """
        base_policy = self._window_policy()
        if duration is None or float(duration) <= 0:
            return base_policy
        span = float(duration)
        pre = min(base_policy.pre_seconds, span / 2.0)
        return WindowPolicy(
            pre_seconds=pre,
            post_seconds=span - pre,
            max_side_seconds=base_policy.max_side_seconds,
            step_seconds=base_policy.step_seconds,
            quiet_seconds=base_policy.quiet_seconds,
        )

    def window_bounds(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Sequence[datetime] = (),
    ) -> TimeWindow:
        """Resolve the absolute window around ``anchor`` for a camera."""
        return resolve_window(anchor, activity, self._window_policy())

    def window_samples(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Sequence[datetime] = (),
        max_samples: int | None = None,
    ) -> list[FrameSample]:
        """Return evenly-spaced timestamped buffered frames across the window."""
        cid = str(camera_id)
        if not isinstance(anchor, datetime):
            return []
        window = self.window_bounds(cid, _utc(anchor), activity=activity)
        ring = self._ring_for(cid)
        if ring is None:
            ring = self._rings.get(cid)
        if ring is None:
            return []
        samples = ring.between(window.start, window.end)
        count = (
            int(max_samples)
            if max_samples is not None
            else int(self._cfg("window_max_samples", 12))
        )
        return evenly_spaced(samples, count)

    def window_frames(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        activity: Sequence[datetime] = (),
        max_samples: int | None = None,
    ) -> list[bytes]:
        """Return evenly-spaced buffered frames across the resolved window."""
        return [
            sample.data
            for sample in self.window_samples(
                camera_id, anchor, activity=activity, max_samples=max_samples
            )
        ]

    def latest_frame(self, camera_id: str) -> bytes | None:
        """Return the newest fresh buffered frame, else ``None``."""
        ring = self._rings.get(str(camera_id))
        if ring is None:
            return None
        latest = ring.latest()
        if latest is None:
            return None
        staleness = float(self._cfg("buffer_max_staleness_seconds", 5.0))
        if (datetime.now(UTC) - latest.at).total_seconds() > staleness:
            return None
        return latest.data

    def note_candidate_suppressed(self, camera_id: str, reason: str | None = None) -> None:
        """Count a local candidate that was suppressed by provider dedupe."""
        metrics = self._metrics_for(str(camera_id))
        metrics.deduped += 1
        metrics.last_suppressed_reason = reason

    def note_candidate_ai(self, camera_id: str, *, classified: bool) -> None:
        """Record that AI ran on a local candidate and whether it classified it."""
        metrics = self._metrics_for(str(camera_id))
        metrics.ai_runs += 1
        if classified:
            metrics.ai_classified += 1
        metrics.last_ai_at = datetime.now(UTC)

    def note_candidate_ai_skipped(self, camera_id: str) -> None:
        """Record that a local candidate bypassed AI because the camera disabled it."""
        metrics = self._metrics_for(str(camera_id))
        metrics.ai_skipped += 1
        metrics.last_ai_at = datetime.now(UTC)

    def note_candidate_recorded(self, camera_id: str) -> None:
        """Record that a local candidate's clip was persisted."""
        metrics = self._metrics_for(str(camera_id))
        metrics.recorded += 1
        metrics.last_recorded_at = datetime.now(UTC)

    def _local_detection_stats(self, camera_id: str) -> dict[str, Any]:
        metrics = self._metrics_for(str(camera_id))
        cam = self._camera_by_id(str(camera_id))
        enabled = bool(cam is not None and self._detection_enabled(cam))
        sampler = self._samplers.get(str(camera_id))
        running = bool(sampler is not None and not sampler.done())
        threshold = self._detection_threshold(cam) if cam is not None else None
        min_frames = self._detection_min_frames(cam) if cam is not None else None
        cooldown = self._detection_cooldown_seconds(cam) if cam is not None else None
        interval = self._detection_interval_seconds(cam) if cam is not None else None
        sampling_status, sampling_status_detail = _sampling_health(metrics)
        return {
            "enabled": enabled,
            "mode": self._detection_mode(cam) if cam is not None else "cloud",
            "running": running,
            "sampling_interval_seconds": interval,
            "threshold": threshold,
            "min_frames": min_frames,
            "cooldown_seconds": cooldown,
            "candidates": metrics.candidates,
            "deduped": metrics.deduped,
            "dropped_busy": metrics.dropped_busy,
            "sampling_errors": metrics.sampling_errors,
            "consecutive_sampling_failures": metrics.consecutive_sampling_failures,
            "ai_runs": metrics.ai_runs,
            "ai_classified": metrics.ai_classified,
            "ai_skipped": metrics.ai_skipped,
            "recorded": metrics.recorded,
            "last_candidate_at": metrics.last_candidate_at.isoformat()
            if metrics.last_candidate_at is not None
            else None,
            "last_motion_at": metrics.last_motion_at.isoformat()
            if metrics.last_motion_at is not None
            else None,
            "last_ai_at": metrics.last_ai_at.isoformat()
            if metrics.last_ai_at is not None
            else None,
            "last_recorded_at": metrics.last_recorded_at.isoformat()
            if metrics.last_recorded_at is not None
            else None,
            "last_sampling_error": metrics.last_sampling_error,
            "last_sampling_error_at": metrics.last_sampling_error_at.isoformat()
            if metrics.last_sampling_error_at is not None
            else None,
            "last_successful_sample_at": metrics.last_successful_sample_at.isoformat()
            if metrics.last_successful_sample_at is not None
            else None,
            "last_sampling_recovered_at": metrics.last_sampling_recovered_at.isoformat()
            if metrics.last_sampling_recovered_at is not None
            else None,
            "sampling_status": sampling_status,
            "sampling_status_detail": sampling_status_detail,
            "last_suppressed_reason": metrics.last_suppressed_reason,
        }

    # ------------------------------------------------------------------
    # Buffered clip encoding
    # ------------------------------------------------------------------
    def build_frame_clip_command(self, fps: float, output: Path) -> list[str]:
        """Build the FFmpeg command that encodes piped MJPEG frames to H.264 MP4."""
        # Keep sub-1 fps rates: sparse cameras (e.g. Wyze at ~0.5 fps) rely on
        # ``frames / fps`` duration, and a 1 fps floor would shorten the clip.
        rate = max(0.1, float(fps))
        return [
            str(self.ffmpeg_path),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-framerate",
            f"{rate:g}",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-y",
            str(output),
        ]

    def _mux_buffer_audio(
        self, output: Path, window: TimeWindow, camera_id: str
    ) -> tuple[str | None, str | None, float | None]:
        """Attach segment audio to one frame-encoded clip, never failing the clip."""
        if not resolve_record_audio(camera_id, self.config):
            return "audio_disabled", "record_audio_disabled", None
        muxer = getattr(self, "_audio_muxer", None)
        if muxer is None:
            return "audio_unavailable", "buffer_audio_unavailable", None
        try:
            segments = muxer.find_segments(self.storage_base_path, camera_id, window)
            result = muxer.mux(output, window, segments)
        except Exception as exc:  # noqa: BLE001 - audio is additive
            logger.debug("Buffer audio mux failed for %s: %s", camera_id, exc)
            return "audio_unavailable", "buffer_audio_unavailable", None
        if bool(getattr(result, "ok", False)):
            duration = getattr(result, "duration_seconds", None)
            if bool(getattr(result, "partial", False)):
                return (
                    "audio_partial",
                    getattr(result, "reason", None) or "audio_shorter_than_window",
                    duration,
                )
            return "audio_present", None, duration
        return (
            "audio_unavailable",
            getattr(result, "reason", None) or "buffer_audio_unavailable",
            None,
        )

    def clip_window_info(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        duration: float | None = None,
        activity: Sequence[datetime] = (),
        wait_for_post: bool = True,
        anchor_is_now: bool = False,
    ) -> Any:
        """Encode the buffered pre/post window and report the actual media span.

        Returns a :class:`ClipWindowInfo` when the window can be encoded
        immediately, ``None`` when there is not enough buffered media, or an
        awaitable that waits for the future post window before encoding.

        ``anchor_is_now`` opts a manual clip into now-anchor mode: the requested
        span is filled from pre-roll ending at the last delivered frame instead
        of straddling the anchor, so the clip never waits for post media that
        cannot exist. Event-timestamp anchors keep the pre/post policy.
        """
        cid = str(camera_id)
        ring = self._rings.get(cid)
        if ring is None or not isinstance(anchor, datetime):
            return None
        policy = self.effective_window_policy(duration)
        anchor_utc = _utc(anchor)
        requested = resolve_window(anchor_utc, activity, policy)
        requested_span = requested.duration_seconds
        partial = False
        partial_reason: str | None = None
        timeout = max(10.0, 3.0 * max(1.0, float(duration or requested_span)))

        def _encode(target: float | None = None) -> ClipWindowInfo | None:
            samples = ring.between(window.start, window.end)
            if len(samples) < 2:
                return None
            output_dir = self.storage_base_path / "events"
            output_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
            output = output_dir / f"{cid}_buffered_{stamp}.mp4"
            span = (samples[-1].at - samples[0].at).total_seconds()
            # ``fps = frames / hint`` makes the encoded duration follow the
            # requested span (now-anchor) or the sampled media span (event
            # anchors) instead of overshooting by one frame. Do not floor at
            # 1 fps: sparse cameras would encode fewer seconds than requested.
            hint = target if target is not None and target > 0 else span
            fps = min(30.0, max(0.1, len(samples) / hint)) if hint > 0 else self._buffer_fps()
            encoded_span = len(samples) / fps
            cmd = self.build_frame_clip_command(fps, output)
            try:
                completed = subprocess.run(
                    cmd,
                    input=b"".join(sample.data for sample in samples),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                logger.warning("Buffered clip encode timed out for %s", cid)
                return None
            except Exception as exc:  # noqa: BLE001 - clip encoding is best effort
                logger.warning("Buffered clip encode failed for %s: %s", cid, exc)
                return None
            if completed.returncode != 0:
                logger.warning(
                    "Buffered clip encode failed for %s (code %s): %s",
                    cid,
                    completed.returncode,
                    completed.stderr.decode("utf-8", errors="replace").strip()[:500],
                )
                return None
            if not output.is_file() or output.stat().st_size == 0:
                return None
            probed = _probe_duration(output, ffmpeg_path=str(self.ffmpeg_path))
            media_span = probed if probed is not None and probed > 0 else encoded_span
            actual = TimeWindow(
                start=samples[0].at,
                end=samples[0].at + timedelta(seconds=media_span),
                extended_before=requested.extended_before,
                extended_after=requested.extended_after,
            )
            tolerance = _SPAN_TOLERANCE_SECONDS if target is not None else 0.75
            audio_status, audio_reason, audio_duration = self._mux_buffer_audio(output, actual, cid)
            if media_span < requested_span - tolerance:
                return ClipWindowInfo(
                    path=output,
                    window=actual,
                    partial=True,
                    partial_reason="buffer_underflow",
                    audio_status=audio_status,
                    audio_reason=audio_reason,
                    audio_duration_seconds=audio_duration,
                )
            return ClipWindowInfo(
                path=output,
                window=actual,
                partial=partial,
                partial_reason=partial_reason,
                audio_status=audio_status,
                audio_reason=audio_reason,
                audio_duration_seconds=audio_duration,
            )

        if anchor_is_now:
            bounds = ring.bounds()
            if bounds is None:
                return None
            end = min(anchor_utc, bounds[1])  # last delivered frame, never the future
            history = (end - bounds[0]).total_seconds()
            target_span: float | None = None
            if history >= requested_span - _SPAN_TOLERANCE_SECONDS:
                target_span = requested_span  # buffer can serve the span: fill from pre-roll
            else:
                partial, partial_reason = True, "buffer_underflow"
            staleness = (anchor_utc - bounds[1]).total_seconds()
            if not partial and staleness > float(self._cfg("buffer_max_staleness_seconds", 5.0)):
                partial, partial_reason = True, "stale_buffer"
            window = TimeWindow(
                start=max(bounds[0], end - timedelta(seconds=requested_span)),
                end=end,
                extended_before=requested.extended_before,
                extended_after=requested.extended_after,
            )
            return _encode(target_span)  # immediate; post media cannot exist yet

        # The ring cannot provide frames before its earliest sample. Preserve
        # the requested span by extending the post side instead of silently
        # shortening the clip.
        effective_start = requested.start
        effective_end = requested.end
        bounds = ring.bounds()
        if bounds is not None:
            earliest = bounds[0]
            if earliest > effective_start:
                effective_start = earliest
                effective_end = max(
                    effective_end, effective_start + timedelta(seconds=requested_span)
                )
            if effective_start > requested.start + timedelta(seconds=0.5):
                partial = True
                partial_reason = "pre_roll_unavailable"
        window = TimeWindow(
            start=effective_start,
            end=effective_end,
            extended_before=requested.extended_before,
            extended_after=requested.extended_after,
        )

        now = datetime.now(UTC)
        delay = (window.end - now).total_seconds()
        if wait_for_post and delay > 0:
            wait_seconds = min(delay, max(0.0, float(policy.max_side_seconds), requested_span))

            async def _deferred() -> ClipWindowInfo | None:
                await asyncio.sleep(wait_seconds)
                return _encode()

            return _deferred()
        encoded = _encode()
        return encoded

    def clip_window(
        self,
        camera_id: str,
        anchor: datetime,
        *,
        duration: float | None = None,
        activity: Sequence[datetime] = (),
        wait_for_post: bool = True,
        anchor_is_now: bool = False,
    ) -> Any:
        """Encode the buffered pre/post window into an MP4 (best effort).

        Returns a ``Path`` when the window can be encoded immediately, ``None``
        when there is not enough buffered media, or an awaitable that waits for
        the future post window before encoding. Callers reconcile the two with
        ``inspect.isawaitable``. ``anchor_is_now`` forwards to
        :meth:`clip_window_info` so a legacy path can opt into pre-roll fill.
        """
        result = self.clip_window_info(
            camera_id,
            anchor,
            duration=duration,
            activity=activity,
            wait_for_post=wait_for_post,
            anchor_is_now=anchor_is_now,
        )
        if inspect.isawaitable(result):

            async def _deferred_path() -> Path | None:
                info = await result
                return info.path if info is not None else None

            return _deferred_path()
        if result is None:
            return None
        return _AwaitablePath(result.path)

    # ------------------------------------------------------------------
    # FFmpeg command
    # ------------------------------------------------------------------
    def _effective_rtsp_port(self) -> int:
        """Return the manager's effective listener port, else the config value."""
        manager = self.native_stream_manager
        if manager is not None:
            port = getattr(manager, "rtsp_port", None)
            if port is not None:
                try:
                    return int(port)
                except (TypeError, ValueError):
                    pass
        return int(self.native_rtsp_port)

    def _rtsp_listener_state(self) -> tuple[bool, str | None]:
        """Return ``(available, redacted_bind_error)`` for the embedded listener.

        A missing manager or an unverified (``None``) bind state is treated as
        available; only an explicit ``False`` blocks supervision.
        """
        manager = self.native_stream_manager
        if manager is None:
            return (True, None)
        if getattr(manager, "rtsp_bound", None) is False:
            error = getattr(manager, "last_bind_error", None)
            return (False, redact_error(error) or None)
        return (True, None)

    def build_ffmpeg_command(self, camera_id: Any, **kwargs: Any) -> list[str]:
        cid = str(camera_id)
        explicit_port = kwargs.get("native_rtsp_port")
        port = int(explicit_port) if explicit_port is not None else self._effective_rtsp_port()
        segment_seconds = int(kwargs.get("segment_seconds", self.segment_seconds))
        output = str(self._segment_path(cid))

        explicit_audio = kwargs.get("record_audio")
        if explicit_audio is not None:
            record_audio = bool(explicit_audio)
        else:
            record_audio = resolve_record_audio(cid, self.config)

        codec_filter = "?video=h264,h265&audio=all" if record_audio else "?video=h264,h265"
        cmd = [
            str(self.ffmpeg_path),
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-i",
            f"rtsp://127.0.0.1:{port}/{cid}{codec_filter}",
            "-map",
            "0:v:0",
        ]
        if record_audio:
            cmd.extend(["-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "96k"])
        else:
            cmd.extend(["-an", "-c:v", "copy"])
        cmd.extend(
            [
                "-f",
                "segment",
                "-segment_time",
                str(segment_seconds),
                "-reset_timestamps",
                "1",
                "-strftime",
                "1",
            ]
        )
        if record_audio:
            cmd.extend(
                [
                    "-segment_format",
                    "mp4",
                    "-segment_format_options",
                    _AUDIO_SEGMENT_FORMAT_OPTIONS,
                ]
            )
        cmd.append(output)
        return cmd

    # Aliases for command building.
    build_command = build_ffmpeg_command
    _build_ffmpeg_command = build_ffmpeg_command
    _build_command = build_ffmpeg_command
    ffmpeg_command = build_ffmpeg_command

    # ------------------------------------------------------------------
    # Preload / health helpers
    # ------------------------------------------------------------------
    def healthy_preload_ids(self) -> set[str]:
        ids: set[str] = set()
        for cid, st in self._state.items():
            cam = self._camera_by_id(cid)
            if cam is None:
                continue
            if (
                self._is_recorded(cam)
                and st.get("healthy") is True
                and st.get("state") == "recording"
            ):
                ids.add(cid)
        return ids

    async def _notify_preload_change(self) -> None:
        cb = self.on_preload_change
        if cb is None:
            return
        healthy = self.healthy_preload_ids()
        try:
            result = cb(healthy)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001
            logger.warning("Continuous recorder preload callback failed: %s", exc)

    def _set_healthy(self, camera_id: str, healthy: bool) -> None:
        state = self._state.setdefault(
            camera_id,
            self._new_state(camera_id, enabled=False, supported=False, unsupported_reason=None),
        )
        state["healthy"] = healthy
        if healthy:
            self._healthy_ids.add(camera_id)
        else:
            self._healthy_ids.discard(camera_id)

    async def _mark_unhealthy(
        self,
        camera_id: str,
        *,
        error: str | None,
        terminate_proc: Any = None,
        failure_reason: str | None = None,
    ) -> None:
        state = self._state.setdefault(
            camera_id,
            self._new_state(camera_id, enabled=False, supported=False, unsupported_reason=None),
        )
        state["state"] = "unhealthy"
        state["running"] = False
        state["healthy"] = False
        state["last_error"] = error
        state["failure_reason"] = failure_reason
        if state.get("enabled") and state.get("supported"):
            logger.warning("Continuous recording unhealthy for camera %s: %s", camera_id, error)
        self._healthy_ids.discard(camera_id)
        await self._stop_sampler(camera_id)
        self._refresh_segment_stats(camera_id)
        await terminate_and_reap(terminate_proc, cleanup_group=True)
        self._processes.pop(camera_id, None)
        await self._notify_preload_change()

    async def _wait_for_first_segment(
        self,
        camera_id: str,
        proc: Any,
        *,
        baseline: tuple[str, int, int] | None = None,
    ) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self.health_check_seconds)
        poll = 0.5
        while True:
            if self._stop_event.is_set():
                return False
            self._refresh_segment_stats(camera_id)
            if baseline is not None:
                if self._is_fresh_segment(self._segment_signature(camera_id), baseline):
                    return True
            else:
                state = self._state.get(camera_id, {})
                if state.get("last_segment_path"):
                    return True
            # If process exited before producing a segment, fail fast.
            returncode = getattr(proc, "returncode", None)
            if returncode is not None:
                return False
            if hasattr(proc, "poll"):
                try:
                    polled = proc.poll()
                except Exception:
                    polled = None
                if polled is not None:
                    return False
            now = loop.time()
            if now >= deadline:
                return False
            await asyncio.sleep(min(poll, max(0.0, deadline - now)))

    async def _read_stderr_tail(self, proc: Any, max_bytes: int = 8192) -> str:
        """Drain stderr to EOF and return a bounded tail.

        Tolerates missing/None stderr (e.g. factory-created fake procs) and read errors.
        Draining to EOF prevents pipe deadlock when ffmpeg writes to stderr.
        """
        stderr = getattr(proc, "stderr", None)
        if stderr is None:
            return ""
        try:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                # Keep only a bounded tail in memory.
                while chunks and total - len(chunks[0]) > max_bytes:
                    total -= len(chunks[0])
                    chunks.pop(0)
            data = b"".join(chunks)
            if len(data) > max_bytes:
                data = data[-max_bytes:]
            return data.decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            return ""

    async def _collect_stderr_tail(
        self,
        proc: Any,
        task: asyncio.Task[str] | None = None,
        *,
        timeout: float | None = None,
    ) -> str:
        """Collect the bounded stderr tail without ever blocking on a live pipe."""
        pending: asyncio.Task[str] = (
            task if task is not None else asyncio.ensure_future(self._read_stderr_tail(proc))
        )
        limit = self.stderr_drain_timeout if timeout is None else max(0.0, timeout)
        try:
            return await asyncio.wait_for(pending, timeout=limit)
        except TimeoutError:
            logger.warning("Timed out draining recorder stderr after %.2fs", limit)
            return ""
        except asyncio.CancelledError:
            pending.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 - diagnostics must not fail supervision
            logger.debug("stderr tail collection failed: %s", exc)
            return ""

    # ------------------------------------------------------------------
    # Process spawn / supervision
    # ------------------------------------------------------------------
    async def _spawn(self, camera_id: str) -> Any:
        cmd = self.build_ffmpeg_command(camera_id)
        proc = None
        if self.process_factory is not None:
            factory = self.process_factory
            try:
                result = factory()
            except TypeError:
                try:
                    result = factory(self.ffmpeg_path, self._segment_path(camera_id))
                except TypeError:
                    try:
                        result = factory(camera_id)
                    except TypeError:
                        result = factory(cmd)
            if inspect.isawaitable(result):
                proc = await result
            else:
                proc = result
            return proc

        # Real spawn.
        try:
            self._segment_dir(camera_id).mkdir(parents=True, exist_ok=True)

            def _prenice() -> None:
                with contextlib.suppress(OSError):
                    os.nice(self.nice_level)

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                preexec_fn=_prenice,
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to spawn ffmpeg for %s: %s", camera_id, exc)
            raise
        return proc

    def _exit_code(self, proc: Any) -> int | None:
        if proc is None:
            return None
        rc = getattr(proc, "returncode", None)
        if rc is None and hasattr(proc, "poll"):
            try:
                rc = proc.poll()
            except Exception:
                rc = None
        return rc

    async def _supervise(self, cam: Any) -> None:
        cid = self._camera_id(cam)
        state = self._state.setdefault(
            cid,
            self._new_state(
                cid,
                enabled=self._effective_enabled(cam),
                supported=self.is_supported(cam),
                unsupported_reason=self.unsupported_reason(cam),
            ),
        )
        # Never supervise unsupported/disabled cameras.
        if not self._is_recorded(cam):
            supported, reason = self._support_state(cam)
            state["enabled"] = self._effective_enabled(cam)
            state["supported"] = supported
            state["unsupported_reason"] = reason
            state["state"] = (
                "unsupported" if (state["enabled"] or self._is_ring(cam)) else "disabled"
            )
            state["running"] = False
            state["healthy"] = False
            if reason and state["enabled"]:
                state["last_error"] = reason
            self._refresh_segment_stats(cid)
            await self._notify_preload_change()
            return

        # A failed RTSP bind means ffmpeg would connect to whichever foreign
        # process owns the port (typically the legacy wyze-bridge go2rtc) and
        # 404. Refuse to spawn and report an actionable reason instead.
        listener_available, bind_error = self._rtsp_listener_state()
        if not listener_available:
            port = self._effective_rtsp_port()
            detail = bind_error or "the RTSP listener is not bound"
            message = (
                f"Embedded go2rtc RTSP listener is unavailable on 127.0.0.1:{port} "
                f"({detail}). Another process, commonly the legacy wyze-bridge "
                "(host-network) go2rtc, owns the port. Stop the legacy bridge or set "
                "go2rtc.native_rtsp_port to a free port."
            )
            await self._mark_unhealthy(
                cid, error=message, failure_reason=FAILURE_RTSP_PORT_CONFLICT
            )
            return

        state["state"] = "starting"
        state["enabled"] = True
        state["supported"] = True
        state["unsupported_reason"] = None
        state["last_error"] = None
        state["failure_reason"] = None
        state["running"] = False

        recovery = self._recovery_for(cid)
        recovery.next_retry_at = None
        recovery.backoff_seconds = 0.0
        self._sync_recovery_state(cid, recovery)

        proc: Any | None = None
        stderr_tail_task: asyncio.Task[str] | None = None
        attempt = 0
        try:
            while not self._stop_event.is_set():
                if attempt > 0:
                    if recovery.circuit_state == "open":
                        await self._sleep_for_recovery(self._probe_wait_seconds(recovery))
                        if self._stop_event.is_set():
                            break
                        probed = await self._probe_stream_ready(cam)
                        if not probed:
                            now = datetime.now(UTC)
                            probe_seconds = self.restart_circuit_probe_seconds
                            recovery.circuit_state = "open"
                            recovery.backoff_seconds = probe_seconds
                            recovery.next_retry_at = now + timedelta(seconds=probe_seconds)
                            self._sync_recovery_state(cid, recovery)
                            continue
                        recovery.circuit_state = "half_open"
                        self._sync_recovery_state(cid, recovery)
                    else:
                        await self._sleep_for_recovery(recovery.backoff_seconds)
                        if self._stop_event.is_set():
                            break
                if self._stop_event.is_set():
                    break

                if recovery.consecutive_failures >= self.restart_stream_recycle_threshold:
                    await self._recycle_stream_registration(cam)
                    if self._stop_event.is_set():
                        break

                attempt += 1
                if attempt > 1:
                    recovery.restart_count += 1
                    self._sync_recovery_state(cid, recovery)

                baseline = self._segment_signature(cid)
                proc = None
                try:
                    # Shield the spawn so a cancellation that lands mid-spawn still
                    # lets us recover (and reap) the process that was created.
                    spawn_task = asyncio.ensure_future(self._spawn(cid))
                    try:
                        proc = await asyncio.shield(spawn_task)
                    except asyncio.CancelledError:
                        with contextlib.suppress(Exception):
                            proc = await spawn_task
                        raise
                    if proc is None:
                        raise RuntimeError(f"ffmpeg spawn for {cid} returned no process")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failure_reason = classify_recorder_failure(
                        str(exc), rtsp_bound=self._rtsp_listener_state()[0]
                    )
                    await self._mark_unhealthy(
                        cid,
                        error=str(exc),
                        terminate_proc=proc,
                        failure_reason=failure_reason,
                    )
                    proc = None
                    self._schedule_recovery_failure(cid, cam, recovery)
                    continue

                self._processes[cid] = proc
                state["running"] = True
                state["last_error"] = None

                if getattr(proc, "stderr", None) is not None:
                    stderr_tail_task = asyncio.create_task(self._read_stderr_tail(proc))

                # Startup health check: require a fresh segment file to appear.
                healthy = await self._wait_for_first_segment(cid, proc, baseline=baseline)
                if self._stop_event.is_set():
                    if stderr_tail_task is not None:
                        stderr_tail_task.cancel()
                        with contextlib.suppress(Exception):
                            await stderr_tail_task
                    stderr_tail_task = None
                    await terminate_and_reap(proc, cleanup_group=True)
                    self._processes.pop(cid, None)
                    state["running"] = False
                    proc = None
                    break

                if not healthy:
                    rc = self._exit_code(proc)
                    window = (
                        int(self.health_check_seconds)
                        if float(self.health_check_seconds).is_integer()
                        else self.health_check_seconds
                    )
                    if rc is None:
                        # The child is still running: reap it first so its stderr
                        # pipe reaches EOF; otherwise draining the tail would block
                        # forever on a hung process.
                        await terminate_and_reap(proc, cleanup_group=True)
                    stderr_tail = await self._collect_stderr_tail(proc, stderr_tail_task)
                    stderr_tail_task = None
                    if rc is None:
                        err = f"No continuous segment written within {window}s"
                        if stderr_tail:
                            err = f"{err}: {stderr_tail}"
                    else:
                        err = (
                            f"No continuous segment written within {window}s "
                            f"(ffmpeg exited with code {rc})"
                        )
                        if stderr_tail:
                            err = f"{err}: {stderr_tail}"
                    failure_reason = classify_recorder_failure(
                        stderr_tail, rtsp_bound=self._rtsp_listener_state()[0]
                    )
                    await self._mark_unhealthy(
                        cid,
                        error=err,
                        terminate_proc=proc,
                        failure_reason=failure_reason,
                    )
                    proc = None
                    self._schedule_recovery_failure(cid, cam, recovery)
                    continue

                # Healthy: fresh real segment observed.
                state["state"] = "recording"
                state["running"] = True
                state["healthy"] = True
                state["last_error"] = None
                state["failure_reason"] = None
                was_recovering = recovery.consecutive_failures > 0 or recovery.restart_count > 0
                recovery.consecutive_failures = 0
                recovery.circuit_state = "closed"
                recovery.backoff_seconds = 0.0
                recovery.next_retry_at = None
                if was_recovering:
                    recovery.last_recovery_at = datetime.now(UTC)
                self._sync_recovery_state(cid, recovery)
                self._set_healthy(cid, True)
                self._refresh_segment_stats(cid)
                self._start_sampler(cid)
                await self._notify_preload_change()

                # Wait for process exit, then recover with bounded backoff.
                if hasattr(proc, "wait"):
                    await proc.wait()
                else:
                    # For simple fake processes, poll until stop or returncode appears.
                    while not self._stop_event.is_set():
                        rc = self._exit_code(proc)
                        if rc is not None:
                            break
                        await asyncio.sleep(0.05)

                stderr_tail = await self._collect_stderr_tail(proc, stderr_tail_task)
                stderr_tail_task = None

                if self._stop_event.is_set():
                    await terminate_and_reap(proc, cleanup_group=True)
                    self._processes.pop(cid, None)
                    state["running"] = False
                    proc = None
                    break

                rc = self._exit_code(proc)
                if rc is not None:
                    err = f"ffmpeg exited with code {rc}"
                else:
                    err = "ffmpeg exited unexpectedly"
                if stderr_tail:
                    err = f"{err}: {stderr_tail}"
                # Refresh stats in case a final segment landed.
                self._refresh_segment_stats(cid)
                failure_reason = classify_recorder_failure(
                    stderr_tail, rtsp_bound=self._rtsp_listener_state()[0]
                )
                await self._mark_unhealthy(
                    cid,
                    error=err,
                    terminate_proc=proc,
                    failure_reason=failure_reason,
                )
                proc = None
                self._schedule_recovery_failure(cid, cam, recovery)

        except asyncio.CancelledError:
            if stderr_tail_task is not None:
                stderr_tail_task.cancel()
                with contextlib.suppress(Exception):
                    await stderr_tail_task
            await terminate_and_reap(proc, cleanup_group=True)
            self._processes.pop(cid, None)
            state["running"] = False
            raise
        except Exception as exc:  # noqa: BLE001
            # Defensive: an unexpected loop error must report and be reaped.
            if stderr_tail_task is not None:
                stderr_tail_task.cancel()
                with contextlib.suppress(Exception):
                    await stderr_tail_task
            failure_reason = classify_recorder_failure(
                str(exc), rtsp_bound=self._rtsp_listener_state()[0]
            )
            await self._mark_unhealthy(
                cid,
                error=str(exc),
                terminate_proc=proc,
                failure_reason=failure_reason,
            )
            self._schedule_recovery_failure(cid, cam, recovery)
        finally:
            current = self._processes.get(cid)
            state["running"] = current is proc and self._exit_code(current) is None
            if state.get("state") not in {"recording"}:
                state["running"] = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self, *args: Any, **kwargs: Any) -> None:
        self._stop_event.clear()
        # Refresh camera set in case cameras changed.
        if kwargs.get("cameras") is not None:
            self.cameras = list(kwargs["cameras"])
        self._refresh_camera_set()

        # Mark/report unsupported requested cameras up front.
        for cam in self._reportable_cameras():
            cid = self._camera_id(cam)
            supported, reason = self._support_state(cam)
            enabled = self._effective_enabled(cam)
            state = self._state.setdefault(
                cid,
                self._new_state(
                    cid,
                    enabled=enabled,
                    supported=supported,
                    unsupported_reason=reason,
                ),
            )
            state["enabled"] = enabled
            state["supported"] = supported
            state["unsupported_reason"] = reason
            if enabled and not supported:
                state["state"] = "unsupported"
                state["healthy"] = False
                state["running"] = False
                state["last_error"] = reason
                logger.warning("Continuous recording unsupported for camera %s: %s", cid, reason)
            elif not enabled and not self._detection_enabled(cam):
                # Disabled cameras are omitted from status by default; keep state minimal.
                state["state"] = "disabled"
                state["healthy"] = False
                state["running"] = False

        for cam in self._recorded_cameras():
            cid = self._camera_id(cam)
            if cid in self._tasks and not self._tasks[cid].done():
                continue
            self._tasks[cid] = asyncio.create_task(self._supervise(cam))

        # Detection sampling is independent of a healthy continuous segment:
        # detection-only cameras and Ring snapshot cameras own only a sampler.
        # Recorded cameras start their sampler once the supervisor observes a
        # healthy stream.
        for cam in self.cameras:
            if self._is_recorded(cam):
                continue
            if self._buffer_eligible(cam):
                self._start_sampler(self._camera_id(cam))

    async def start_all(self, *args: Any, **kwargs: Any) -> None:
        await self.start(*args, **kwargs)

    async def start_camera(self, camera_id: Any, *args: Any, **kwargs: Any) -> None:
        cam = self._find_camera(camera_id)
        if cam is None:
            # synthesize a generic camera
            cam = type(
                "Cam",
                (),
                {"id": str(camera_id), "enabled": True, "continuous_recording": True},
            )()
        if not self._is_recorded(cam):
            # Still record unsupported/disabled state for visibility.
            cid = str(camera_id)
            supported, reason = self._support_state(cam)
            enabled = self._effective_enabled(cam)
            state = self._state.setdefault(
                cid,
                self._new_state(
                    cid,
                    enabled=enabled,
                    supported=supported,
                    unsupported_reason=reason,
                ),
            )
            state["enabled"] = enabled
            state["supported"] = supported
            state["unsupported_reason"] = reason
            if self._detection_enabled(cam):
                state["state"] = "detection"
                self._start_sampler(cid)
            elif enabled and not supported:
                state["state"] = "unsupported"
                state["last_error"] = reason
            return
        cid = str(camera_id)
        self._refresh_camera_set()
        self._start_sampler(cid)
        if cid in self._tasks and not self._tasks[cid].done():
            return
        self._tasks[cid] = asyncio.create_task(self._supervise(cam))

    async def ensure_camera(self, camera_id: Any, *args: Any, **kwargs: Any) -> None:
        await self.start_camera(camera_id, *args, **kwargs)

    async def ensure_cameras(self, *args: Any, **kwargs: Any) -> None:
        await self.start(*args, **kwargs)

    async def reconcile_camera(self, camera_id: Any) -> None:
        """Apply a settings change to one camera's sampler and segment supervisor."""
        cid = str(camera_id)
        cam = self._find_camera(cid)
        self._refresh_camera_set()
        if cam is None:
            await self.stop_camera(cid)
            return

        # Settings changed: stop the old sampler and drop per-camera motion
        # state so a new threshold/min-frame/cooldown cannot inherit stale data.
        await self._stop_sampler(cid)
        self._motion_scorer.reset(cid)
        self._motion_gates.pop(cid, None)
        self._motion_gate_signatures.pop(cid, None)

        if self._is_recorded(cam):
            self._start_sampler(cid)
            if cid not in self._tasks or self._tasks[cid].done():
                self._tasks[cid] = asyncio.create_task(self._supervise(cam))
            return

        # No longer continuously recorded: stop the supervisor and any child.
        task = self._tasks.pop(cid, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        proc = self._processes.pop(cid, None)
        await terminate_and_reap(proc, cleanup_group=True)
        self._healthy_ids.discard(cid)
        state = self._state.get(cid)
        if state is not None:
            if self._detection_enabled(cam):
                state["state"] = "detection"
                state["running"] = False
                state["healthy"] = False
                self._start_sampler(cid)
            else:
                state["state"] = "disabled"
                state["running"] = False
                state["healthy"] = False
            self._clear_pending_retry(cid)
        await self._notify_preload_change()

    def _find_camera(self, camera_id: Any) -> Any | None:
        cid = str(camera_id)
        for cam in self.cameras:
            if self._camera_id(cam) == cid:
                return cam
        return None

    async def stop_camera(self, camera_id: Any, *args: Any, **kwargs: Any) -> None:
        """Stop one camera's segment recorder and frame sampler."""
        cid = str(camera_id)
        await self._stop_sampler(cid)
        task = self._tasks.pop(cid, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        proc = self._processes.pop(cid, None)
        await terminate_and_reap(proc, cleanup_group=True)
        self._healthy_ids.discard(cid)
        state = self._state.get(cid)
        if state is not None:
            cam = self._camera_by_id(cid)
            state["running"] = False
            state["healthy"] = False
            if cam is not None and self._detection_enabled(cam) and not self._is_recorded(cam):
                state["state"] = "detection"
            elif cam is not None and not self._effective_enabled(cam):
                state["state"] = "disabled"
            else:
                state["state"] = "stopped"
            self._clear_pending_retry(cid)
        await self._notify_preload_change()

    async def stop(self, *args: Any, **kwargs: Any) -> None:
        self._stop_event.set()
        # Stop frame samplers before reaping children.
        for cid in list(self._samplers):
            await self._stop_sampler(cid)
        # Terminate and reap every tracked child first (while supervise tasks
        # are still alive).
        for _cid, proc in list(self._processes.items()):
            await terminate_and_reap(proc, cleanup_group=True)
        # Now cancel supervise tasks.
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._processes.clear()
        self._healthy_ids.clear()
        for task in list(self._candidate_tasks):
            task.cancel()
        for task in list(self._candidate_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._candidate_tasks.clear()
        for cid, state in self._state.items():
            if state.get("running"):
                state["running"] = False
            if state.get("state") == "recording":
                state["state"] = "stopped"
                state["healthy"] = False
            self._clear_pending_retry(cid)
        # Preload must be cleared on stop.
        await self._notify_preload_change()

    async def close(self, *args: Any, **kwargs: Any) -> None:
        await self.stop(*args, **kwargs)

    async def shutdown(self, *args: Any, **kwargs: Any) -> None:
        await self.stop(*args, **kwargs)

    def refresh_cameras(self, cameras: Any = None, *args: Any, **kwargs: Any) -> None:
        if cameras is not None:
            self.cameras = list(cameras)
        self._refresh_camera_set()

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def status(self, *args: Any, **kwargs: Any) -> Any:
        self._refresh_camera_set()
        # Refresh segment stats for reportable cameras.
        for cam in self._reportable_cameras():
            cid = self._camera_id(cam)
            self._refresh_segment_stats(cid)
            st = self._state.get(cid)
            if st is None:
                continue
            # Keep runtime flags truthful.
            task = self._tasks.get(cid)
            proc = self._processes.get(cid)
            proc_alive = proc is not None and self._exit_code(proc) is None
            task_alive = task is not None and not task.done()
            st["running"] = bool(proc_alive and task_alive)
            # Detection-only cameras are neither recording nor disabled: they
            # own a sampler and buffer but no segment supervisor.
            detection_only = self._detection_enabled(cam) and not self._is_recorded(cam)
            if detection_only:
                st["state"] = "detection"
                st["running"] = False
                st["healthy"] = False
                continue
            # Normalize unsupported/disabled states.
            if not st.get("supported", False):
                if st.get("enabled") or self._is_ring(cam):
                    st["state"] = "unsupported"
                    if not st.get("unsupported_reason"):
                        _, reason = self._support_state(cam)
                        st["unsupported_reason"] = reason
                        if reason:
                            st["last_error"] = st.get("last_error") or reason
                else:
                    st["state"] = "disabled"
                st["running"] = False
                st["healthy"] = False
            elif not st.get("enabled", False):
                st["state"] = "disabled"
                st["running"] = False
                st["healthy"] = False
            elif st.get("healthy") and st.get("running"):
                st["state"] = "recording"
            elif st.get("state") not in {"unhealthy", "stopped", "starting", "recording"}:
                # supported+enabled but not running/healthy
                st["state"] = "starting" if task_alive else st.get("state", "stopped")

        result: dict[str, Any] = {}
        for cam in self._reportable_cameras():
            cid = self._camera_id(cam)
            st = self._state.get(cid)
            if st is None:
                continue
            per = getattr(cam, "continuous_recording", None)
            # Report only explicit opt-ins and inherited-on supported cameras,
            # plus detection-only cameras that own a local sampler.
            # Explicitly opted-out cameras (per False) and disabled inherited
            # cameras (per None, not effectively enabled) are omitted unless
            # local detection is enabled for them.
            if per is False and not self._detection_enabled(cam):
                continue
            if (
                per is None
                and not self._effective_enabled(cam)
                and not self._detection_enabled(cam)
            ):
                continue
            entry = dict(st)
            entry["buffer"] = self.buffer_stats(cid)
            entry["local_detection"] = self._local_detection_stats(cid)
            entry["record_audio"] = resolve_record_audio(cam, self.config)
            # Never expose template.
            if isinstance(entry.get("last_segment"), str) and "%" in entry["last_segment"]:
                entry["last_segment"] = None
            last_segment_path = entry.get("last_segment_path")
            if isinstance(last_segment_path, str) and "%" in last_segment_path:
                entry["last_segment_path"] = None
            # Keep alias consistent.
            if entry.get("last_segment_path") is None and entry.get("last_segment"):
                entry["last_segment_path"] = entry["last_segment"]
            if entry.get("last_segment") is None and entry.get("last_segment_path"):
                entry["last_segment"] = entry["last_segment_path"]
            result[cid] = entry
        # Ensure no lingering template for omitted/unknown; nothing else.
        return _AwaitableResult(result)

    # Provide async-friendly alias.
    async def get_status(self, *args: Any, **kwargs: Any) -> Any:
        return self.status(*args, **kwargs)

    # Allow attribute-style access for tests.
    @property
    def opted_out(self) -> list[str]:
        return [self._camera_id(c) for c in self.cameras if not self._is_recorded(c)]


# Backwards/alias names.
ContinuousRecorder = ContinuousRecorderService
ContinuousRecordingService = ContinuousRecorderService
ContinuousRecordingRecorder = ContinuousRecorderService
RecorderService = ContinuousRecorderService
ContinuousRecorderManager = ContinuousRecorderService
ContinuousRecordingManager = ContinuousRecorderService
ContinuousRecorderDaemon = ContinuousRecorderService


def _resolve_continuous_config(config: Any) -> ContinuousRecordingConfig:
    if config is None:
        return ContinuousRecordingConfig()
    cc = getattr(config, "continuous_recording", None)
    if not isinstance(cc, ContinuousRecordingConfig):
        return ContinuousRecordingConfig()
    return cc
