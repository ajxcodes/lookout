"""Poll native Wyze/Ring events and ingest them into the Lookout pipeline."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import logging
import os
import re
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from lookout.adapters.native_stream_manager import redact_error
from lookout.domain.local_detection import uses_cloud_events
from lookout.domain.story import evenly_spaced_times

logger = logging.getLogger(__name__)

_DEFAULT_INTERVAL_SECONDS = 15.0
_DEFAULT_LOOKBACK_SECONDS = 600.0
_DEFAULT_EVENT_QUEUE_SIZE = 100
_DEFAULT_EVENT_WORKERS = 1
_DEFAULT_EVENT_PUT_TIMEOUT_SECONDS = 30.0
_DEFAULT_RING_HISTORY_LIMIT = 50
_DEFAULT_WYZE_PAGE_LIMIT = 20
_DEFAULT_WYZE_MAX_PAGES = 8
_MAX_GIF_BYTES = 2_000_000
_GIF_GENERATION_TIMEOUT_SECONDS = 30.0

# Live-view / on-demand sessions are not events. They must never reach snapshot
# capture, ingest, or clip recording, regardless of which adapter returned them.
_LIVE_SESSION_KINDS = frozenset(
    {
        "on_demand",
        "on-demand",
        "ondemand",
        "live_view",
        "live-view",
        "liveview",
        "live_stream",
        "live-stream",
        "session",
        "liveness",
        "keepalive",
        "heartbeat",
    }
)

_EVENT_COUNTERS = (
    "fetched",
    "deduped",
    "filtered",
    "filtered_stale",
    "filtered_kind",
    "ingested",
    "dropped",
)


class PollEventsResult(list[dict[str, Any]]):
    """List of event payloads plus per-call poll counters.

    A list subclass keeps backward compatibility for callers/tests that expect
    ``poll_events()`` to return a plain list, while letting the poller attribute
    counters to the specific call (safe under concurrent camera polls).

    ``filtered_count`` is always the sum of ``filtered_stale_count`` (rows older
    than the lookback window) and ``filtered_kind_count`` (rows rejected by kind
    or as live sessions). Legacy callers that pass only ``filtered_count`` have
    the unsplit remainder attributed to ``filtered_kind_count``.
    """

    def __init__(
        self,
        events: list[dict[str, Any]] | None = None,
        *,
        fetched_count: int = 0,
        filtered_count: int | None = None,
        filtered_stale_count: int = 0,
        filtered_kind_count: int = 0,
        page_full: bool = False,
    ) -> None:
        super().__init__(events or [])
        self.fetched_count = int(fetched_count)
        self.filtered_stale_count = int(filtered_stale_count)
        self.filtered_kind_count = int(filtered_kind_count)
        split_total = self.filtered_stale_count + self.filtered_kind_count
        if filtered_count is None:
            total = split_total
        else:
            total = int(filtered_count)
            if total > split_total:
                self.filtered_kind_count += total - split_total
            else:
                total = split_total
        self.filtered_count = total
        self.page_full = bool(page_full)


class _AwaitableDict(dict[str, Any]):
    """A dict that is also awaitable, so ``poller.status()`` works sync and async."""

    def __await__(self) -> Any:
        async def _coro() -> _AwaitableDict:
            return self

        return _coro().__await__()


_DEFAULT_DEDUP_SIZE = 500


def _safe_event_token(value: str) -> str:
    """Return a filesystem-safe, collision-resistant token for a native event id."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:48]
    digest = hashlib.sha1(str(value).encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{digest}"


class NativeEventPoller:
    """Periodically poll native provider events and feed the ingestion pipeline.

    The poller is deliberately resilient: adapter or capture failures are logged
    and the loop keeps running. Events are deduplicated by ``(provider, event_id)``
    using a bounded store so a restart cannot replay the full history.
    """

    def __init__(
        self,
        config: Any | None,
        wyze: Any | None,
        ring: Any | None,
        ingest: Callable[[str, dict[str, Any]], Awaitable[Any]],
        on_event: Callable[[Any], Awaitable[Any]] | None = None,
        on_clip_ready: Callable[[Any], Awaitable[Any]] | None = None,
        interval: float | None = None,
        *,
        stream_manager: Any | None = None,
        dedup_size: int = _DEFAULT_DEDUP_SIZE,
        record_clip: bool = True,
        clip_duration: float = 10.0,
        storage_base_path: str | Path | None = None,
        failure_backoff_seconds: float = 0.0,
        max_backoff_seconds: float = 900.0,
        max_concurrent_clips: int = 2,
        lookback_seconds: float | None = None,
        event_queue_size: int | None = None,
        event_workers: int | None = None,
        event_put_timeout: float | None = None,
        ring_history_limit: int | None = None,
        wyze_page_limit: int | None = None,
        wyze_max_pages: int | None = None,
        clip_frame_extractor: Callable[[str, int], list[bytes]] | None = None,
        story_frames_per_clip: int = 12,
        clip_duration_probe: Callable[[str | Path], float | None] | None = None,
        transcoder: Any | None = None,
    ) -> None:
        self.config = config
        self.wyze = wyze
        self.ring = ring
        self.ingest = ingest
        self.on_event = on_event
        self.on_clip_ready = on_clip_ready
        self.clip_frame_extractor = clip_frame_extractor
        self.story_frames_per_clip = max(1, int(story_frames_per_clip))
        self.clip_duration_probe = clip_duration_probe
        self.transcoder = transcoder
        native = getattr(config, "native", None)
        self.interval = float(
            self._resolve_setting(
                native, "poll_interval_seconds", interval, _DEFAULT_INTERVAL_SECONDS
            )
        )
        self.lookback_seconds = float(
            self._resolve_setting(
                native, "lookback_seconds", lookback_seconds, _DEFAULT_LOOKBACK_SECONDS
            )
        )
        self.event_queue_size = max(
            1,
            int(
                self._resolve_setting(
                    native, "event_queue_size", event_queue_size, _DEFAULT_EVENT_QUEUE_SIZE
                )
            ),
        )
        self.event_workers = max(
            1,
            int(
                self._resolve_setting(
                    native, "event_workers", event_workers, _DEFAULT_EVENT_WORKERS
                )
            ),
        )
        self.event_put_timeout = max(
            0.01,
            float(
                event_put_timeout
                if event_put_timeout is not None
                else _DEFAULT_EVENT_PUT_TIMEOUT_SECONDS
            ),
        )
        self.ring_history_limit = max(
            1,
            int(
                self._resolve_setting(
                    native,
                    "ring_history_limit",
                    ring_history_limit,
                    _DEFAULT_RING_HISTORY_LIMIT,
                )
            ),
        )
        self.wyze_page_limit = max(
            1,
            int(
                self._resolve_setting(
                    native, "wyze_page_limit", wyze_page_limit, _DEFAULT_WYZE_PAGE_LIMIT
                )
            ),
        )
        self.wyze_max_pages = max(
            1,
            int(
                self._resolve_setting(
                    native, "wyze_max_pages", wyze_max_pages, _DEFAULT_WYZE_MAX_PAGES
                )
            ),
        )
        self.failure_backoff_seconds = max(0.0, float(failure_backoff_seconds))
        self.max_backoff_seconds = max(0.0, float(max_backoff_seconds))
        self.stream_manager = stream_manager
        self.record_clip = bool(record_clip)
        self.clip_duration = float(clip_duration)
        self.storage_base_path = Path(storage_base_path) if storage_base_path is not None else None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._dedup_size = max(1, int(dedup_size))
        self._last_poll: dict[str, datetime] = {}
        self._last_attempt: dict[str, datetime] = {}
        self._started_at: datetime | None = None
        self._clip_tasks: set[asyncio.Task[Any]] = set()
        self.max_concurrent_clips = max(1, int(max_concurrent_clips))
        # #64: global failure counter + per-provider pause control (logout flow).
        self.consecutive_failures = 0
        self.paused_providers: set[str] = set()
        # Collector: per-camera health tracking (last poll/error/event counts).
        self._health: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start the polling loop as a background task (idempotent)."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._started_at = datetime.now(UTC)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Cancel the polling loop and every pending clip task."""
        self._stop_event.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        clip_tasks = list(self._clip_tasks)
        for clip_task in clip_tasks:
            clip_task.cancel()
        if clip_tasks:
            await asyncio.gather(*clip_tasks, return_exceptions=True)
        self._clip_tasks.clear()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------
    # Health / status (both #64 global health and collector per-camera health)
    # ------------------------------------------------------------------
    @property
    def health(self) -> dict[str, Any]:
        """Read-only poller health snapshot (no credential material)."""
        attempts = self._last_attempt or self._last_poll
        last_poll = max(attempts.values()) if attempts else None
        last_success = self.last_success
        return {
            "running": self.running,
            "consecutive_failures": self.consecutive_failures,
            "last_poll": last_poll.isoformat() if last_poll is not None else None,
            "last_success": last_success.isoformat() if last_success is not None else None,
            "started_at": self._started_at.isoformat() if self._started_at is not None else None,
            "paused_providers": sorted(self.paused_providers),
            "cameras": self._serialize_health(),
        }

    def pause(self, provider: str) -> None:
        """Pause native polling for a provider (used by logout)."""
        self.paused_providers.add(str(provider).lower())

    def resume(self, provider: str) -> None:
        """Resume native polling for a provider (used by a successful login)."""
        self.paused_providers.discard(str(provider).lower())

    def _ensure_health(self, camera_id: str) -> dict[str, Any]:
        health = self._health.get(camera_id)
        if health is None:
            health = {
                "last_poll_at": None,
                "last_success_at": None,
                "first_poll_at": None,
                "last_fetched_at": None,
                "last_ingested_at": None,
                "last_event_count": 0,
                "last_error": None,
                "consecutive_failures": 0,
                "next_retry_at": None,
                "retry_after_seconds": 0.0,
                **{counter: 0 for counter in _EVENT_COUNTERS},
            }
            self._health[camera_id] = health
        return health

    def _bump(self, camera_id: str, counter: str) -> None:
        """Increment one of the cumulative per-camera event counters."""
        health = self._ensure_health(camera_id)
        health[counter] = int(health.get(counter) or 0) + 1

    @staticmethod
    def _resolve_setting(native: Any, name: str, explicit: Any, default: Any) -> Any:
        """Resolve a setting: explicit argument, then config.native, then default."""
        if explicit is not None:
            return explicit
        value = getattr(native, name, None) if native is not None else None
        return default if value is None else value

    @staticmethod
    def _is_live_session(kind: Any) -> bool:
        """True for live-view/on-demand rows that are not real events."""
        text = str(kind or "").strip().lower().replace(" ", "_")
        return text in _LIVE_SESSION_KINDS

    @staticmethod
    def _redact_error(text: Any) -> str:
        """Redact credential-like values from an adapter error."""
        return redact_error(text)

    def _serialize_health(self) -> dict[str, Any]:
        return {key: dict(value) for key, value in self._health.items()}

    def status(self) -> Any:
        serialized = self._serialize_health()
        base: dict[str, Any] = {
            "running": self.running,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "last_success": self.last_success,
            "last_event_count": self.last_event_count,
            "cameras": serialized,
            "health": serialized,
            "per_camera": serialized,
            "event_poller_running": self.running,
        }
        # Also expose per-camera health at the top level for convenience.
        for camera_id, health in serialized.items():
            base[camera_id] = dict(health)
        return _AwaitableDict(base)

    @property
    def last_error(self) -> Any:
        errors = [
            health.get("last_error") for health in self._health.values() if health.get("last_error")
        ]
        return errors[-1] if errors else None

    @property
    def last_success(self) -> Any:
        successes: list[datetime] = [
            cast(datetime, health.get("last_success_at"))
            for health in self._health.values()
            if health.get("last_success_at") is not None
        ]
        return max(successes) if successes else None

    @property
    def last_event_count(self) -> int:
        return sum(int(health.get("last_event_count") or 0) for health in self._health.values())

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception as exc:  # noqa: BLE001 - the poller must never die
                self.consecutive_failures += 1
                logger.warning("Native event poll tick failed: %s", exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------
    def _native_cameras(self) -> list[Any]:
        cameras = getattr(self.config, "cameras", None) or []
        global_local = bool(
            getattr(
                getattr(self.config, "continuous_recording", None),
                "local_detection_enabled",
                False,
            )
        )
        return [
            camera
            for camera in cameras
            if getattr(camera, "enabled", True)
            and str(getattr(camera, "native_provider", "") or "").lower() in ("wyze", "ring")
            and uses_cloud_events(
                getattr(camera, "detection_mode", None),
                global_local_enabled=global_local,
            )
        ]

    def _adapter_for(self, provider: str) -> Any | None:
        if provider == "wyze":
            return self.wyze
        if provider == "ring":
            return self.ring
        return None

    @staticmethod
    def _accepts_seen_event_ids(adapter: Any) -> bool:
        """Return True when ``adapter.poll_events`` accepts ``seen_event_ids``."""
        poll = getattr(adapter, "poll_events", None)
        if poll is None:
            return False
        try:
            parameters = inspect.signature(poll).parameters
        except (TypeError, ValueError):
            return False
        if "seen_event_ids" in parameters:
            return True
        return any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )

    def _manager_for(self, provider: str) -> Any | None:
        if self.stream_manager is not None:
            return self.stream_manager
        adapter = self._adapter_for(provider)
        return getattr(adapter, "stream_manager", None)

    def _storage_base_path(self) -> Path | None:
        if self.storage_base_path is not None:
            return self.storage_base_path
        storage = getattr(self.config, "storage", None)
        base_path = getattr(storage, "base_path", None)
        if base_path:
            return Path(base_path)
        return None

    def _persist_snapshot_bytes(
        self,
        camera_id: str,
        kind: str,
        content: bytes,
        *,
        native_event_id: str | None = None,
    ) -> str | None:
        base_path = self._storage_base_path()
        if base_path is None or not content:
            return None
        try:
            safe_kind = (kind or "motion").replace("/", "_")
            if native_event_id is not None:
                name = f"{camera_id}_{safe_kind}_{_safe_event_token(native_event_id)}.jpg"
            else:
                stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
                name = f"{camera_id}_{safe_kind}_{stamp}.jpg"
            event_snap_dir = base_path / "snapshots" / "events"
            event_snap_dir.mkdir(parents=True, exist_ok=True)
            (event_snap_dir / name).write_bytes(content)

            cam_snap_dir = base_path / "snapshots"
            cam_snap_dir.mkdir(parents=True, exist_ok=True)
            (cam_snap_dir / f"{camera_id}.jpg").write_bytes(content)
            return f"/media/events/{name}"
        except OSError as exc:
            logger.debug("Could not persist snapshot for '%s': %s", camera_id, exc)
            return None

    def _remember(self, key: tuple[str, str]) -> None:
        self._seen[key] = None
        self._seen.move_to_end(key)
        while len(self._seen) > self._dedup_size:
            self._seen.popitem(last=False)

    async def _tick(self) -> None:
        tick_now = datetime.now(UTC)
        # Every tick re-queries the full lookback. Overlapping windows are safe
        # because ingest is deduplicated by (provider, event_id).
        since = tick_now - timedelta(seconds=self.lookback_seconds)
        queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue(
            maxsize=self.event_queue_size
        )
        # Consumers run *while* cameras are polled, so a tick that produces more
        # than event_queue_size events applies backpressure instead of dropping.
        workers = [
            asyncio.create_task(self._drain_worker(queue)) for _ in range(self.event_workers)
        ]
        had_failure = False
        try:
            results = await asyncio.gather(
                *(
                    self._poll_camera(camera, tick_now, since, queue)
                    for camera in self._native_cameras()
                ),
                return_exceptions=True,
            )
            had_failure = any(
                result is True or isinstance(result, BaseException) for result in results
            )
            # Polling has finished; no producer can enqueue, so join() is terminal.
            await queue.join()
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        if not had_failure:
            self.consecutive_failures = 0

    async def _poll_camera(
        self,
        camera: Any,
        tick_now: datetime,
        since: datetime,
        queue: asyncio.Queue[tuple[str, str, dict[str, Any]]],
    ) -> bool:
        """Poll one camera; enqueue accepted events. Returns True on fetch failure."""
        camera_id = str(camera.id)
        provider = str(getattr(camera, "native_provider", "") or "").lower()
        if provider in self.paused_providers:
            return False
        adapter = self._adapter_for(provider)
        if adapter is None:
            return False
        health = self._ensure_health(camera_id)
        next_retry_at = health.get("next_retry_at")
        if next_retry_at is not None:
            retry_at = self._as_datetime(next_retry_at)
            if retry_at is not None and tick_now < retry_at:
                # Inside the per-camera cooldown: skip without another log line.
                return False
        health["last_poll_at"] = tick_now
        if health.get("first_poll_at") is None:
            health["first_poll_at"] = tick_now
        self._last_attempt[camera_id] = tick_now
        # Record poll start for health/reporting. The `since` window is derived
        # from tick_now - lookback_seconds (not this timestamp) so overlapping
        # lookbacks remain safe and dedup is the source of truth.
        self._last_poll[camera_id] = tick_now
        poll_kwargs: dict[str, Any] = {}
        if provider == "ring" and self._accepts_seen_event_ids(adapter):
            seen_ids = {
                event_id for seen_provider, event_id in self._seen if seen_provider == "ring"
            }
            if seen_ids:
                poll_kwargs["seen_event_ids"] = seen_ids
        try:
            events = await adapter.poll_events(camera_id, since, **poll_kwargs)
        except Exception as exc:  # noqa: BLE001 - per-camera isolation
            self.consecutive_failures += 1
            failures = int(health.get("consecutive_failures") or 0) + 1
            health["consecutive_failures"] = failures
            redacted = self._redact_error(str(exc))
            health["last_error"] = redacted
            if self.failure_backoff_seconds > 0:
                delay = min(
                    self.max_backoff_seconds,
                    self.failure_backoff_seconds * (2 ** (failures - 1)),
                )
                health["next_retry_at"] = datetime.now(UTC) + timedelta(seconds=delay)
                health["retry_after_seconds"] = float(delay)
                if not health.get("_backoff_logged"):
                    logger.warning(
                        "Native event poll failed for camera '%s' (%s): %s; backing off %.1fs",
                        camera_id,
                        provider,
                        redacted,
                        delay,
                    )
                    health["_backoff_logged"] = True
            else:
                logger.warning(
                    "Native event poll failed for camera '%s' (%s): %s",
                    camera_id,
                    provider,
                    redacted,
                )
            return True
        returned = events if isinstance(events, list) else list(events or [])
        count = len(returned)
        logger.debug(
            "Native event poll for camera '%s' (%s) returned %d event(s)",
            camera_id,
            provider,
            count,
        )
        health["last_success_at"] = datetime.now(UTC)
        health["last_event_count"] = count
        health["last_error"] = None
        health["consecutive_failures"] = 0
        health["next_retry_at"] = None
        health["retry_after_seconds"] = 0.0
        health["_backoff_logged"] = False

        # Adapters report raw rows and their own rejects as per-call result
        # counters (not shared mutable adapter state), so concurrent camera polls
        # cannot misattribute counts.
        raw_count = getattr(events, "fetched_count", None)
        rows_examined = int(raw_count if raw_count is not None else count)
        health["fetched"] = int(health.get("fetched") or 0) + rows_examined
        if rows_examined > 0:
            health["last_fetched_at"] = datetime.now(UTC)
        filtered_count = getattr(events, "filtered_count", None)
        if filtered_count is not None:
            health["filtered"] = int(health.get("filtered") or 0) + int(filtered_count)
        filtered_stale = getattr(events, "filtered_stale_count", None)
        filtered_kind = getattr(events, "filtered_kind_count", None)
        if filtered_stale is not None:
            health["filtered_stale"] = int(health.get("filtered_stale") or 0) + int(filtered_stale)
        if filtered_kind is not None:
            health["filtered_kind"] = int(health.get("filtered_kind") or 0) + int(filtered_kind)
        if filtered_stale is None and filtered_kind is None and filtered_count is not None:
            # Legacy unsplit total: attribute it to the kind bucket so the split
            # counters always sum back to ``filtered``.
            health["filtered_kind"] = int(health.get("filtered_kind") or 0) + int(filtered_count)

        for event in returned:
            if not isinstance(event, dict):
                self._bump(camera_id, "dropped")
                continue
            kind = str(event.get("kind") or event.get("alarm_type") or "")
            if self._is_live_session(kind):
                self._bump(camera_id, "filtered")
                self._bump(camera_id, "filtered_kind")
                continue
            event_id = self._event_key(provider, event)
            key = (provider, event_id)
            if key in self._seen:
                self._bump(camera_id, "deduped")
                continue
            self._remember(key)
            try:
                await asyncio.wait_for(
                    queue.put((camera_id, provider, event)), timeout=self.event_put_timeout
                )
            except TimeoutError:
                # Saturated consumers: leave the event retryable on the next overlapping
                # lookback instead of silently losing it (mirrors the old QueueFull path).
                self._seen.pop(key, None)
                self._bump(camera_id, "dropped")
                logger.warning(
                    "Native event queue saturated for camera '%s'; dropped event '%s'",
                    camera_id,
                    event_id,
                )
        return False

    async def _drain_worker(self, queue: asyncio.Queue[tuple[str, str, dict[str, Any]]]) -> None:
        """Consume accepted events until cancelled by the owning tick."""
        while True:
            camera_id, provider, event = await queue.get()
            try:
                await self._handle_event(camera_id, provider, event)
            except Exception as exc:  # noqa: BLE001 - a worker must never crash
                logger.warning("Native event worker failed for '%s': %s", camera_id, exc)
            finally:
                queue.task_done()

    @staticmethod
    def _as_datetime(value: Any) -> datetime | None:
        """Coerce a stored retry timestamp (datetime or ISO string) to UTC."""
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        return None

    async def _handle_event(self, camera_id: str, provider: str, event: dict[str, Any]) -> None:
        image: bytes | None = None
        snapshot_uri: str | None = None
        kind = str(event.get("kind") or event.get("alarm_type") or "motion")
        # Defence in depth: a live-session row never reaches capture or ingest.
        if self._is_live_session(kind):
            self._bump(camera_id, "filtered")
            self._bump(camera_id, "filtered_kind")
            return
        native_event_id = self._event_key(provider, event)
        try:
            image, snapshot_uri = await self._capture_image(
                camera_id, provider, kind=kind, native_event_id=native_event_id
            )
        except Exception as exc:  # noqa: BLE001 - metadata-only ingest is acceptable
            logger.info(
                "Snapshot capture failed for native event on '%s' (%s): %s",
                camera_id,
                provider,
                exc,
            )
        payload: dict[str, Any] = {"metadata": event}
        if image is not None:
            payload["image"] = image
        if snapshot_uri is not None:
            payload["snapshot_uri"] = snapshot_uri
        try:
            result = await self.ingest(camera_id, payload)
        except Exception as exc:  # noqa: BLE001 - keep polling other events
            self._bump(camera_id, "dropped")
            logger.warning(
                "Native event ingest failed for camera '%s' event '%s': %s",
                camera_id,
                event.get("event_id"),
                exc,
            )
            return
        self._bump(camera_id, "ingested")
        self._ensure_health(camera_id)["last_ingested_at"] = datetime.now(UTC)
        if self.on_event is not None:
            try:
                await self.on_event(result)
            except Exception as exc:  # noqa: BLE001 - broadcast is best-effort
                logger.warning("Native event broadcast failed for '%s': %s", camera_id, exc)
        if result is not None and self.record_clip and self.on_clip_ready is not None:
            self._start_clip_task(camera_id, provider, result)

    def _start_clip_task(self, camera_id: str, provider: str, event: Any) -> None:
        """Track a background clip task under a hard concurrency cap."""
        if len(self._clip_tasks) >= self.max_concurrent_clips:
            logger.warning(
                "Skipping background clip for '%s' (%s): %d clip task(s) already active",
                camera_id,
                provider,
                len(self._clip_tasks),
            )
            return
        task = asyncio.create_task(
            self._record_clip_background(camera_id, provider, event, duration=self.clip_duration)
        )
        self._clip_tasks.add(task)
        task.add_done_callback(self._clip_tasks.discard)

    async def _capture_image(
        self,
        camera_id: str,
        provider: str,
        *,
        kind: str = "motion",
        native_event_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Best-effort snapshot capture for an event.

        Prefers an already-registered go2rtc stream, then falls back to the
        adapter's own capture path (which registers the stream first).
        """
        manager = self._manager_for(provider)
        if manager is not None:
            streams = getattr(manager, "streams", None)
            if streams is not None and camera_id in streams:
                try:
                    content = await manager.frame(camera_id)
                    uri = self._persist_snapshot_bytes(
                        camera_id, kind, content, native_event_id=native_event_id
                    )
                    return content, uri
                except Exception as exc:  # noqa: BLE001 - try adapter fallback
                    logger.debug("Stream frame failed for '%s': %s", camera_id, exc)
        adapter = self._adapter_for(provider)
        if adapter is not None and hasattr(adapter, "capture_snapshot"):
            path = await adapter.capture_snapshot(camera_id)
            try:
                content = Path(path).read_bytes()
                uri = self._persist_snapshot_bytes(
                    camera_id, kind, content, native_event_id=native_event_id
                )
                with contextlib.suppress(OSError):
                    if uri is not None:
                        Path(path).unlink(missing_ok=True)
                return content, uri or str(path)
            except OSError as exc:
                logger.debug("Could not read snapshot '%s': %s", path, exc)
                return None, str(path)
        return None, None

    @classmethod
    def _event_key(cls, provider: str, event: dict[str, Any]) -> str:
        """Resolve the stable native event key used for dedup and snapshot naming."""
        event_id = event.get("event_id")
        if event_id:
            return str(event_id)
        native_event_id = cls._native_event_id(event)
        if native_event_id:
            return native_event_id
        kind = event.get("kind") or event.get("alarm_type") or ""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{provider}:{event.get('timestamp')}:{kind}"))

    @staticmethod
    def _native_event_id(event: Any) -> str | None:
        """Extract the provider-native event id from an event or payload dict."""
        metadata = (
            event.get("metadata") if isinstance(event, dict) else getattr(event, "metadata", None)
        )
        if isinstance(metadata, dict):
            native = metadata.get("event_id")
            if native:
                return str(native)
        raw_id = event.get("id") if isinstance(event, dict) else getattr(event, "id", None)
        if not raw_id:
            return None
        text = str(raw_id)
        prefix = "ring-"
        if text.startswith(prefix) and len(text) > len(prefix):
            return text[len(prefix) :]
        return text

    def _event_anchor(self, event: Any, duration: float) -> datetime:
        raw = (
            event.get("timestamp") if isinstance(event, dict) else getattr(event, "timestamp", None)
        )
        if isinstance(raw, datetime):
            return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=UTC)
                return parsed.astimezone(UTC)
            except ValueError:
                pass
        return datetime.now(UTC) - timedelta(seconds=float(duration))

    def _attach_clip_context(
        self,
        event: Any,
        *,
        started_at: datetime,
        duration: float,
        media_uri: str,
        clip_path: Path,
        suffix: str,
    ) -> None:
        """Attach the recorded clip window (and sampled frames) to the event."""
        requested_duration = float(duration)
        effective_duration = requested_duration
        partial = False
        partial_reason: str | None = None
        if suffix == ".mp4" and self.clip_duration_probe is not None:
            try:
                probed = self.clip_duration_probe(str(clip_path))
            except Exception as exc:  # noqa: BLE001 - probing is best effort
                logger.debug("Native clip duration probe failed for %s: %s", clip_path, exc)
                probed = None
            if probed is not None and float(probed) > 0:
                effective_duration = float(probed)
            else:
                partial = True
                partial_reason = "duration_probe_failed"
        if effective_duration < requested_duration - 0.75:
            partial = True
            partial_reason = "underflow"
        payload: dict[str, Any] = {
            "clip_started_at": started_at.isoformat(),
            "clip_duration_seconds": effective_duration,
            "clip_requested_duration_seconds": requested_duration,
            "clip_partial": partial,
            "clip_partial_reason": partial_reason,
            "clip_media_uri": media_uri,
            "clip_source": "provider",
        }
        if (
            suffix == ".mp4"
            and self.clip_frame_extractor is not None
            and self.story_frames_per_clip > 0
        ):
            try:
                frames = list(self.clip_frame_extractor(str(clip_path), self.story_frames_per_clip))
            except Exception as exc:  # noqa: BLE001 - frame extraction is best effort
                logger.debug("Native clip frame extraction failed for %s: %s", clip_path, exc)
                frames = []
            if frames:
                times = evenly_spaced_times(
                    started_at,
                    started_at + timedelta(seconds=effective_duration),
                    len(frames),
                )
                payload["clip_frame_samples"] = frames
                payload["clip_frame_times"] = [moment.isoformat() for moment in times]

        if isinstance(event, dict):
            event.update(payload)
            metadata = event.get("metadata")
            if isinstance(metadata, dict):
                metadata.update(payload)
        else:
            metadata = getattr(event, "metadata", None)
            if not isinstance(metadata, dict):
                metadata = {}
                event.metadata = metadata
            metadata.update(payload)

    @staticmethod
    def _event_snapshot_uri(event: Any) -> str | None:
        """Read snapshot_uri from a dict or object event payload."""
        if isinstance(event, dict):
            value = event.get("snapshot_uri")
        else:
            value = getattr(event, "snapshot_uri", None)
        if isinstance(value, str) and value.strip():
            return value
        return None

    @staticmethod
    def _set_event_snapshot_uri(event: Any, uri: str) -> None:
        """Set snapshot_uri on a dict or object event payload."""
        if isinstance(event, dict):
            event["snapshot_uri"] = uri
        else:
            event.snapshot_uri = uri

    async def _derive_clip_poster(
        self,
        *,
        clip_path: Path,
        events_dir: Path,
        name_stem: str,
    ) -> str | None:
        """Best-effort JPEG poster derivation from a saved clip."""
        transcoder = self.transcoder
        extract_frame = getattr(transcoder, "extract_frame", None)
        if transcoder is None or not callable(extract_frame):
            return None

        target = events_dir / f"{name_stem}.jpg"
        tmp = events_dir / f".{name_stem}.poster.tmp.jpg"

        async def _attempt(seek_seconds: float) -> bool:
            try:
                await extract_frame(str(clip_path), str(tmp), seek_seconds=seek_seconds)
            except Exception:
                return False
            return tmp.exists() and tmp.stat().st_size > 0

        try:
            ok = await _attempt(0.5)
            if not ok:
                with contextlib.suppress(OSError):
                    if tmp.exists():
                        tmp.unlink()
                ok = await _attempt(0.0)
            if not ok:
                with contextlib.suppress(OSError):
                    if tmp.exists():
                        tmp.unlink()
                return None
            os.replace(tmp, target)
            return f"/media/events/{target.name}"
        except Exception as exc:  # noqa: BLE001 - poster derivation is best-effort
            logger.debug("Clip poster extraction failed for %s: %s", clip_path, exc)
            with contextlib.suppress(OSError):
                if tmp.exists():
                    tmp.unlink()
            return None

    async def _generate_event_gif(
        self,
        *,
        clip_path: Path,
        events_dir: Path,
        name_stem: str,
    ) -> str | None:
        """Generate an animated GIF preview for a saved MP4 clip.

        Returns the media URI on success, or None when generation is skipped/failed.
        Never raises; cleans up temp files on all failure paths.
        """
        tmp_path = events_dir / f".{name_stem}.gif.tmp"
        final_path = events_dir / f"{name_stem}.gif"
        try:
            transcode = getattr(getattr(self, "config", None), "transcode", None)
            if transcode is None or not bool(getattr(transcode, "gif_enabled", True)):
                return None

            transcoder = getattr(self, "transcoder", None)
            generate = getattr(transcoder, "generate_preview_gif", None)
            if transcoder is None or not callable(generate):
                return None

            if not clip_path.exists() or not clip_path.is_file():
                return None
            try:
                if clip_path.stat().st_size <= 0:
                    return None
            except OSError:
                return None

            gif_duration = float(getattr(transcode, "gif_duration", 2.5))
            duration = gif_duration
            probe = getattr(self, "clip_duration_probe", None)
            if probe is not None:
                try:
                    probed = probe(str(clip_path))
                except Exception:
                    probed = None
                if probed is not None and float(probed) > 0:
                    probed_f = float(probed)
                    if probed_f < 0.5:
                        return None
                    duration = min(gif_duration, probed_f)

            fps = int(getattr(transcode, "gif_fps", 6))
            width = int(getattr(transcode, "gif_width", 320))

            try:
                await asyncio.wait_for(
                    generate(
                        str(clip_path),
                        output_path=str(tmp_path),
                        duration_seconds=duration,
                        fps=fps,
                        width=width,
                    ),
                    timeout=_GIF_GENERATION_TIMEOUT_SECONDS,
                )
            except Exception as exc:  # noqa: BLE001 - preview generation is best-effort
                logger.warning(
                    "GIF preview generation failed for %s (%s): %s",
                    name_stem,
                    clip_path.name,
                    redact_error(exc),
                )
                with contextlib.suppress(OSError):
                    if tmp_path.exists():
                        tmp_path.unlink()
                with contextlib.suppress(OSError):
                    if final_path.exists() and final_path.stat().st_size == 0:
                        final_path.unlink()
                return None

            if not tmp_path.exists() or not tmp_path.is_file():
                return None
            try:
                size = tmp_path.stat().st_size
            except OSError:
                size = 0
            if size <= 0 or size > _MAX_GIF_BYTES:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                return None

            os.replace(tmp_path, final_path)
            return f"/media/events/{final_path.name}"
        except Exception as exc:  # noqa: BLE001 - must never block clip ingest
            logger.warning(
                "GIF preview generation skipped for %s: %s",
                name_stem,
                redact_error(exc),
            )
            with contextlib.suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink()
            return None

    async def _record_clip_background(
        self, camera_id: str, provider: str, event: Any, duration: float = 10.0
    ) -> None:
        """Record a background MP4 clip (Pass 2) and invoke on_clip_ready."""
        event_id = (
            event.get("id") if isinstance(event, dict) else getattr(event, "id", None)
        ) or str(uuid.uuid4())
        native_event_id = self._native_event_id(event)
        clip_bytes: bytes | None = None
        temp_clip_path: Path | None = None
        clip_path: Path | None = None

        try:
            manager = self._manager_for(provider)
            adapter = self._adapter_for(provider)

            record_event_clip = (
                getattr(adapter, "record_event_clip", None) if adapter is not None else None
            )
            if callable(record_event_clip) and native_event_id:
                path_str = await record_event_clip(camera_id, native_event_id, duration)
                temp_clip_path = Path(path_str)
                if temp_clip_path.is_file():
                    clip_bytes = temp_clip_path.read_bytes()
            elif adapter is not None and hasattr(adapter, "record_clip"):
                path_str = await adapter.record_clip(camera_id, duration)
                temp_clip_path = Path(path_str)
                if temp_clip_path.is_file():
                    clip_bytes = temp_clip_path.read_bytes()
            elif manager is not None and hasattr(manager, "clip"):
                clip_bytes = await manager.clip(camera_id, duration)
            elif manager is not None and hasattr(manager, "record_clip"):
                path_str = await manager.record_clip(camera_id, duration)
                temp_clip_path = Path(path_str)
                if temp_clip_path.is_file():
                    clip_bytes = temp_clip_path.read_bytes()

            if not clip_bytes:
                return

            base_path = self._storage_base_path() or Path("./data")
            events_dir = base_path / "events"
            events_dir.mkdir(parents=True, exist_ok=True)
            raw_suffix = temp_clip_path.suffix.lower() if temp_clip_path is not None else ""
            suffix = ".jpg" if raw_suffix in (".jpg", ".jpeg") else ".mp4"
            stored_id = native_event_id or event_id
            name = f"{camera_id}_{stored_id}{suffix}"
            clip_path = events_dir / name
            clip_path.write_bytes(clip_bytes)

            media_uri = f"/media/events/{name}"
            gif_uri: str | None = None
            if suffix == ".mp4":
                if isinstance(event, dict):
                    event["media_uri"] = media_uri
                else:
                    event.media_uri = media_uri
                if not self._event_snapshot_uri(event):
                    poster_uri = await self._derive_clip_poster(
                        clip_path=clip_path,
                        events_dir=events_dir,
                        name_stem=f"{camera_id}_{stored_id}",
                    )
                    if poster_uri:
                        self._set_event_snapshot_uri(event, poster_uri)
                if clip_path.exists() and clip_path.stat().st_size > 0:
                    gif_uri = await self._generate_event_gif(
                        clip_path=clip_path,
                        events_dir=events_dir,
                        name_stem=f"{camera_id}_{stored_id}",
                    )
            else:
                if isinstance(event, dict):
                    event["snapshot_uri"] = media_uri
                else:
                    event.snapshot_uri = media_uri

            if gif_uri:
                if isinstance(event, dict):
                    event["gif_url"] = gif_uri
                    meta = event.setdefault("metadata", {})
                    if isinstance(meta, dict):
                        meta["gif_uri"] = gif_uri
                else:
                    event.gif_url = gif_uri
                    if isinstance(getattr(event, "metadata", None), dict):
                        event.metadata["gif_uri"] = gif_uri
                    else:
                        event.metadata = {"gif_uri": gif_uri}

            self._attach_clip_context(
                event,
                started_at=self._event_anchor(event, duration),
                duration=duration,
                media_uri=media_uri,
                clip_path=clip_path,
                suffix=suffix,
            )

            if self.on_clip_ready is not None:
                await self.on_clip_ready(event)
        except Exception as exc:  # noqa: BLE001 - background clip must never crash
            logger.warning(
                "Background native clip recording failed for '%s' (%s): %s",
                camera_id,
                provider,
                exc,
            )
        finally:
            if temp_clip_path is not None and temp_clip_path != clip_path:
                with contextlib.suppress(OSError):
                    temp_clip_path.unlink(missing_ok=True)
