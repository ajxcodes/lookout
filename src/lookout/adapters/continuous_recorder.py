"""Supervised continuous recorder: one FFmpeg subprocess per camera into shared pool."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.subprocess_utils import terminate_and_reap
from lookout.config.schema import ContinuousRecordingConfig, TranscodeConfig, resolve_record_audio

logger = logging.getLogger(__name__)

_DEFAULT_STDERR_DRAIN_TIMEOUT_SECONDS = 5.0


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

        self.health_check_seconds = float(kwargs.get("health_check_seconds", 10.0))
        self.stderr_drain_timeout = max(
            0.0,
            float(kwargs.get("stderr_drain_timeout", _DEFAULT_STDERR_DRAIN_TIMEOUT_SECONDS)),
        )
        self.on_preload_change: PreloadCallback | None = kwargs.get("on_preload_change")

        # Optional config path for persistence (not required here).
        self.config_path = kwargs.get("config_path")

        # Runtime state.
        self._stop_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._processes: dict[str, Any] = {}
        self._state: dict[str, dict[str, Any]] = {}
        self._healthy_ids: set[str] = set()
        self.restart_count: int = 0
        self.backoff_seconds: int = 1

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
            return (
                False,
                "Ring continuous recording is unsupported: Ring live bridge sessions "
                "are on-demand and cannot be continuously segmented safely.",
            )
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
            if self._effective_enabled(cam) or per is not None:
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
            "restart_count": 0,
            "backoff_seconds": 1,
        }

    def _is_ring_id(self, camera_id: str) -> bool:
        cam = self._camera_by_id(camera_id)
        return bool(cam is not None and self._is_ring(cam))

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

    # ------------------------------------------------------------------
    # FFmpeg command
    # ------------------------------------------------------------------
    def build_ffmpeg_command(self, camera_id: Any, **kwargs: Any) -> list[str]:
        cid = str(camera_id)
        port = int(kwargs.get("native_rtsp_port", self.native_rtsp_port))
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
                output,
            ]
        )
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
    ) -> None:
        state = self._state.setdefault(
            camera_id,
            self._new_state(camera_id, enabled=False, supported=False, unsupported_reason=None),
        )
        state["state"] = "unhealthy"
        state["running"] = False
        state["healthy"] = False
        state["last_error"] = error
        if state.get("enabled") and state.get("supported"):
            logger.warning("Continuous recording unhealthy for camera %s: %s", camera_id, error)
        self._healthy_ids.discard(camera_id)
        self._refresh_segment_stats(camera_id)
        await terminate_and_reap(terminate_proc, cleanup_group=True)
        self._processes.pop(camera_id, None)
        await self._notify_preload_change()

    async def _wait_for_first_segment(self, camera_id: str, proc: Any) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, self.health_check_seconds)
        poll = 0.5
        while True:
            if self._stop_event.is_set():
                return False
            self._refresh_segment_stats(camera_id)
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

        state["state"] = "starting"
        state["enabled"] = True
        state["supported"] = True
        state["unsupported_reason"] = None
        state["last_error"] = None
        state["running"] = False

        proc: Any | None = None
        stderr_tail_task: asyncio.Task[str] | None = None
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
            self._processes[cid] = proc
            state["running"] = True
            state["last_error"] = None

            if getattr(proc, "stderr", None) is not None:
                stderr_tail_task = asyncio.create_task(self._read_stderr_tail(proc))

            # Startup health check: require a real segment file to appear.
            healthy = await self._wait_for_first_segment(cid, proc)
            if self._stop_event.is_set():
                if stderr_tail_task is not None:
                    stderr_tail_task.cancel()
                    with contextlib.suppress(Exception):
                        await stderr_tail_task
                await terminate_and_reap(proc, cleanup_group=True)
                self._processes.pop(cid, None)
                state["running"] = False
                return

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
                await self._mark_unhealthy(cid, error=err, terminate_proc=proc)
                return

            # Healthy: real segment observed.
            state["state"] = "recording"
            state["running"] = True
            state["healthy"] = True
            state["last_error"] = None
            self._set_healthy(cid, True)
            self._refresh_segment_stats(cid)
            await self._notify_preload_change()

            # Wait for process exit. No auto-restart (prevents retry/live-session loops).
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

            if self._stop_event.is_set():
                return

            rc = self._exit_code(proc)
            if rc is not None:
                err = f"ffmpeg exited with code {rc}"
            else:
                err = "ffmpeg exited unexpectedly"
            if stderr_tail:
                err = f"{err}: {stderr_tail}"
            # Refresh stats in case a final segment landed.
            self._refresh_segment_stats(cid)
            await self._mark_unhealthy(cid, error=err, terminate_proc=proc)
            return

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
            # Spawn/start failure: report and do not auto-restart.
            if stderr_tail_task is not None:
                stderr_tail_task.cancel()
                with contextlib.suppress(Exception):
                    await stderr_tail_task
            await self._mark_unhealthy(cid, error=str(exc), terminate_proc=proc)
            return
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
            elif not enabled:
                # Disabled cameras are omitted from status by default; keep state minimal.
                state["state"] = "disabled"
                state["healthy"] = False
                state["running"] = False

        for cam in self._recorded_cameras():
            cid = self._camera_id(cam)
            if cid in self._tasks and not self._tasks[cid].done():
                continue
            self._tasks[cid] = asyncio.create_task(self._supervise(cam))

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
            if enabled and not supported:
                state["state"] = "unsupported"
                state["last_error"] = reason
            return
        cid = str(camera_id)
        self._refresh_camera_set()
        if cid in self._tasks and not self._tasks[cid].done():
            return
        self._tasks[cid] = asyncio.create_task(self._supervise(cam))

    async def ensure_camera(self, camera_id: Any, *args: Any, **kwargs: Any) -> None:
        await self.start_camera(camera_id, *args, **kwargs)

    async def ensure_cameras(self, *args: Any, **kwargs: Any) -> None:
        await self.start(*args, **kwargs)

    def _find_camera(self, camera_id: Any) -> Any | None:
        cid = str(camera_id)
        for cam in self.cameras:
            if self._camera_id(cam) == cid:
                return cam
        return None

    async def stop(self, *args: Any, **kwargs: Any) -> None:
        self._stop_event.set()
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
        for state in self._state.values():
            if state.get("running"):
                state["running"] = False
            if state.get("state") == "recording":
                state["state"] = "stopped"
                state["healthy"] = False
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
            # Report only explicit opt-ins and inherited-on supported cameras.
            # Explicitly opted-out cameras (per False) and disabled inherited
            # cameras (per None, not effectively enabled) are omitted.
            if per is False:
                continue
            if per is None and not self._effective_enabled(cam):
                continue
            entry = dict(st)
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
