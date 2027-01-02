"""Embedded go2rtc stream manager for native Wyze and Ring ingestion."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import shutil
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from lookout.adapters.subprocess_utils import terminate_and_reap
from lookout.config.schema import resolve_record_audio
from lookout.ports.egress import VideoRecorderPort

logger = logging.getLogger(__name__)

_JPEG_MAGIC = b"\xff\xd8"
_MP4_FTYP = b"ftyp"
_MP4_MDAT = b"mdat"

_VIDEO_CODECS = ("H264", "H265", "VP8", "VP9", "AV1", "MJPEG")

# Stream-health error classification patterns. All reported strings pass through
# :func:`redact_error` before leaving this module, so no credential material is
# ever written to logs or status.
_ERROR_DISCOVERY_TIMEOUT = "discovery timeout"
_ERROR_CONNECT_FAILED = "connect failed"
# "406" is matched separately via _HTTP_406_RE so ports (10406) and latencies
# (406ms) cannot be misclassified as auth failures.
_ERROR_AUTHZ = ("ext_authz_denied", "not acceptable", "auth")
_HTTP_406_RE = re.compile(r"\b406\b")
_ERROR_SOURCE = ("enr", "uid", "p2p_id", "mac", "ip", "identity", "field")
# Match source-field tokens only as whole words: short tokens such as "ip" and
# "mac" otherwise fire on substrings of unrelated words ("description", "machine").
_ERROR_SOURCE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(field) for field in _ERROR_SOURCE) + r")\b"
)
_ERROR_LOG_KEY = "stream="
_DEFAULT_RECONNECT_BACKOFF = 30.0
_MAX_RECONNECT_BACKOFF = 300.0
MAX_RECONNECT_BACKOFF = _MAX_RECONNECT_BACKOFF
MAX_BACKOFF_EXPONENT = 20
MAX_STREAM_CONSUMERS = 16
MAX_TOTAL_CONSUMERS = 128
CONSUMER_SUSTAINED_CHECKS = 2
STREAM_RECYCLE_COOLDOWN_SECONDS = 60.0
PROCESS_RESTART_COOLDOWN_SECONDS = 600.0
CONSUMER_MAINTENANCE_INTERVAL_SECONDS = 15.0
_CONSUMER_REFRESH_TIMEOUT_SECONDS = 5.0
_LOG_TAIL_LINES = 200

# Embedded go2rtc RTSP port allocation. 8554 is commonly owned by a legacy
# host-network wyze-bridge/go2rtc, so when the configured port is busy Lookout
# can fall back to this reserved loopback range.
RTSP_FALLBACK_PORTS: tuple[int, ...] = tuple(range(19554, 19575))
RTSP_PORT_RECOVERY_BASE_SECONDS = 15.0
RTSP_PORT_RECOVERY_MAX_SECONDS = 300.0
_RTSP_VERIFY_TIMEOUT_DEFAULT = 3.0
_RTSP_LISTEN_ADDR_RE = re.compile(r"\[rtsp\]\s+listen\s+addr=127\.0\.0\.1:(\d+)")
_RTSP_LISTEN_ERROR_RE = re.compile(r"\[rtsp\]\s+listen\s+error=(.*)")
_RTSP_PORT_IN_LINE_RE = re.compile(r"127\.0\.0\.1:(\d+)")

_SENSITIVE_KV_RE = re.compile(
    r"\b(refresh[-_]?token|access[-_]?token|api[-_]?key|p2p_id|password|passwd|secret|"
    r"credential|token|auth|sig|uid|enr|mac|did)\b\s*[=:]\s*([^\s,&\"']+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)(\S+)", re.IGNORECASE)
_CLI_TOKEN_RE = re.compile(
    r"(--(?:refresh[-_]?token|token|password|secret|key)(?:=|\s+))(\S+)", re.IGNORECASE
)
_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def redact_error(text: Any) -> str:
    """Redact credential-like values, MACs and IPs from an error string."""
    if not text:
        return ""
    result = str(text)
    result = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}=[redacted]", result)
    result = _BEARER_RE.sub(r"\1[redacted]", result)
    result = _CLI_TOKEN_RE.sub(r"\1[redacted]", result)
    result = _MAC_RE.sub("[redacted]", result)
    result = _IPV4_RE.sub("[redacted]", result)
    return result


def rtsp_diagnostics(manager: Any) -> dict[str, Any]:
    """Return redacted embedded-go2rtc RTSP listener diagnostics for status/health.

    Uses ``getattr`` defaults so lightweight test doubles without the new
    attributes remain valid.
    """
    requested = getattr(manager, "requested_rtsp_port", None)
    port = getattr(manager, "rtsp_port", None)
    raw_error = getattr(manager, "last_bind_error", None)
    return {
        "requested_rtsp_port": requested,
        "rtsp_port": port,
        "rtsp_port_source": getattr(manager, "rtsp_port_source", None) or "configured",
        "rtsp_bound": getattr(manager, "rtsp_bound", None),
        "rtsp_port_conflict": bool(getattr(manager, "rtsp_port_conflict", False)),
        "rtsp_port_recovery_attempts": int(getattr(manager, "rtsp_port_recovery_attempts", 0) or 0),
        "rtsp_port_rebinds": int(getattr(manager, "rtsp_port_rebinds", 0) or 0),
        "last_bind_error": redact_error(raw_error) or None,
        "rtsp_url": f"rtsp://127.0.0.1:{port}" if port else None,
    }


def compute_reconnect_backoff(base: float, consecutive_failures: int) -> float:
    """Return a bounded exponential reconnect delay without huge exponents."""
    try:
        base_value = float(base)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(base_value) or base_value <= 0:
        return 0.0
    try:
        failures = int(consecutive_failures)
    except (TypeError, ValueError):
        failures = 0
    exponent = min(max(failures - 1, 0), MAX_BACKOFF_EXPONENT)
    try:
        delay = base_value * (2.0**exponent)
    except OverflowError:
        return MAX_RECONNECT_BACKOFF
    if not math.isfinite(delay):
        return MAX_RECONNECT_BACKOFF
    return min(MAX_RECONNECT_BACKOFF, delay)


def parse_consumer_counts(payload: Any) -> dict[str, int]:
    """Extract per-stream numeric consumer counts from a go2rtc streams map."""
    counts: dict[str, int] = {}
    if not isinstance(payload, dict):
        return counts
    for raw_name, entry in payload.items():
        name = str(raw_name)
        count = 0
        if isinstance(entry, dict):
            consumers = entry.get("consumers")
            if isinstance(consumers, (list, tuple, dict, set)):
                count = len(consumers)
            elif isinstance(consumers, int) and not isinstance(consumers, bool) and consumers >= 0:
                count = consumers
        counts[name] = max(0, int(count))
    return counts


def consumer_diagnostics(manager: Any) -> dict[str, Any]:
    """Return cached go2rtc consumer telemetry for status and health payloads."""
    per_stream: dict[str, int] = {}
    total = 0
    getter = getattr(manager, "consumer_status", None)
    if callable(getter):
        try:
            status = getter()
        except Exception:  # noqa: BLE001 - telemetry is best effort
            status = None
        if isinstance(status, dict):
            raw_counts = status.get("per_stream")
            if isinstance(raw_counts, dict):
                for key, value in raw_counts.items():
                    if isinstance(value, int) and not isinstance(value, bool):
                        per_stream[str(key)] = max(0, value)
            raw_total = status.get("total")
            if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                total = max(0, raw_total)
    return {"consumer_counts": per_stream, "consumer_total": total}


class Go2RtcUnavailableError(RuntimeError):
    """Raised when no usable go2rtc binary can be located."""


class MediaCaptureError(RuntimeError):
    """Raised when a native stream cannot produce valid media."""


class NativeStreamManager(VideoRecorderPort):
    """Own an embedded go2rtc process and expose per-camera media helpers.

    The manager resolves a go2rtc binary, writes a loopback-only configuration,
    starts the process, and proxies frame/clip requests through its HTTP API.
    It deliberately never fabricates media: every failure raises
    :class:`MediaCaptureError`.
    """

    def __init__(
        self,
        *args: Any,
        config: Any | None = None,
        binary_path: str | None = None,
        runtime_dir: str | Path | None = None,
        api_port: int | None = None,
        rtsp_port: int | None = None,
        webrtc_port: int | None = None,
        webrtc_candidate: str | None = None,
        client: httpx.AsyncClient | None = None,
        process_factory: Callable[..., Awaitable[Any]] | None = None,
        readiness_timeout: float = 12.0,
        rtsp_port_auto_fallback: bool | None = None,
        rtsp_fallback_ports: Sequence[int] | None = None,
        **kwargs: Any,
    ) -> None:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        if config is None and args:
            config = args[0] if hasattr(args[0], "go2rtc") else None
        self.config = config or kwargs.get("config")
        self.record_audio = resolve_record_audio(None, self.config)

        go2rtc_cfg = getattr(self.config, "go2rtc", None)
        self.binary_path = (
            binary_path
            or getattr(go2rtc_cfg, "binary_path", None)
            or os.environ.get("LOOKOUT_GO2RTC_BINARY")
        )
        self.runtime_dir = Path(
            runtime_dir
            or getattr(go2rtc_cfg, "native_runtime_dir", None)
            or os.environ.get("LOOKOUT_GO2RTC_DIR")
            or Path(tempfile.gettempdir()) / "lookout-go2rtc"
        )
        self.api_port = int(api_port or getattr(go2rtc_cfg, "native_api_port", 11984) or 11984)
        self._rtsp_port_override = int(rtsp_port) if rtsp_port is not None else None
        self._rtsp_fallback_override = rtsp_port_auto_fallback
        self._rtsp_fallback_ports_override = (
            tuple(int(port) for port in rtsp_fallback_ports)
            if rtsp_fallback_ports is not None
            else None
        )
        self.rtsp_verify_timeout = float(
            kwargs.get("rtsp_verify_timeout", _RTSP_VERIFY_TIMEOUT_DEFAULT)
        )
        # Requested intent and effective listener state. ``rtsp_port`` is kept
        # as the effective port written into go2rtc.yaml for compatibility.
        self.requested_rtsp_port = self._configured_rtsp_port()
        self.rtsp_port = self.requested_rtsp_port
        self.rtsp_port_source = "configured"
        self.rtsp_bound: bool | None = None
        self.rtsp_port_conflict = False
        self.last_bind_error: str | None = None
        self.rtsp_port_recovery_attempts = 0
        self.rtsp_port_rebinds = 0
        self._rtsp_recovery_next_at: float | None = None
        self.webrtc_port = int(
            webrtc_port
            or getattr(go2rtc_cfg, "native_webrtc_port", None)
            or os.environ.get("LOOKOUT_WEBRTC_PORT")
            or 8556
        )
        self.webrtc_candidate = (
            webrtc_candidate
            or getattr(go2rtc_cfg, "native_webrtc_candidate", None)
            or os.environ.get("LOOKOUT_WEBRTC_CANDIDATE")
            or None
        )
        self.readiness_timeout = readiness_timeout
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._process_factory = process_factory
        self._process: Any | None = None
        self._log_handle: Any | None = None
        self._api_url: str | None = None
        self._ring_refresh_token: str | None = None
        self._lock = asyncio.Lock()
        self._started = False
        self.last_error: str | None = None
        # camera_id -> go2rtc source URL
        self.streams: dict[str, str] = {}
        # set of camera ids that should stay connected with no consumer (preload)
        self.recorded_cameras: set[str] = set()
        # Per-camera health / reconnect state (all strings redacted).
        self._stream_health: dict[str, dict[str, Any]] = {}
        self._next_retry: dict[str, float] = {}
        self._last_cooldown_log: dict[str, float] = {}
        # Cached go2rtc consumer telemetry and bounded maintenance state.
        self._consumer_counts: dict[str, int] = {}
        self._consumer_total: int = 0
        self._consumer_last_refresh: float | None = None
        self._consumer_high_streak: dict[str, int] = {}
        self._stream_recycle_until: dict[str, float] = {}
        self._last_process_restart_at: float | None = None
        self._consumer_stream_recycles: int = 0
        self._consumer_process_restarts: int = 0
        self._consumer_warning_at: dict[str, float] = {}
        self._maintenance_lock = asyncio.Lock()
        self._maintenance_stop = asyncio.Event()
        self._maintenance_task: asyncio.Task[None] | None = None
        self.consumer_maintenance_interval = float(
            kwargs.get("consumer_maintenance_interval", CONSUMER_MAINTENANCE_INTERVAL_SECONDS)
        )
        self.stream_recycle_cooldown_seconds = float(
            kwargs.get("stream_recycle_cooldown_seconds", STREAM_RECYCLE_COOLDOWN_SECONDS)
        )
        self.process_restart_cooldown_seconds = float(
            kwargs.get("process_restart_cooldown_seconds", PROCESS_RESTART_COOLDOWN_SECONDS)
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        """Whether the embedded go2rtc process is alive."""
        return self._process is not None and getattr(self._process, "returncode", None) is None

    @property
    def api_url(self) -> str | None:
        """Loopback API base URL, available once started."""
        return self._api_url

    def _resolve_binary(self) -> str:
        candidates: list[str] = []
        if self.binary_path:
            candidates.append(str(self.binary_path))
        bundled = Path(__file__).parent / "bin" / "go2rtc"
        candidates.append(str(bundled))
        candidates.append("/usr/local/bin/go2rtc")
        found = shutil.which("go2rtc")
        if found:
            candidates.append(found)
        for candidate in candidates:
            path = Path(candidate)
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        raise Go2RtcUnavailableError(
            "go2rtc binary not found. Set go2rtc.binary_path, LOOKOUT_GO2RTC_BINARY, "
            "install go2rtc on PATH, or use the Lookout Docker image (which bundles it)."
        )

    def _configured_rtsp_port(self) -> int:
        """Resolve the operator's requested RTSP port from override/config/env."""
        if self._rtsp_port_override is not None:
            return int(self._rtsp_port_override)
        go2rtc_cfg = getattr(self.config, "go2rtc", None)
        return int(
            getattr(go2rtc_cfg, "native_rtsp_port", None)
            or os.environ.get("LOOKOUT_RTSP_PORT")
            or 8554
        )

    def _auto_fallback_enabled(self) -> bool:
        """Whether an occupied configured RTSP port may fall back to a free port."""
        if self._rtsp_fallback_override is not None:
            return bool(self._rtsp_fallback_override)
        go2rtc_cfg = getattr(self.config, "go2rtc", None)
        return bool(getattr(go2rtc_cfg, "native_rtsp_port_auto_fallback", True))

    @staticmethod
    def _is_loopback_port_free(port: int) -> bool:
        """Probe loopback without SO_REUSEADDR so an active listener is detected."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    def _rtsp_recovery_pending(self) -> bool:
        """Whether the RTSP listener needs background preferred-port recovery."""
        return bool(
            self.running
            and (
                self.rtsp_port_source != "configured"
                or self.rtsp_port != self.requested_rtsp_port
                or self.rtsp_port_conflict
                or self.rtsp_bound is False
            )
        )

    @staticmethod
    def _rtsp_recovery_delay(attempts: int) -> float:
        """Return the capped exponential backoff delay for failed attempt ``attempts``."""
        delay = compute_reconnect_backoff(RTSP_PORT_RECOVERY_BASE_SECONDS, attempts)
        return min(RTSP_PORT_RECOVERY_MAX_SECONDS, delay)

    def _resolve_rtsp_port(self, *, exclude: set[int]) -> tuple[int, str, bool]:
        """Return ``(port, source, requested_busy)`` for the RTSP listener.

        When the requested port is unavailable and auto-fallback is enabled,
        prefer the reserved 19554-19574 range and finally an ephemeral port.
        """
        requested = self.requested_rtsp_port
        requested_busy = requested in exclude
        if not requested_busy and self._is_loopback_port_free(requested):
            return (requested, "configured", False)
        requested_busy = True

        if not self._auto_fallback_enabled():
            return (requested, "configured", True)

        candidates = self._rtsp_fallback_ports_override or RTSP_FALLBACK_PORTS
        for port in candidates:
            if port == requested or port in exclude:
                continue
            if port == self.api_port or port == self.webrtc_port:
                continue
            if self._is_loopback_port_free(port):
                return (port, "fallback", True)

        # Last resort: bind an ephemeral loopback port rather than fail the
        # whole embedded stream manager when the reserved range is exhausted.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", 0))
            except OSError as exc:  # pragma: no cover - host-level exhaustion
                raise Go2RtcUnavailableError(
                    "Could not allocate a loopback RTSP port for embedded go2rtc"
                ) from exc
            return (int(sock.getsockname()[1]), "ephemeral", True)

    def _pick_port(self, exclude: set[int] | None = None) -> int:
        excluded = set(exclude or ())
        for port in (self.api_port, 0):
            if port in excluded:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return int(sock.getsockname()[1])
        raise Go2RtcUnavailableError("Could not allocate a loopback port for go2rtc")

    def _ensure_runtime_dir(self) -> None:
        """Create the runtime directory with owner-only permissions."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(self.runtime_dir, 0o700)

    def set_recorded_cameras(self, cameras: Any) -> None:
        """Set the set of camera ids that should be preloaded in go2rtc."""
        try:
            self.recorded_cameras = {str(c) for c in (cameras or [])}
        except TypeError:
            self.recorded_cameras = {str(cameras)} if cameras is not None else set()

    def set_ring_refresh_token(self, token: str | None) -> None:
        """Store the Ring refresh token passed to go2rtc children via the environment."""
        self._ring_refresh_token = str(token) if token else None

    def _write_config(self) -> None:
        self._ensure_runtime_dir()
        config_path = self.runtime_dir / "go2rtc.yaml"
        lines = [
            "log:",
            "  level: info",
            "api:",
            f'  listen: "127.0.0.1:{self.api_port}"',
            "rtsp:",
            f'  listen: "127.0.0.1:{self.rtsp_port}"',
            "webrtc:",
            f'  listen: ":{self.webrtc_port}"',
        ]
        if self.webrtc_candidate:
            candidate = self.webrtc_candidate
            if ":" not in candidate:
                candidate = f"{candidate}:{self.webrtc_port}"
            lines.extend(
                [
                    "  candidates:",
                    f'    - "{candidate}"',
                    f'    - "stun:{self.webrtc_port}"',
                ]
            )
        lines.append("streams:")
        if self.streams:
            for name, source in self.streams.items():
                escaped = source.replace('"', '\\"')
                lines.append(f'  "{name}": "{escaped}"')
        # An empty mapping must be left as a bare `streams:` key. Writing `  {}`
        # makes go2rtc's own YAML patcher fail (`did not find expected key`) when
        # a stream is added through `PUT /api/streams`.
        if self.recorded_cameras:
            lines.append("preload:")
            for name in sorted(self.recorded_cameras):
                lines.append(f"  {name}: video&audio")
        config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(config_path, 0o600)

    async def _default_process_factory(self, binary: str, config_path: Path) -> Any:
        self._ensure_runtime_dir()
        log_path = self.runtime_dir / "go2rtc.log"
        # go2rtc logs to stdout, so both streams must point at the same handle.
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with contextlib.suppress(OSError):
            os.chmod(log_path, 0o600)
        self._log_handle = os.fdopen(fd, "ab")
        env = os.environ.copy()
        token = self._ring_refresh_token
        if not token:
            ring_cfg = getattr(self.config, "ring", None)
            token = getattr(ring_cfg, "refresh_token", None) or getattr(
                ring_cfg, "auth_token", None
            )
        if token:
            env["RING_REFRESH_TOKEN"] = str(token)
        return await asyncio.create_subprocess_exec(
            binary,
            "-c",
            str(config_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=self._log_handle,
            start_new_session=True,
            env=env,
        )

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout())
        return self._client

    def _timeout(self) -> float:
        return float(getattr(getattr(self.config, "go2rtc", None), "timeout_seconds", 10.0) or 10.0)

    async def _wait_ready(self) -> None:
        client = await self._get_client()
        deadline = asyncio.get_running_loop().time() + self.readiness_timeout
        last_error: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            if not self.running:
                break
            try:
                resp = await client.get(f"{self._api_url}/api/streams")
                if resp.status_code == 200:
                    return
            except Exception as exc:  # noqa: BLE001 - readiness probe
                last_error = exc
            await asyncio.sleep(0.2)
        detail = f": {last_error}" if last_error else ""
        raise Go2RtcUnavailableError(f"go2rtc did not become ready{detail}")

    def _read_log_since(self, offset: int, limit: int = 65536) -> str:
        """Return the go2rtc log tail written after ``offset`` (empty on error)."""
        path = self.runtime_dir / "go2rtc.log"
        try:
            with path.open("rb") as handle:
                handle.seek(max(0, int(offset)))
                data = handle.read(limit)
        except (OSError, ValueError):
            return ""
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _parse_rtsp_bind(text: str, port: int) -> tuple[bool | None, str | None]:
        """Classify child-log RTSP lines for ``port`` as bound/failed/unknown."""
        for raw_line in text.splitlines():
            line = raw_line.strip()
            addr = _RTSP_LISTEN_ADDR_RE.search(line)
            if addr is not None:
                if int(addr.group(1)) == port:
                    return (True, line)
                continue
            if _RTSP_LISTEN_ERROR_RE.search(line) is not None:
                match = _RTSP_PORT_IN_LINE_RE.search(line)
                if match is None or int(match.group(1)) == port:
                    return (False, line)
        return (None, None)

    async def _wait_for_rtsp_bind(self, offset: int, port: int) -> tuple[bool | None, str | None]:
        """Poll the child log for the actual RTSP bind verdict."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self.rtsp_verify_timeout)
        while True:
            state, line = self._parse_rtsp_bind(self._read_log_since(offset), port)
            if state is not None:
                return (state, line)
            if loop.time() >= deadline:
                return (None, None)
            await asyncio.sleep(0.1)

    async def _start_process(self) -> None:
        if self.running:
            return
        binary = self._resolve_binary()
        if self._process is not None:
            await self._stop_process_locked(clear_streams=False)
        # Reset RTSP state before each start so a reloaded config is re-probed.
        self.requested_rtsp_port = self._configured_rtsp_port()
        self.rtsp_port = self.requested_rtsp_port
        self.rtsp_port_source = "configured"
        self.rtsp_bound = None
        self.rtsp_port_conflict = False
        self.last_bind_error = None
        self.rtsp_port_recovery_attempts = 0
        self._rtsp_recovery_next_at = None
        fallback_enabled = self._auto_fallback_enabled()
        attempted: set[int] = set()
        attempt = 0
        while True:
            attempt += 1
            self.api_port = self._pick_port(exclude={self.requested_rtsp_port, self.webrtc_port})
            self._api_url = f"http://127.0.0.1:{self.api_port}"
            port, source, requested_busy = self._resolve_rtsp_port(exclude=attempted)
            self.rtsp_port = port
            self.rtsp_port_source = source
            self._write_config()
            config_path = self.runtime_dir / "go2rtc.yaml"
            factory = self._process_factory or self._default_process_factory
            log_path = self.runtime_dir / "go2rtc.log"
            verify = self._process_factory is None or log_path.exists()
            try:
                log_offset = log_path.stat().st_size
            except OSError:
                log_offset = 0
            try:
                self._process = await factory(binary, config_path)
                self._started = True
                self.last_error = None
                await self._wait_ready()
                verdict: bool | None = None
                bind_line: str | None = None
                if verify:
                    verdict, bind_line = await self._wait_for_rtsp_bind(log_offset, port)
                if verdict is None and requested_busy and not fallback_enabled:
                    verdict = False
                    bind_line = (
                        f'listen error="listen tcp 127.0.0.1:{port}: '
                        'bind: address already in use" (pre-flight probe)'
                    )
                if verdict is False:
                    if fallback_enabled and attempt == 1:
                        attempted.add(port)
                        await self._stop_process_locked(clear_streams=False)
                        logger.warning(
                            "Embedded go2rtc RTSP port %s unavailable (%s); retrying once on a "
                            "free port",
                            port,
                            redact_error(bind_line),
                        )
                        continue
                    self.rtsp_bound = False
                    self.rtsp_port_conflict = True
                    self.last_bind_error = bind_line
                    logger.warning(
                        "Embedded go2rtc RTSP listener unavailable on 127.0.0.1:%s: %s. "
                        "Stop the legacy wyze-bridge or set go2rtc.native_rtsp_port.",
                        port,
                        redact_error(bind_line),
                    )
                    break
                self.rtsp_bound = True if verdict else None
                self.rtsp_port_conflict = bool(requested_busy or source != "configured")
                self.last_bind_error = None
                break
            except BaseException:
                # A failed or cancelled start must not leave a half-open process,
                # HTTP client or log handle behind.
                await self._stop_process_locked(clear_streams=False)
                raise
        if self._rtsp_recovery_pending():
            self._rtsp_recovery_next_at = time.monotonic() + RTSP_PORT_RECOVERY_BASE_SECONDS
        else:
            self._rtsp_recovery_next_at = None
        logger.info(
            "Embedded go2rtc listening on %s (binary=%s, rtsp=127.0.0.1:%s source=%s)",
            self._api_url,
            binary,
            self.rtsp_port,
            self.rtsp_port_source,
        )

    async def start(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Start go2rtc, or add a stream when called with camera/source arguments."""
        camera_id, source = self._extract_stream_args(*args, **kwargs)
        async with self._lock:
            if not self.running:
                await self._start_process()
            if camera_id and source:
                await self._ensure_stream_locked(camera_id, source)
        if camera_id:
            return self._stream_status(camera_id)
        return await self.status()

    async def stop(self, camera_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """Stop one stream, or the whole embedded process when no camera is given."""
        camera_id = camera_id or kwargs.get("camera_id")
        if camera_id:
            await self.remove_stream(str(camera_id))
            return {"status": "ok", "camera_id": str(camera_id)}
        await self.stop_maintenance()
        async with self._lock:
            await self._stop_process_locked(clear_streams=True)
        return {"status": "ok"}

    async def _stop_process_locked(self, *, clear_streams: bool = True) -> None:
        process, self._process = self._process, None
        self._started = False
        self._api_url = None
        # A stopped listener is no longer bound; keep the last-known port/source
        # so diagnostics still show which port was in use.
        self.rtsp_bound = None
        self.rtsp_port_conflict = False
        self.last_bind_error = None
        if clear_streams:
            self.streams.clear()
        if process is not None:
            await terminate_and_reap(process, grace_seconds=5.0, cleanup_group=True)
        if self._external_client is None and self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._log_handle is not None:
            with contextlib.suppress(Exception):
                self._log_handle.close()
            self._log_handle = None

    async def _restart_process_locked(self) -> None:
        await self._stop_process_locked(clear_streams=False)
        await self._start_process()

    async def close(self) -> None:
        """Alias for :meth:`stop` used by application shutdown."""
        await self.stop()

    # ------------------------------------------------------------------
    # Consumer observability / recovery
    # ------------------------------------------------------------------
    def _log_consumer_warning(self, key: str, cooldown: float, message: str, *args: Any) -> None:
        now = time.monotonic()
        last = self._consumer_warning_at.get(key)
        if last is not None and now - last < max(1.0, cooldown):
            return
        self._consumer_warning_at[key] = now
        logger.warning(message, *args)

    async def refresh_consumer_counts(self) -> dict[str, int]:
        """Refresh the cached per-stream consumer counts from one API call."""
        if not self.running or not self._api_url:
            self._consumer_counts = {}
            self._consumer_total = 0
            self._consumer_last_refresh = time.monotonic()
            return {}
        client = await self._get_client()
        try:
            resp = await client.get(
                f"{self._api_url}/api/streams",
                timeout=_CONSUMER_REFRESH_TIMEOUT_SECONDS,
            )
            if resp.status_code != 200:
                return dict(self._consumer_counts)
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 - observability is best effort
            logger.debug("Consumer count refresh failed: %s", exc)
            return dict(self._consumer_counts)
        counts = parse_consumer_counts(payload)
        self._consumer_counts = counts
        self._consumer_total = sum(counts.values())
        self._consumer_last_refresh = time.monotonic()
        return dict(counts)

    def consumer_status(self) -> dict[str, Any]:
        """Return cached consumer telemetry and recovery counters."""
        return {
            "per_stream": dict(self._consumer_counts),
            "total": int(self._consumer_total),
            "stream_recycles": int(self._consumer_stream_recycles),
            "process_restarts": int(self._consumer_process_restarts),
        }

    async def _recycle_stream_locked(self, camera_id: str) -> bool:
        """Delete and re-register a wedged stream while preserving self.streams."""
        if not self.running or not self._api_url:
            return False
        source = self.streams.get(camera_id)
        if not source:
            return False
        client = await self._get_client()
        try:
            await client.delete(
                f"{self._api_url}/api/streams",
                params={"src": camera_id},
            )
        except Exception as exc:  # noqa: BLE001 - bounded recovery attempt
            self.record_stream_error(camera_id, exc)
            logger.debug("Failed to delete stream '%s' during recycle: %s", camera_id, exc)
            return False
        try:
            await self._ensure_stream_locked(camera_id, source)
        except Exception as exc:  # noqa: BLE001 - bounded recovery attempt
            self.record_stream_error(camera_id, exc)
            logger.debug("Failed to re-register stream '%s' during recycle: %s", camera_id, exc)
            return False
        return True

    async def _restart_for_consumers_locked(self, now: float) -> None:
        """Restart the embedded go2rtc process and reset cached consumer state."""
        await self._restart_process_locked()
        self._consumer_counts = {}
        self._consumer_total = 0
        self._consumer_high_streak.clear()
        self._consumer_last_refresh = now
        self._last_process_restart_at = now
        self._consumer_process_restarts += 1
        logger.warning(
            "Embedded go2rtc restarted after high consumer count (restart #%d)",
            self._consumer_process_restarts,
        )

    async def check_stream_consumers(self) -> dict[str, Any]:
        """Refresh consumer counts and perform one bounded, rate-limited recovery."""
        async with self._maintenance_lock:
            counts = await self.refresh_consumer_counts()
            now = time.monotonic()
            for name in list(self._consumer_high_streak):
                if name not in counts:
                    self._consumer_high_streak.pop(name, None)
            for name, count in counts.items():
                if count >= MAX_STREAM_CONSUMERS:
                    self._consumer_high_streak[name] = self._consumer_high_streak.get(name, 0) + 1
                else:
                    self._consumer_high_streak[name] = 0

            if not self.running:
                return self.consumer_status()

            if self._consumer_total >= MAX_TOTAL_CONSUMERS:
                last_restart = self._last_process_restart_at
                if (
                    last_restart is None
                    or now >= last_restart + self.process_restart_cooldown_seconds
                ):
                    async with self._lock:
                        try:
                            await self._restart_for_consumers_locked(now)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - loop must survive
                            self._log_consumer_warning(
                                "process_restart",
                                self.process_restart_cooldown_seconds,
                                "Failed to restart embedded go2rtc for consumer recovery: %s",
                                exc,
                            )
                    return self.consumer_status()
                self._log_consumer_warning(
                    "process_restart",
                    self.process_restart_cooldown_seconds,
                    "Embedded go2rtc has %d consumers; restart cooldown is active",
                    self._consumer_total,
                )
                return self.consumer_status()

            candidate: str | None = None
            for name, streak in self._consumer_high_streak.items():
                if streak < CONSUMER_SUSTAINED_CHECKS:
                    continue
                until = self._stream_recycle_until.get(name)
                if until is not None and now < until:
                    continue
                if name not in self.streams:
                    continue
                candidate = name
                break
            if candidate is not None:
                async with self._lock:
                    try:
                        recycled = await self._recycle_stream_locked(candidate)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - loop must survive
                        recycled = False
                        logger.debug("Stream recycle failed for '%s': %s", candidate, exc)
                if recycled:
                    self._stream_recycle_until[candidate] = (
                        now + self.stream_recycle_cooldown_seconds
                    )
                    self._consumer_stream_recycles += 1
                    self._consumer_high_streak[candidate] = 0
                    self._consumer_counts.pop(candidate, None)
                    self._consumer_total = max(0, sum(self._consumer_counts.values()))
                    logger.warning(
                        "Recycled go2rtc stream '%s' after high consumer count (recycle #%d)",
                        candidate,
                        self._consumer_stream_recycles,
                    )
                else:
                    self._log_consumer_warning(
                        f"stream_recycle:{candidate}",
                        self.stream_recycle_cooldown_seconds,
                        "Failed to recycle go2rtc stream '%s' after high consumer count",
                        candidate,
                    )
            return self.consumer_status()

    async def check_rtsp_port_recovery(self, now: float | None = None) -> bool:
        """Re-probe the preferred RTSP port and rebind once when it becomes free."""
        async with self._maintenance_lock:
            current = time.monotonic() if now is None else float(now)
            if not self._rtsp_recovery_pending():
                return False
            if self._rtsp_recovery_next_at is None:
                self._rtsp_recovery_next_at = current + RTSP_PORT_RECOVERY_BASE_SECONDS
                return False
            if current < self._rtsp_recovery_next_at:
                return False
            if not self._is_loopback_port_free(self.requested_rtsp_port):
                self.rtsp_port_recovery_attempts += 1
                self._rtsp_recovery_next_at = current + self._rtsp_recovery_delay(
                    self.rtsp_port_recovery_attempts
                )
                logger.debug(
                    "Preferred RTSP port 127.0.0.1:%s still busy; retrying in %.1fs",
                    self.requested_rtsp_port,
                    self._rtsp_recovery_next_at - current,
                )
                return False
            async with self._lock:
                if not self._rtsp_recovery_pending():
                    return False
                if not self._is_loopback_port_free(self.requested_rtsp_port):
                    self.rtsp_port_recovery_attempts += 1
                    self._rtsp_recovery_next_at = current + self._rtsp_recovery_delay(
                        self.rtsp_port_recovery_attempts
                    )
                    return False
                try:
                    await self._restart_process_locked()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - maintenance must survive
                    self.rtsp_port_recovery_attempts += 1
                    self._rtsp_recovery_next_at = current + self._rtsp_recovery_delay(
                        self.rtsp_port_recovery_attempts
                    )
                    self._log_consumer_warning(
                        "rtsp_port_recovery",
                        self._rtsp_recovery_delay(self.rtsp_port_recovery_attempts),
                        "Failed to rebind embedded go2rtc to preferred RTSP port: %s",
                        exc,
                    )
                    return False
                if self._rtsp_recovery_pending():
                    self.rtsp_port_recovery_attempts += 1
                    self._rtsp_recovery_next_at = current + self._rtsp_recovery_delay(
                        self.rtsp_port_recovery_attempts
                    )
                    self._log_consumer_warning(
                        "rtsp_port_recovery",
                        self._rtsp_recovery_delay(self.rtsp_port_recovery_attempts),
                        "Embedded go2rtc did not bind preferred RTSP port 127.0.0.1:%s; "
                        "still on 127.0.0.1:%s (%s)",
                        self.requested_rtsp_port,
                        self.rtsp_port,
                        self.rtsp_port_source,
                    )
                    return False
                self.rtsp_port_recovery_attempts = 0
                self._rtsp_recovery_next_at = None
                self.rtsp_port_rebinds += 1
                self._consumer_counts = {}
                self._consumer_total = 0
                self._consumer_last_refresh = current
                self._consumer_high_streak.clear()
                logger.info(
                    "Embedded go2rtc rebound to preferred RTSP port 127.0.0.1:%s (rebind #%d)",
                    self.rtsp_port,
                    self.rtsp_port_rebinds,
                )
                return True

    def start_maintenance(self) -> None:
        """Start the single consumer-maintenance task (idempotent)."""
        task = self._maintenance_task
        if task is not None and not task.done():
            return
        self._maintenance_stop.clear()
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())

    async def stop_maintenance(self) -> None:
        """Cancel and await the consumer-maintenance task."""
        self._maintenance_stop.set()
        task, self._maintenance_task = self._maintenance_task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _maintenance_loop(self) -> None:
        interval = max(0.05, float(self.consumer_maintenance_interval))
        while not self._maintenance_stop.is_set():
            try:
                await self.check_stream_consumers()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - maintenance must not die
                self._log_consumer_warning(
                    "maintenance_loop",
                    interval,
                    "Consumer maintenance check failed: %s",
                    exc,
                )
            try:
                await self.check_rtsp_port_recovery()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - maintenance must not die
                self._log_consumer_warning(
                    "rtsp_port_recovery_loop",
                    interval,
                    "RTSP port recovery check failed: %s",
                    exc,
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._maintenance_stop.wait(), timeout=interval)

    # ------------------------------------------------------------------
    # Stream management
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_stream_args(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
        camera_id: Any = kwargs.get("camera_id")
        source: Any = kwargs.get("source") or kwargs.get("url") or kwargs.get("stream_url")
        if len(args) > 0 and isinstance(args[0], str):
            camera_id = args[0]
        elif len(args) > 0 and isinstance(args[0], dict):
            camera_id = args[0].get("camera_id") or args[0].get("id")
            source = source or args[0].get("source") or args[0].get("url")
        if len(args) > 1 and isinstance(args[1], str):
            source = args[1]
        return (str(camera_id) if camera_id else None, str(source) if source else None)

    async def _register_via_config_locked(self, camera_id: str, source: str) -> None:
        self.streams[camera_id] = source
        await self._restart_process_locked()
        if not await self._stream_exists(camera_id):
            raise MediaCaptureError(
                f"go2rtc did not register stream '{camera_id}' after config reload"
            )

    async def _ensure_stream_locked(self, camera_id: str, source: str) -> None:
        if self.streams.get(camera_id) == source:
            if await self._stream_exists(camera_id):
                return
            logger.info("go2rtc dropped stream '%s'; re-registering", camera_id)
        if source.startswith("exec:"):
            await self._register_via_config_locked(camera_id, source)
            return
        client = await self._get_client()
        resp = await client.put(
            f"{self._api_url}/api/streams",
            params={"name": camera_id, "src": source},
        )
        if resp.status_code == 400 and "insecure producer" in resp.text:
            await self._register_via_config_locked(camera_id, source)
            return
        # go2rtc 1.9.x can return 400 while still adding the stream because of a
        # response-serialization quirk; confirm against the live stream map.
        if resp.status_code not in (200, 201, 204, 400):
            raise MediaCaptureError(
                f"go2rtc rejected stream '{camera_id}' (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        if not await self._stream_exists(camera_id):
            raise MediaCaptureError(
                f"go2rtc did not register stream '{camera_id}' "
                f"(HTTP {resp.status_code}): {resp.text[:200]}"
            )
        self.streams[camera_id] = source

    async def _stream_exists(self, camera_id: str) -> bool:
        client = await self._get_client()
        resp = await client.get(f"{self._api_url}/api/streams")
        if resp.status_code != 200:
            return False
        try:
            data = resp.json()
        except ValueError:
            return False
        return isinstance(data, dict) and camera_id in data

    async def stream_codecs(self, camera_id: str) -> list[str]:
        """Return video codec names go2rtc reports for a stream's producers."""
        client = await self._get_client()
        resp = await client.get(f"{self._api_url}/api/streams", params={"src": str(camera_id)})
        if resp.status_code != 200:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        if isinstance(data, dict) and "producers" not in data and str(camera_id) in data:
            data = data[str(camera_id)]
        codecs: list[str] = []
        producers = data.get("producers") if isinstance(data, dict) else None
        for producer in producers or []:
            if not isinstance(producer, dict):
                continue
            entries: list[Any] = list(producer.get("medias") or []) + list(
                producer.get("codecs") or []
            )
            for entry in entries:
                text = entry if isinstance(entry, str) else str(entry)
                lowered = text.lower()
                if isinstance(entry, str) and lowered.lstrip().startswith(("audio", "application")):
                    continue
                if isinstance(entry, str):
                    # e.g. "video, recvonly, H264, H265" or "H264/90000"
                    for token in text.replace("/", ",").split(","):
                        name = token.strip().upper()
                        if name in _VIDEO_CODECS:
                            codecs.append(name)
                elif isinstance(entry, dict):
                    kind = str(entry.get("media") or entry.get("kind") or "video").lower()
                    name = str(entry.get("codec_name") or "").upper()
                    if kind == "video" and name in _VIDEO_CODECS:
                        codecs.append(name)
        codecs = list(dict.fromkeys(codecs))
        self._stream_health.setdefault(str(camera_id), {})["codecs"] = codecs
        return codecs

    async def has_h264(self, camera_id: str) -> bool:
        """True only if go2rtc serves an H264 video codec; warns otherwise."""
        codecs = await self.stream_codecs(camera_id)
        if "H264" in codecs:
            return True
        logger.warning("Stream '%s' does not serve H264 (codecs=%s)", camera_id, codecs)
        return False

    async def ensure_h264_transcode(self, camera_id: str) -> bool:
        """Add an ffmpeg H.264 transcoding producer when a stream does not serve H264."""
        cam_id = str(camera_id)
        codecs = await self.stream_codecs(cam_id)
        if "H264" in codecs:
            return False
        source = self.streams.get(cam_id)
        if not source:
            return False
        raw_cam_id = f"{cam_id}_raw"
        transcode_src = (
            f"ffmpeg:{raw_cam_id}#video=h264#audio=aac"
            "#raw=-probesize 5000000 -analyzeduration 5000000"
        )
        client = await self._get_client()
        raw_resp = await client.put(
            f"{self._api_url}/api/streams",
            params={"name": raw_cam_id, "src": source},
        )
        if raw_resp.status_code not in (200, 201, 204, 400):
            raise MediaCaptureError(
                f"go2rtc rejected raw stream for '{cam_id}' "
                f"(HTTP {raw_resp.status_code}): {raw_resp.text[:200]}"
            )
        resp = await client.put(
            f"{self._api_url}/api/streams",
            params={"name": cam_id, "src": transcode_src},
        )
        if resp.status_code not in (200, 201, 204, 400):
            raise MediaCaptureError(
                f"go2rtc rejected H264 transcode for '{cam_id}' "
                f"(HTTP {resp.status_code}): {resp.text[:200]}"
            )
        return True

    async def ensure_stream(
        self, camera_id: str, source: str | None = None, force: bool = False
    ) -> None:
        """Register or update a camera stream, starting go2rtc when needed.

        Repeat registrations inside a failure cooldown are skipped (unless
        ``force``) so an unreachable producer such as ``office_cam`` cannot spam
        go2rtc's log with a discovery-timeout retry on every live request.
        """
        cam_id = str(camera_id)
        if not source:
            source = self.streams.get(cam_id)
        if not source:
            raise MediaCaptureError(f"No stream source configured for camera '{camera_id}'")
        next_retry = self._next_retry.get(cam_id)
        if not force and next_retry is not None and time.monotonic() < next_retry:
            last_log = self._last_cooldown_log.get(cam_id, 0.0)
            if time.monotonic() - last_log >= max(1.0, self.retry_after(cam_id)):
                logger.debug(
                    "Stream '%s' is cooling down for %.1fs; skipping re-registration",
                    cam_id,
                    self.retry_after(cam_id),
                )
                self._last_cooldown_log[cam_id] = time.monotonic()
            return
        async with self._lock:
            if not self.running:
                await self._start_process()
            await self._ensure_stream_locked(cam_id, str(source))
        # A successful (re)registration clears any previous failure cooldown.
        self._clear_stream_failure(cam_id)

    async def recycle_stream(self, camera_id: str) -> bool:
        """Delete and re-register a camera stream, single-flight under self._lock."""
        cam_id = str(camera_id)
        source = self.streams.get(cam_id)
        if not source or not self.running:
            return False
        async with self._lock:
            source = self.streams.get(cam_id)
            if not source or not self.running or not self._api_url:
                return False
            try:
                now = time.monotonic()
                until = self._stream_recycle_until.get(cam_id)
                if until is not None and now < until:
                    await self._ensure_stream_locked(cam_id, source)
                else:
                    if not await self._recycle_stream_locked(cam_id):
                        return False
                    self._stream_recycle_until[cam_id] = now + self.stream_recycle_cooldown_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - bounded recovery attempt
                self.record_stream_error(cam_id, exc)
                return False
            self._clear_stream_failure(cam_id)
            return True

    async def probe_stream(self, camera_id: str) -> bool:
        """Probe one stream, re-registering it if go2rtc dropped it, under self._lock."""
        cam_id = str(camera_id)
        source = self.streams.get(cam_id)
        if not source or not self.running:
            return False
        async with self._lock:
            source = self.streams.get(cam_id)
            if not source or not self.running or not self._api_url:
                return False
            try:
                await self._ensure_stream_locked(cam_id, source)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - bounded recovery attempt
                self.record_stream_error(cam_id, exc)
                return False
            self._clear_stream_failure(cam_id)
            return True

    async def ensure_h264_stream(self, camera_id: Any, source: Any = None) -> None:
        """Register (or update) a transcoded H.264 stream for a camera.

        The stream is registered under ``{camera_id}_h264`` with source
        ``ffmpeg:{camera_id}#video=h264#audio=aac``. Delegates to
        :meth:`ensure_stream` so idempotency and re-registration semantics are
        preserved.
        """
        normalized = str(camera_id)
        if shutil.which("ffmpeg") is None:
            raise Go2RtcUnavailableError(
                "ffmpeg binary not found; cannot register H.264 transcoded stream "
                f"for camera '{normalized}'"
            )
        h264_name = f"{normalized}_h264"
        h264_source = f"ffmpeg:{normalized}#video=h264#audio=aac"
        await self.ensure_stream(h264_name, h264_source)

    # Compatibility aliases for H.264 transcoding helpers.
    async def ensure_transcoded_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def register_h264_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def register_transcoded_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def start_h264_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def create_h264_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def add_h264_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def ensure_ring_h264_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def transcode_stream(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def ensure_h264(self, *args: Any, **kwargs: Any) -> None:
        camera_id = kwargs.get("camera_id", args[0] if args else None)
        await self.ensure_h264_stream(camera_id, kwargs.get("source"))

    async def remove_stream(self, camera_id: str) -> None:
        """Remove a stream from go2rtc; unknown streams are a clean no-op."""
        async with self._lock:
            self.streams.pop(str(camera_id), None)
            if not self.running:
                return
            client = await self._get_client()
            try:
                await client.delete(f"{self._api_url}/api/streams", params={"src": str(camera_id)})
            except Exception as exc:
                logger.warning(
                    "Failed to remove go2rtc stream '%s' during cleanup: %s",
                    camera_id,
                    exc,
                )

    # Compatibility aliases used by the previous scaffold and application code.
    async def start_stream(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await self.start(*args, **kwargs)

    async def start_camera(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await self.start(*args, **kwargs)

    async def run(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await self.start(*args, **kwargs)

    async def stop_stream(self, camera_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return await self.stop(camera_id=camera_id, **kwargs)

    async def stop_camera(self, camera_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return await self.stop(camera_id=camera_id, **kwargs)

    async def configure(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        camera_id, source = self._extract_stream_args(*args, **kwargs)
        if camera_id and source:
            await self.ensure_stream(camera_id, source)
        return self._stream_status(camera_id) if camera_id else await self.status()

    async def configure_stream(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await self.configure(*args, **kwargs)

    async def set_config(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await self.configure(*args, **kwargs)

    async def is_running(self, camera_id: str | None = None, **kwargs: Any) -> bool:
        camera_id = camera_id or kwargs.get("camera_id")
        if camera_id:
            return self.running and str(camera_id) in self.streams
        return self.running

    # ------------------------------------------------------------------
    # Media
    # ------------------------------------------------------------------
    async def _request_media(
        self, path: str, params: dict[str, Any], *, error_context: str
    ) -> bytes:
        if not self.running:
            await self.ensure_stream(str(params.get("src") or ""))
        client = await self._get_client()
        try:
            resp = await client.get(
                f"{self._api_url}{path}",
                params=params,
                timeout=max(self._timeout(), 30.0),
            )
        except Exception as exc:  # noqa: BLE001 - normalized to media error
            raise MediaCaptureError(f"{error_context} failed: {exc}") from exc
        if resp.status_code != 200 or not resp.content:
            raise MediaCaptureError(
                f"{error_context} failed (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        return resp.content

    async def frame(self, camera_id: str) -> bytes:
        """Capture a JPEG frame from a go2rtc stream.

        A capture failure first tries to repair a stream go2rtc dropped while
        the process is still alive; only a repaired stream earns one retry
        before the original error is recorded and re-raised.
        """
        cam_id = str(camera_id)
        try:
            return await self._capture_jpeg(cam_id)
        except MediaCaptureError as exc:
            if not await self._reregister_missing_stream(cam_id):
                self.record_stream_error(cam_id, exc)
                raise
        try:
            return await self._capture_jpeg(cam_id)
        except MediaCaptureError as exc:
            self.record_stream_error(cam_id, exc)
            raise

    async def _capture_jpeg(self, camera_id: str) -> bytes:
        """Capture and validate one JPEG frame, clearing any stream failure."""
        content = await self._request_media(
            "/api/frame.jpeg", {"src": camera_id}, error_context="Snapshot"
        )
        if not content.startswith(_JPEG_MAGIC):
            raise MediaCaptureError(
                f"Snapshot for '{camera_id}' is not a JPEG ({len(content)} bytes)"
            )
        self._clear_stream_failure(camera_id)
        return content

    async def _reregister_missing_stream(self, camera_id: str) -> bool:
        """Re-register a stream go2rtc dropped while the process is still alive.

        Returns ``True`` only when a genuinely missing stream was re-registered
        and the caller may retry the capture once. A running process with a
        healthy stream, a stored reconnect cooldown, no known source, or an
        unreachable go2rtc API all return ``False`` so the bounded retry never
        masks a real outage.
        """
        cam_id = str(camera_id)
        try:
            if not self.running:
                return False
            if self.retry_after(cam_id) > 0:
                return False
            source = self.streams.get(cam_id)
            if not source:
                return False
            if await self._stream_exists(cam_id):
                return False
            await self.ensure_stream(cam_id, source)
        except (MediaCaptureError, httpx.HTTPError, OSError):
            return False
        return True

    async def negotiate_consumer(self, camera_id: str) -> None:
        """Prime an on-demand stream by forcing a frame/keyframe capture.

        Calls :meth:`frame` (``/api/frame.jpeg``) which makes go2rtc negotiate
        the producer and cache SPS/picture dimensions. Best-effort callers may
        suppress :class:`MediaCaptureError`; the prime never fabricates media.
        """
        await self.frame(str(camera_id))

    async def clip(self, camera_id: str, duration_seconds: float, retries: int = 3) -> bytes:
        """Record an MP4 clip, retrying with consumer priming on header-only output."""
        cam_id = str(camera_id)
        params: dict[str, Any] = {
            "src": cam_id,
            "duration": max(1, int(round(duration_seconds))),
        }
        if resolve_record_audio(cam_id, self.config):
            params["mp4"] = "all"
        attempts = max(1, int(retries))
        last_error: MediaCaptureError | None = None
        for attempt in range(1, attempts + 1):
            try:
                content = await self._request_media("/api/stream.mp4", params, error_context="Clip")
                if _MP4_FTYP not in content[:64]:
                    raise MediaCaptureError(
                        f"Clip for '{cam_id}' is not an MP4 ({len(content)} bytes)"
                    )
                if _MP4_MDAT not in content:
                    raise MediaCaptureError(
                        f"Clip for '{cam_id}' contains no media samples ({len(content)} bytes); "
                        "the source produced no frames"
                    )
                self._clear_stream_failure(cam_id)
                return content
            except MediaCaptureError as exc:
                last_error = exc
                self.record_stream_error(cam_id, exc)
                if attempt < attempts:
                    with contextlib.suppress(MediaCaptureError):
                        await self.negotiate_consumer(cam_id)
                    await asyncio.sleep(0.1 * attempt)
        raise (
            last_error
            if last_error is not None
            else MediaCaptureError(f"Clip for '{cam_id}' failed")
        )

    # ------------------------------------------------------------------
    # Stream health / reconnect backoff
    # ------------------------------------------------------------------
    def _backoff_base(self, camera_id: str) -> float:
        """Return the configured reconnect backoff base for a camera's provider."""
        provider: str | None = None
        for camera in getattr(self.config, "cameras", None) or []:
            if str(getattr(camera, "id", "")) == str(camera_id):
                provider = getattr(camera, "native_provider", None)
                break
        provider_cfg = getattr(self.config, str(provider), None) if provider else None
        value = getattr(provider_cfg, "stream_reconnect_backoff_seconds", None)
        if isinstance(value, (int, float)):
            return max(0.0, float(value))
        return _DEFAULT_RECONNECT_BACKOFF

    def _clear_stream_failure(self, camera_id: str) -> None:
        cam_id = str(camera_id)
        self._next_retry.pop(cam_id, None)
        self._last_cooldown_log.pop(cam_id, None)
        health = self._stream_health.setdefault(cam_id, {})
        health["consecutive_failures"] = 0
        health["last_error"] = None
        health["retry_after_seconds"] = 0.0

    def record_stream_error(self, camera_id: str, error: Any) -> None:
        """Record a redacted stream error and schedule exponential reconnect backoff."""
        cam_id = str(camera_id)
        health = self._stream_health.setdefault(cam_id, {})
        failures = int(health.get("consecutive_failures") or 0) + 1
        health["consecutive_failures"] = failures
        health["last_error"] = redact_error(error)
        health["last_error_at"] = datetime.now(UTC).isoformat()
        base = self._backoff_base(cam_id)
        delay = compute_reconnect_backoff(base, failures)
        health["retry_after_seconds"] = float(delay)
        self._next_retry[cam_id] = time.monotonic() + delay

    def retry_after(self, camera_id: str) -> float:
        """Seconds remaining before a camera may be re-registered (0 when clear)."""
        next_retry = self._next_retry.get(str(camera_id))
        if next_retry is None:
            return 0.0
        return float(max(0.0, next_retry - time.monotonic()))

    def _tail_log_lines(self) -> list[str]:
        """Return at most the last 200 lines of the embedded go2rtc log."""
        path = self.runtime_dir / "go2rtc.log"
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                return handle.readlines()[-_LOG_TAIL_LINES:]
        except (OSError, ValueError):
            return []

    def _log_error_for(self, camera_id: str) -> str | None:
        cam_id = str(camera_id)
        for line in reversed(self._tail_log_lines()):
            if _ERROR_LOG_KEY not in line and cam_id not in line:
                continue
            match = re.search(r'error="([^"]*)"', line)
            detail = match.group(1) if match else line.strip()
            if (
                detail
                and cam_id in line
                and (
                    _ERROR_DISCOVERY_TIMEOUT in detail.lower()
                    or _ERROR_CONNECT_FAILED in detail.lower()
                    or _ERROR_LOG_KEY in line
                )
            ):
                return detail
        return None

    def _classify_error(self, camera_id: str, error: str | None = None) -> str:
        cam_id = str(camera_id)
        text = (error or "").lower()
        log_error = self._log_error_for(cam_id)
        if log_error:
            text = f"{text} {log_error}".lower()
        # Missing identity fields reported by source verification.
        if "missing" in text and _ERROR_SOURCE_RE.search(text):
            return "source_error"
        if _ERROR_DISCOVERY_TIMEOUT in text or _ERROR_CONNECT_FAILED in text:
            return "unreachable"
        if _HTTP_406_RE.search(text) or any(marker in text for marker in _ERROR_AUTHZ):
            return "auth"
        health = self._stream_health.get(cam_id, {})
        if text and not health.get("codecs"):
            return "no_media"
        return "unknown"

    def stream_health(self, camera_id: str) -> dict[str, Any]:
        """Return a redacted, actionable health snapshot for one camera."""
        cam_id = str(camera_id)
        health = self._stream_health.get(cam_id, {})
        log_error = self._log_error_for(cam_id)
        raw_error = health.get("last_error") or log_error
        error = redact_error(raw_error) if raw_error else None
        classification = self._classify_error(cam_id, raw_error) if raw_error else "unknown"
        failures = int(health.get("consecutive_failures") or 0)
        if classification == "unreachable" or (classification == "no_media" and failures):
            status = "unavailable"
        elif failures:
            status = "degraded"
        else:
            status = "ok"
        recommendation = None
        if status != "ok":
            recommendation = (
                "Verify native discovery for this camera, check device power/network "
                "reachability, set a per-camera stream_url override, or try "
                "wyze.stream_dtls=false."
            )
        return {
            "camera_id": cam_id,
            "source": redact_error(self.streams.get(cam_id)),
            "codecs": list(health.get("codecs") or []),
            "status": status,
            "classification": classification,
            "error": error,
            "consecutive_failures": failures,
            "retry_after_seconds": float(
                health.get("retry_after_seconds") or self.retry_after(cam_id)
            ),
            "consumers": int(self._consumer_counts.get(cam_id, 0)),
            "recommendation": recommendation,
        }

    async def capture_snapshot(self, camera_id: str) -> str:
        """Write a validated JPEG snapshot to a temporary file and return its path."""
        content = await self.frame(camera_id)
        fd, path = tempfile.mkstemp(suffix=".jpg", prefix="lookout-native-")
        os.close(fd)
        Path(path).write_bytes(content)
        return path

    async def record_clip(self, camera_id: str, duration_seconds: float) -> str:
        """Write a validated MP4 clip to a temporary file and return its path."""
        content = await self.clip(camera_id, duration_seconds)
        fd, path = tempfile.mkstemp(suffix=".mp4", prefix="lookout-native-")
        os.close(fd)
        Path(path).write_bytes(content)
        return path

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _stream_status(self, camera_id: str | None = None) -> dict[str, Any]:
        if camera_id is not None:
            return {
                "camera_id": str(camera_id),
                "source": self.streams.get(str(camera_id)),
                "running": self.running,
            }
        return {
            "camera_id": None,
            "running": self.running,
            "streams": dict(self.streams),
        }

    async def status(self, camera_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """Return a snapshot of the manager and its registered streams."""
        camera_id = camera_id or kwargs.get("camera_id")
        base: dict[str, Any] = {
            "running": self.running,
            "api_url": self._api_url,
            "streams": dict(self.streams),
            "binary": self.binary_path,
            "error": self.last_error,
        }
        base.update(rtsp_diagnostics(self))
        base.update(consumer_diagnostics(self))
        if self.running:
            with contextlib.suppress(Exception):
                client = await self._get_client()
                resp = await client.get(f"{self._api_url}/api/streams")
                if resp.status_code == 200 and isinstance(resp.json(), dict):
                    base["active_streams"] = sorted(resp.json().keys())
        if camera_id:
            base["camera_id"] = str(camera_id)
            base["camera_running"] = str(camera_id) in self.streams
        return base

    async def get_status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        camera_id = args[0] if args and isinstance(args[0], str) else kwargs.get("camera_id")
        return await self.status(camera_id)


class NativeAwareRecorder(VideoRecorderPort):
    """Route media capture to the adapter that owns each camera's provider."""

    def __init__(
        self,
        config: Any | None = None,
        wyze: VideoRecorderPort | None = None,
        ring: VideoRecorderPort | None = None,
        fallback: VideoRecorderPort | None = None,
    ) -> None:
        self.config = config
        self.wyze = wyze
        self.ring = ring
        self.fallback = fallback

    def _provider(self, camera_id: str) -> str | None:
        cameras = getattr(self.config, "cameras", None) or []
        for camera in cameras:
            if str(getattr(camera, "id", "")) == str(camera_id):
                return getattr(camera, "native_provider", None)
        return None

    def _pick(self, camera_id: str) -> VideoRecorderPort:
        provider = (self._provider(camera_id) or "").lower()
        if provider == "wyze" and self.wyze is not None:
            return self.wyze
        if provider == "ring" and self.ring is not None:
            return self.ring
        if self.fallback is not None:
            return self.fallback
        raise MediaCaptureError(
            f"No recorder available for camera '{camera_id}' (provider={provider or 'unknown'})"
        )

    async def capture_snapshot(self, camera_id: str) -> str:
        return await self._pick(camera_id).capture_snapshot(camera_id)

    async def record_clip(self, camera_id: str, duration_seconds: float) -> str:
        return await self._pick(camera_id).record_clip(camera_id, duration_seconds)
