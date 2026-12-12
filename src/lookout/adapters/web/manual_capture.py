"""Server-side orchestration for manual snapshot and clip capture.

The domain stays transport-neutral: this adapter owns buffer/on-demand capture,
unique durable media, event persistence, and the SSE broadcast. It never writes
the rolling ``snapshots/<camera>.jpg`` cache and never sends notifications.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lookout.adapters.web.broadcast import SSEBroadcastHub
from lookout.config.schema import CameraConfig, LookoutConfig
from lookout.domain.errors import CaptureFailedError
from lookout.domain.frame_window import TimeWindow, WindowPolicy, resolve_window
from lookout.domain.models import CameraEvent, DetectionMetrics, EventCategory, ThreatLevel
from lookout.ports.egress import EventRepositoryPort

logger = logging.getLogger(__name__)

_JPEG_MAGIC = b"\xff\xd8"
_DEFAULT_DURATION = 10.0
_MIN_DURATION = 1.0
_MAX_DURATION = 60.0
_SPAN_TOLERANCE_SECONDS = 0.5
_RECENT_EVENT_LIMIT = 50


def _now_anchor_kwargs(function: Any) -> dict[str, Any]:
    """Opt a recorder into now-anchor mode only when it advertises the keyword.

    Signature inspection keeps the legacy double/third-party call single-shot
    and deterministic instead of relying on a ``TypeError`` retry.
    """
    if function is None:
        return {}
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return {}
    return {"anchor_is_now": True} if "anchor_is_now" in parameters else {}


@dataclass
class CaptureResult:
    """One successful manual capture and the envelope data callers need."""

    event: CameraEvent
    media_path: Path
    source: str
    window: dict[str, float] | None
    capture_type: str


class ManualCaptureService:
    """Orchestrate buffered/on-demand capture into unique durable media."""

    def __init__(
        self,
        config: LookoutConfig | None,
        repository: EventRepositoryPort,
        broadcast_hub: SSEBroadcastHub,
        media_dir: Path,
        recorder: Any = None,
        ptz_service: Any = None,
        duration_probe: Callable[[Path], float | None] | None = None,
        audio_probe: Callable[[Path], float | None] | None = None,
        record_audio: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config
        self.repository = repository
        self.broadcast_hub = broadcast_hub
        self.media_dir = Path(media_dir)
        self.recorder = recorder
        self.ptz_service = ptz_service
        self.duration_probe = duration_probe
        self.audio_probe = audio_probe
        self.record_audio = record_audio

    # ------------------------------------------------------------------
    # Public captures
    # ------------------------------------------------------------------
    async def capture_snapshot(self, camera_id: str) -> CaptureResult:
        """Capture a snapshot from the buffer, else fresh on-demand media."""
        anchor = datetime.now(UTC)
        source = "buffer"
        data: bytes | None = None
        if self.recorder is not None:
            try:
                frame = self.recorder.latest_frame(camera_id)
            except Exception as exc:  # noqa: BLE001 - buffer is best effort
                logger.debug("Buffered snapshot unavailable for %s: %s", camera_id, exc)
                frame = None
            if self._is_jpeg(frame):
                data = bytes(frame)
        if data is None:
            source = "on_demand"
            data = await self._on_demand_snapshot(camera_id)

        dest = self._write_unique(camera_id, self.media_dir / "snapshots" / "events", data)
        snapshot_uri = f"/media/snapshots/events/{dest.name}"
        event = CameraEvent(
            id=str(uuid.uuid4()),
            camera_id=camera_id,
            timestamp=anchor,
            category=EventCategory.MANUAL_CAPTURE,
            threat_level=ThreatLevel.INFO,
            summary=f"Manual snapshot on camera {camera_id}",
            metrics=DetectionMetrics(duration_seconds=0.0),
            snapshot_uri=snapshot_uri,
            metadata={
                "kind": "manual_capture",
                "manual": True,
                "capture_type": "snapshot",
                "source": source,
                "window": None,
            },
        )
        await self._save_and_broadcast(event)
        return CaptureResult(
            event=event,
            media_path=dest,
            source=source,
            window=None,
            capture_type="snapshot",
        )

    async def capture_clip(self, camera_id: str, duration: float | None = None) -> CaptureResult:
        """Capture a buffered pre/post clip, else a fresh on-demand clip."""
        camera = self._camera(camera_id)
        requested = self._requested_duration(camera, duration)
        anchor = datetime.now(UTC)
        policy = self._window_policy(self.recorder, requested)
        activity = await self._recent_activity(camera_id, anchor, policy.max_side_seconds)
        window = resolve_window(anchor, activity, policy)
        resolved_span = window.duration_seconds

        source = "buffer"
        clip_path: Path | None = None
        information: Any = None
        if self.recorder is not None:
            info_fn = getattr(self.recorder, "clip_window_info", None)
            legacy_fn = getattr(self.recorder, "clip_window", None)
            if callable(info_fn):
                try:
                    result = info_fn(
                        camera_id,
                        anchor,
                        duration=requested,
                        activity=activity,
                        wait_for_post=True,
                        **_now_anchor_kwargs(info_fn),
                    )
                    if inspect.isawaitable(result):
                        result = await result
                    candidate = self._coerce_capture_path(getattr(result, "path", None))
                    if self._valid_clip(candidate):
                        clip_path = candidate
                        information = result
                except Exception as exc:  # noqa: BLE001 - fall through to legacy
                    logger.debug("Buffered clip window unavailable for %s: %s", camera_id, exc)
            if clip_path is None and callable(legacy_fn):
                try:
                    result = legacy_fn(
                        camera_id,
                        anchor,
                        duration=requested,
                        activity=activity,
                        wait_for_post=True,
                        **_now_anchor_kwargs(legacy_fn),
                    )
                    if inspect.isawaitable(result):
                        result = await result
                    candidate = self._coerce_capture_path(result)
                    if self._valid_clip(candidate):
                        clip_path = candidate
                except Exception as exc:  # noqa: BLE001 - fall through to on-demand
                    logger.debug("Buffered clip unavailable for %s: %s", camera_id, exc)

        if clip_path is None:
            source = "on_demand"
            started_at = datetime.now(UTC)
            clip_path = await self._on_demand_clip(camera_id, requested)
            window = TimeWindow(
                start=started_at,
                end=started_at + timedelta(seconds=requested),
            )
        else:
            info_window = getattr(information, "window", None)
            if isinstance(info_window, TimeWindow):
                window = info_window

        dest = self._adopt_media(
            clip_path, self.media_dir / "events" / self._unique_name(camera_id, "mp4")
        )
        media_uri = f"/media/events/{dest.name}"

        # The persisted file is the source of truth: report the probed duration
        # and derive the window from it instead of the requested span.
        probed = await self._probe_duration(dest)
        duration_seconds = window.duration_seconds
        window_is_actual = isinstance(getattr(information, "window", None), TimeWindow)
        actual_start = window.start
        actual_end = window.end
        if probed is not None and probed > 0:
            duration_seconds = probed
            if (
                not window_is_actual
                and source == "buffer"
                and probed < window.duration_seconds - 0.05
            ):
                # A shortened encode is the tail of the requested window.
                actual_start = window.end - timedelta(seconds=probed)
            else:
                actual_start = window.start
            actual_end = actual_start + timedelta(seconds=probed)
        window_payload: dict[str, float]
        if source == "on_demand":
            # The request time is the start; report the probed span directly.
            window_payload = {"pre": 0.0, "post": duration_seconds}
        elif probed is not None:
            # ``pre + post`` is authoritative and always sums to the persisted
            # duration; a now-anchor clip never claims future media.
            pre = min(duration_seconds, max(0.0, (anchor - actual_start).total_seconds()))
            window_payload = {"pre": pre, "post": duration_seconds - pre}
        else:
            window_payload = {
                "pre": max(0.0, (anchor - actual_start).total_seconds()),
                "post": max(0.0, (actual_end - anchor).total_seconds()),
            }

        clip_partial = bool(getattr(information, "partial", False))
        clip_partial_reason = getattr(information, "partial_reason", None)
        if probed is None and self.duration_probe is not None and dest.is_file():
            clip_partial = True
            clip_partial_reason = "media_duration_unavailable"
        elif (
            probed is not None
            and source == "buffer"
            and probed < resolved_span - _SPAN_TOLERANCE_SECONDS
        ):
            clip_partial = True
            clip_partial_reason = clip_partial_reason or "buffer_underflow"

        audio_enabled = self._record_audio_enabled(camera_id)
        audio_state: str
        audio_reason: str | None
        audio_duration: float | None
        audio_started_at: str | None = None
        audio_ended_at: str | None = None
        if not audio_enabled:
            audio_state, audio_reason, audio_duration = (
                "audio_disabled",
                "record_audio_disabled",
                None,
            )
        else:
            audio_duration = await self._probe_audio(dest)
            if audio_duration is None or audio_duration <= 0:
                audio_state, audio_reason, audio_duration = (
                    "audio_unavailable",
                    "no_audio_track",
                    None,
                )
            else:
                if audio_duration + _SPAN_TOLERANCE_SECONDS < duration_seconds:
                    audio_state, audio_reason = "audio_partial", "audio_shorter_than_window"
                else:
                    audio_state, audio_reason = "audio_present", None
                audio_started_at = actual_start.isoformat()
                audio_ended_at = (
                    actual_start + timedelta(seconds=min(audio_duration, duration_seconds))
                ).isoformat()

        snapshot_uri: str | None = None
        if self.recorder is not None:
            try:
                poster = self.recorder.latest_frame(camera_id)
            except Exception as exc:  # noqa: BLE001 - poster is best effort
                logger.debug("Clip poster unavailable for %s: %s", camera_id, exc)
                poster = None
            if self._is_jpeg(poster):
                poster_path = self._write_unique(
                    camera_id,
                    self.media_dir / "snapshots" / "events",
                    bytes(poster),
                    suffix="_poster",
                )
                snapshot_uri = f"/media/snapshots/events/{poster_path.name}"

        event = CameraEvent(
            id=str(uuid.uuid4()),
            camera_id=camera_id,
            timestamp=anchor,
            category=EventCategory.MANUAL_CAPTURE,
            threat_level=ThreatLevel.INFO,
            summary=f"Manual clip on camera {camera_id}",
            metrics=DetectionMetrics(duration_seconds=duration_seconds),
            media_uri=media_uri,
            snapshot_uri=snapshot_uri,
            metadata={
                "kind": "manual_capture",
                "manual": True,
                "capture_type": "clip",
                "source": source,
                "window": window_payload,
                "clip_started_at": actual_start.isoformat(),
                "clip_duration_seconds": duration_seconds,
                "clip_requested_duration_seconds": requested,
                "clip_resolved_span_seconds": resolved_span,
                "clip_partial": clip_partial,
                "clip_partial_reason": clip_partial_reason,
                "record_audio": audio_enabled,
                "audio_state": audio_state,
                "audio_reason": audio_reason,
                "audio_duration_seconds": audio_duration,
                "audio_started_at": audio_started_at,
                "audio_ended_at": audio_ended_at,
            },
        )
        await self._save_and_broadcast(event)
        return CaptureResult(
            event=event,
            media_path=dest,
            source=source,
            window=window_payload,
            capture_type="clip",
        )

    # ------------------------------------------------------------------
    # Capture sources
    # ------------------------------------------------------------------
    async def _on_demand_snapshot(self, camera_id: str) -> bytes:
        if self.ptz_service is None:
            raise CaptureFailedError(
                f"Manual snapshot failed for camera '{camera_id}': no capture adapter available"
            )
        try:
            result = await self.ptz_service.capture_snapshot(camera_id)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed failure
            raise CaptureFailedError(
                f"Manual snapshot failed for camera '{camera_id}': {exc}"
            ) from exc
        source = self._coerce_capture_path(result)
        if source is None or not source.is_file():
            raise CaptureFailedError(
                f"Manual snapshot failed for camera '{camera_id}': capture file missing"
            )
        data = source.read_bytes()
        if not data or not self._is_jpeg(data):
            raise CaptureFailedError(
                f"Manual snapshot failed for camera '{camera_id}': invalid JPEG media"
            )
        return data

    async def _on_demand_clip(self, camera_id: str, duration: float) -> Path:
        if self.ptz_service is None:
            raise CaptureFailedError(
                f"Manual clip failed for camera '{camera_id}': no capture adapter available"
            )
        try:
            result = await self.ptz_service.record_clip(camera_id, duration=duration)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed failure
            raise CaptureFailedError(f"Manual clip failed for camera '{camera_id}': {exc}") from exc
        source = self._coerce_capture_path(result)
        if (
            source is None
            or not source.is_file()
            or source.stat().st_size == 0
            or source.suffix.lower() != ".mp4"
        ):
            raise CaptureFailedError(
                f"Manual clip failed for camera '{camera_id}': capture file missing or invalid"
            )
        return source

    def _record_audio_enabled(self, camera_id: str) -> bool:
        resolver = self.record_audio
        if resolver is None:
            return True
        try:
            return bool(resolver(camera_id))
        except Exception:  # noqa: BLE001 - resolver failure defaults to enabled
            logger.debug("record_audio resolver failed for %s", camera_id)
            return True

    async def _probe_audio(self, path: Path) -> float | None:
        """Probe the persisted clip's audio track, or ``None`` when absent."""
        probe = self.audio_probe
        if probe is None:
            return None
        try:
            value = await asyncio.to_thread(probe, path)
        except Exception as exc:  # noqa: BLE001 - probing is best effort
            logger.debug("Clip audio probe failed for %s: %s", path, exc)
            return None
        try:
            duration = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return None
        return duration if duration > 0 else None

    async def _probe_duration(self, path: Path) -> float | None:
        """Probe the persisted media duration, or ``None`` when unavailable."""
        probe = self.duration_probe
        if probe is None:
            return None
        try:
            value = await asyncio.to_thread(probe, path)
        except Exception as exc:  # noqa: BLE001 - probing is best effort
            logger.debug("Clip duration probe failed for %s: %s", path, exc)
            return None
        try:
            duration = float(value) if value is not None else 0.0
        except (TypeError, ValueError):
            return None
        return duration if duration > 0 else None

    @staticmethod
    def _valid_clip(candidate: Path | None) -> bool:
        return bool(
            candidate is not None
            and candidate.is_file()
            and candidate.stat().st_size > 0
            and candidate.suffix.lower() == ".mp4"
        )

    # ------------------------------------------------------------------
    # Policy / persistence helpers
    # ------------------------------------------------------------------
    def _camera(self, camera_id: str) -> CameraConfig | None:
        if self.config is None:
            return None
        cameras: list[CameraConfig] = getattr(self.config, "cameras", []) or []
        for camera in cameras:
            if camera.id == camera_id:
                return camera
        return None

    def _requested_duration(self, camera: CameraConfig | None, duration: float | None) -> float:
        raw: Any = duration
        if raw is None:
            raw = getattr(camera, "record_duration", None)
        if raw is None:
            raw = _DEFAULT_DURATION
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = _DEFAULT_DURATION
        return max(_MIN_DURATION, min(_MAX_DURATION, value))

    def _window_policy(self, recorder: Any, duration: float) -> WindowPolicy:
        """Coerce a recorder policy (real or test double) into a WindowPolicy."""
        base = WindowPolicy()
        policy: Any = None
        if recorder is not None:
            effective = getattr(recorder, "effective_window_policy", None)
            if callable(effective):
                try:
                    policy = effective(duration)
                except TypeError:
                    policy = effective()
            if policy is None:
                configured = getattr(recorder, "window_policy", None)
                if callable(configured):
                    policy = configured()
        if isinstance(policy, WindowPolicy):
            return policy
        if policy is None:
            return base
        return WindowPolicy(
            pre_seconds=float(getattr(policy, "pre_seconds", base.pre_seconds)),
            post_seconds=float(getattr(policy, "post_seconds", base.post_seconds)),
            max_side_seconds=float(getattr(policy, "max_side_seconds", base.max_side_seconds)),
            step_seconds=float(getattr(policy, "step_seconds", base.step_seconds)),
            quiet_seconds=float(getattr(policy, "quiet_seconds", base.quiet_seconds)),
        )

    async def _recent_activity(
        self, camera_id: str, anchor: datetime, lookback: float
    ) -> list[datetime]:
        try:
            events = await self.repository.find(
                camera_id=camera_id,
                start_time=anchor - timedelta(seconds=lookback),
                end_time=anchor,
                limit=_RECENT_EVENT_LIMIT,
            )
        except Exception as exc:  # noqa: BLE001 - window extension is best effort
            logger.debug("Recent-activity lookup failed for %s: %s", camera_id, exc)
            return []
        return [
            event.timestamp
            for event in events
            if isinstance(getattr(event, "timestamp", None), datetime)
        ]

    async def _save_and_broadcast(self, event: CameraEvent) -> None:
        try:
            await self.repository.save(event)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed failure
            raise CaptureFailedError(
                f"Failed to save manual capture for camera '{event.camera_id}': {exc}"
            ) from exc
        try:
            await self.broadcast_hub.broadcast_event(event)
        except Exception as exc:  # noqa: BLE001 - persistence already succeeded
            logger.warning("Manual capture broadcast failed for %s: %s", event.camera_id, exc)

    # ------------------------------------------------------------------
    # Media helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_jpeg(data: Any) -> bool:
        return isinstance(data, (bytes, bytearray)) and bytes(data).startswith(_JPEG_MAGIC)

    @staticmethod
    def _coerce_capture_path(result: Any) -> Path | None:
        if isinstance(result, (str, Path)):
            return Path(result)
        if isinstance(result, dict):
            raw = result.get("path") or result.get("snapshot_uri")
            if isinstance(raw, str):
                return Path(raw)
        return None

    @staticmethod
    def _unique_name(camera_id: str, ext: str, *, suffix: str = "") -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        token = uuid.uuid4().hex[:8]
        return f"{camera_id}_manual_{stamp}_{token}{suffix}.{ext}"

    def _write_unique(
        self, camera_id: str, directory: Path, data: bytes, *, suffix: str = ""
    ) -> Path:
        dest = directory / self._unique_name(camera_id, "jpg", suffix=suffix)
        return self._write_bytes(dest, data)

    def _write_bytes(self, dest: Path, data: bytes) -> Path:
        tmp = dest.with_name(f"{dest.name}.tmp")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise CaptureFailedError(
                f"Failed to write manual capture media at '{dest}': {exc}"
            ) from exc
        return dest

    def _adopt_media(self, source: Path, dest: Path) -> Path:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.resolve().parent == dest.parent.resolve():
                os.replace(source, dest)
            else:
                shutil.copyfile(source, dest)
        except OSError as exc:
            with contextlib.suppress(OSError):
                dest.unlink(missing_ok=True)
            raise CaptureFailedError(f"Failed to adopt manual clip media: {exc}") from exc
        return dest
