"""FastAPI application factory, lifespan management, and static file mounting."""

import asyncio
import inspect
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable, MutableMapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from lookout import __version__
from lookout.adapters.ai_cascade import CascadeVisionAdapter
from lookout.adapters.audio_capability import CameraAudioCapabilityDetector
from lookout.adapters.audio_classifier import YamnetAudioClassifierAdapter
from lookout.adapters.clip_audio import ClipAudioMuxer, extract_audio_for_window
from lookout.adapters.clip_frames import ClipFrameExtractor
from lookout.adapters.config_store import AtomicConfigStore
from lookout.adapters.entity_matcher import EntityCatalogMatcher
from lookout.adapters.face_recognition import FaceRecognitionAdapter
from lookout.adapters.go2rtc import Go2RtcAdapter
from lookout.adapters.go2rtc_ptz import Go2RtcPtzAdapter
from lookout.adapters.immich import ImmichGalleryAdapter
from lookout.adapters.light_ml import (
    LightMLObjectDetector,
    PetPostureClassifier,
    SpatialZoneEvaluator,
)
from lookout.adapters.media_audio import FfmpegMediaAudioExtractor
from lookout.adapters.memory import InMemoryEventRepository, InMemorySavedSearchRepository
from lookout.adapters.native_event_poller import NativeEventPoller
from lookout.adapters.native_stream_manager import (
    Go2RtcUnavailableError,
    MediaCaptureError,
    NativeAwareRecorder,
    NativeStreamManager,
    redact_error,
)
from lookout.adapters.ntfy import (
    SUPPORTED_NOTIFICATION_TARGET_TYPES,
    NotificationRuntime,
    NotificationTargetRuntime,
    NtfyDispatcher,
    redact_destination,
)
from lookout.adapters.photo_recognition import PhotoRecognitionAdapter
from lookout.adapters.recordings_index import collect_segments
from lookout.adapters.ring_native import RingNativeAdapter
from lookout.adapters.runtime_health import (
    RuntimeHealthConfig,
    RuntimeHealthMonitor,
    RuntimeHealthProbe,
)
from lookout.adapters.sidecar_sync import SidecarConfigSynchronizer
from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.adapters.sqlite.retention import MediaRetentionWorker
from lookout.adapters.sqlite.saved_searches import SqliteSavedSearchRepository
from lookout.adapters.storage_service import StorageService
from lookout.adapters.web.audio_provisioning import AudioModelProvisioner
from lookout.adapters.web.broadcast import SSEBroadcastHub
from lookout.adapters.web.diagnostics_log import DiagnosticsLogBuffer
from lookout.adapters.web.enrollment import build_reference_cropper
from lookout.adapters.web.entity_catalog import hydrate_catalog_references
from lookout.adapters.web.helpers import window_policy_from
from lookout.adapters.web.media_bounds import CachedDurationProbe, resolve_media_bounds
from lookout.adapters.web.routes import (
    auth_router,
    backup_router,
    cameras_router,
    entities_router,
    event_feedback_router,
    events_router,
    home_assistant_router,
    native_alias_router,
    native_router,
    providers_router,
    recordings_router,
    reset_router,
    saved_searches_router,
    settings_router,
    setup_router,
    storage_router,
    story_corrections_router,
    system_router,
    zones_router,
)
from lookout.adapters.web.routes.entities import hydrate_entity_matcher_from_members
from lookout.adapters.wyze_hl import HualaiBridgePropertyTransport, WyzeHlMotionTagAdapter
from lookout.adapters.wyze_iot_cloud import WyzeIotCloudAdapter, WyzeMotionTagAdapter
from lookout.adapters.wyze_motion_tag_router import WyzeMotionTagRouter
from lookout.adapters.wyze_native import WyzeNativeAdapter, build_wyze_ptz_adapter
from lookout.adapters.wyze_pan_scan import WyzePanScanAdapter
from lookout.adapters.wyze_push_settings import WyzePushSettingsAdapter
from lookout.adapters.wyze_sd_coverage import WyzeSdCoverageAdapter
from lookout.config.compat import describe_load_error
from lookout.config.deep_links import (
    get_deep_link_base,
    home_assistant_link_base,
    public_link_base,
)
from lookout.config.loader import load_config
from lookout.config.schema import (
    LookoutConfig,
    NativeConfig,
    RingConfig,
    StorageConfig,
    WyzeConfig,
    resolve_record_audio,
)
from lookout.domain.evidence import should_persist_local_candidate
from lookout.domain.frame_window import MediaBounds, TimeWindow, WindowPolicy, resolve_window
from lookout.domain.local_detection import choose_dedupe_target, resolve_detection_mode
from lookout.domain.models import EventCategory, ThreatLevel
from lookout.domain.ptz_service import PtzControlService
from lookout.domain.recordings import SegmentSpan
from lookout.domain.service import EventProcessingService, parse_event_timestamp
from lookout.domain.story import TimedFrame, activity_times, evenly_spaced_times
from lookout.media_paths import media_path_candidates
from lookout.ports.egress import EventRepositoryPort, SavedSearchRepositoryPort
from lookout.providers.ring.device_settings import build_ring_device_settings_adapter
from lookout.providers.wyze.authenticator import configure_wyze_sdk_logging
from lookout.storage_paths import resolve_lookout_storage

logger = logging.getLogger(__name__)


def _resolved_storage_root(app: FastAPI) -> str:
    """Return the resolved storage root reported by health and status endpoints."""
    service = getattr(app.state, "storage_service", None)
    service_config = getattr(service, "config", None) if service is not None else None
    base = getattr(service_config, "base_path", None)
    if not base:
        app_config = getattr(app.state, "config", None)
        base = getattr(getattr(app_config, "storage", None), "base_path", None)
    if not base:
        base = getattr(app.state, "media_dir", None) or "./data"
    return str(Path(base).expanduser().resolve())


class IngressSimulationMiddleware:
    """ASGI middleware simulating Home Assistant Ingress reverse proxy path routing.

    Intercepts requests starting with `/api/hassio_ingress/{token}`:
    - Injects `X-Ingress-Path: /api/hassio_ingress/{token}`
    - Rewrites the request path to `/{subpath}`
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            match = re.match(r"^/api/hassio_ingress/([^/]+)(/?.*)$", path)
            if match:
                token = match.group(1)
                subpath = match.group(2)
                ingress_path = f"/api/hassio_ingress/{token}"

                rewritten_path = subpath if subpath.startswith("/") else f"/{subpath}"
                scope["path"] = rewritten_path
                if "raw_path" in scope:
                    scope["raw_path"] = rewritten_path.encode("ascii")

                headers = [h for h in scope.get("headers", []) if h[0].lower() != b"x-ingress-path"]
                headers.append((b"x-ingress-path", ingress_path.encode("utf-8")))
                scope["headers"] = headers

        await self.app(scope, receive, send)


def _get_ingress_path(request: Request) -> str:
    """Extract and normalize X-Ingress-Path header."""
    return request.headers.get("x-ingress-path", "").rstrip("/")


def _inject_base_href(html_content: str, ingress_path: str) -> str:
    """Inject or replace base href in HTML content."""
    base_href = f"{ingress_path}/" if ingress_path else "/"
    if re.search(r'<base\s+href="[^"]*"\s*/?>', html_content):
        return re.sub(r'<base\s+href="[^"]*"\s*/?>', f'<base href="{base_href}">', html_content)
    if "<head>" in html_content:
        return html_content.replace("<head>", f'<head>\n  <base href="{base_href}">', 1)
    return html_content


def _native_provider(app: FastAPI, camera_id: str) -> str | None:
    """Return the native provider ('ring'/'wyze') configured for a camera, if any."""
    cfg = getattr(app.state, "config", None)
    for camera in getattr(cfg, "cameras", None) or []:
        if str(getattr(camera, "id", "")) == str(camera_id):
            provider = (getattr(camera, "native_provider", None) or "").lower()
            return provider if provider in ("ring", "wyze") else None
    return None


def _base_camera_id(camera_id: str | None) -> str | None:
    if not camera_id:
        return camera_id
    if camera_id.endswith("_h264"):
        return camera_id[:-5]
    if camera_id.endswith("_hd"):
        return camera_id[:-3]
    return camera_id


def _stream_subtype(camera_id: str | None) -> str | None:
    """Return the requested Wyze stream variant, if the id carries one."""
    return "hd" if camera_id and camera_id.endswith("_hd") else None


_STREAM_HEALTH_RECOMMENDATION = (
    "Verify native discovery for this camera, check device power/network reachability, "
    "set a per-camera stream_url override, or try wyze.stream_dtls=false."
)


def _resolve_go2rtc_target(app: FastAPI, camera_id: str | None) -> str:
    """Pick the go2rtc API base URL that holds the stream for ``camera_id``.

    Native-managed cameras live in the embedded go2rtc; everything else uses the
    configured ``go2rtc.api_url``.
    """
    base_id = _base_camera_id(camera_id)
    manager = getattr(app.state, "native_stream_manager", None)
    if base_id and manager is not None and getattr(manager, "api_url", None):
        streams = getattr(manager, "streams", None) or {}
        if camera_id in streams or base_id in streams or _native_provider(app, base_id):
            return str(manager.api_url).rstrip("/")
    cfg = getattr(app.state, "config", None)
    if cfg is not None and hasattr(cfg, "go2rtc") and cfg.go2rtc.api_url:
        return str(cfg.go2rtc.api_url).rstrip("/")
    return "http://localhost:1984"


async def _ensure_native_stream(app: FastAPI, camera_id: str | None) -> bool:
    """Register the native camera's stream in the embedded go2rtc.

    Returns True when the camera is native-managed (and now registered), False
    when it is not native. Raises when the source cannot be resolved/registered.
    """
    base_id = _base_camera_id(camera_id)
    if not base_id:
        return False
    provider = _native_provider(app, base_id)
    manager = getattr(app.state, "native_stream_manager", None)
    if provider is None or manager is None:
        return False
    adapter = getattr(app.state, f"{provider}_native", None)
    if adapter is None:
        return False
    # Wyze variants (e.g. ``cam_hd``) are registered under the requested name so
    # the grid's reliable ``sd`` stream and the focus view's ``hd`` attempt can
    # coexist in go2rtc. Ring keeps its existing base-id registration/transcode.
    stream_id = (camera_id or base_id) if provider == "wyze" else base_id
    if provider == "wyze":
        subtype = _stream_subtype(camera_id) or "sd"
        source = adapter._resolve_source(base_id, subtype=subtype)
    else:
        source = adapter._resolve_source(base_id)
    await manager.ensure_stream(stream_id, source)
    # Wyze TUTK streams carry SPS with no dimensions until a consumer attaches;
    # prime a frame so WebRTC/MP4 clients see moving video instead of black.
    if provider == "wyze" and hasattr(manager, "negotiate_consumer"):
        try:
            await manager.negotiate_consumer(stream_id)
        except MediaCaptureError as exc:
            manager.record_stream_error(stream_id, exc)
    if provider == "ring" and hasattr(manager, "ensure_h264_transcode"):
        await manager.ensure_h264_transcode(base_id)
    return True


def _get_go2rtc_ws_url(app: FastAPI, query_params: str = "", base: str | None = None) -> str:
    cfg = getattr(app.state, "config", None)
    go2rtc_api = "http://localhost:1984"
    if base:
        go2rtc_api = base.rstrip("/")
    elif cfg is not None and hasattr(cfg, "go2rtc") and cfg.go2rtc.api_url:
        go2rtc_api = cfg.go2rtc.api_url.rstrip("/")

    if go2rtc_api.startswith("https://"):
        base_ws = "wss://" + go2rtc_api[len("https://") :]
    elif go2rtc_api.startswith("http://"):
        base_ws = "ws://" + go2rtc_api[len("http://") :]
    elif go2rtc_api.startswith("ws://") or go2rtc_api.startswith("wss://"):
        base_ws = go2rtc_api
    else:
        base_ws = f"ws://{go2rtc_api}"

    url = f"{base_ws}/api/ws"
    if query_params:
        url = f"{url}?{query_params}"
    return url


_SENSITIVE_QUERY_RE = re.compile(
    r"^(?:uid|enr|mac|did|p2p_id)$|token|password|passwd|pass|key|secret|auth|sig|credential",
    re.IGNORECASE,
)


_SENSITIVE_CLI_RE = re.compile(
    r"(--(?:refresh[-_]?token|token|password|secret|key)(?:=|\s+))(\S+)",
    re.IGNORECASE,
)


def _redact_source(source: str | None) -> str | None:
    """Return the source with URL userinfo, sensitive query values, and CLI tokens redacted."""
    if not source:
        return None
    parts = urlsplit(str(source))
    netloc = parts.netloc.rpartition("@")[2]
    path = _SENSITIVE_CLI_RE.sub(r"\1[redacted]", parts.path)
    query = "&".join(
        f"{k}=[redacted]" if _SENSITIVE_QUERY_RE.search(k) else pair
        for pair in parts.query.split("&")
        if pair
        for k in [pair.partition("=")[0]]
    )
    return urlunsplit((parts.scheme, netloc, path, query, ""))


def _source_scheme(source: str | None) -> str | None:
    """Return only the URL scheme of a source."""
    return urlsplit(str(source)).scheme or None if source else None


async def _prepare_live_upstream(
    app: FastAPI, websocket: WebSocket, camera_id: str | None, query_str: str
) -> str | None:
    """Register native streams and build the upstream URL; close the socket on failure."""
    try:
        await _ensure_native_stream(app, camera_id)
    except Exception as exc:
        logger.warning("Native stream registration failed for %s: %s", camera_id, exc)
        with suppress(Exception):
            await websocket.close(code=1011)
        return None
    return _get_go2rtc_ws_url(app, query_str, base=_resolve_go2rtc_target(app, camera_id))


async def _proxy_websocket_to_upstream(websocket: WebSocket, upstream_url: str) -> None:
    import aiohttp

    try:
        timeout = aiohttp.ClientTimeout(total=30.0)
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.ws_connect(upstream_url) as upstream_ws,
        ):

            async def client_to_upstream() -> None:
                try:
                    while True:
                        data = await websocket.receive_text()
                        await upstream_ws.send_str(data)
                except (WebSocketDisconnect, asyncio.CancelledError):
                    pass
                except Exception as e:
                    logger.debug("Client->Upstream ws proxy closed: %s", e)

            async def upstream_to_client() -> None:
                try:
                    async for msg in upstream_ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await websocket.send_text(msg.data)
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            await websocket.send_bytes(msg.data)
                        elif msg.type in (
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            break
                except (WebSocketDisconnect, asyncio.CancelledError):
                    pass
                except Exception as e:
                    logger.debug("Upstream->Client ws proxy closed: %s", e)

            t1 = asyncio.create_task(client_to_upstream())
            t2 = asyncio.create_task(upstream_to_client())

            done, pending = await asyncio.wait(
                [t1, t2],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    except Exception as exc:
        logger.debug("WebRTC WebSocket proxy connection error for %s: %s", upstream_url, exc)
    finally:
        with suppress(Exception):
            await websocket.close()


def _target_type(target: Any) -> str:
    return str(getattr(target, "target_type", "") or "").strip().lower()


def _build_dispatcher(cfg: LookoutConfig, target: Any) -> NtfyDispatcher:
    # Shared with the HA sync manager so ntfy and discovery links stay in sync.
    deep_base = get_deep_link_base(cfg)
    companion_base = home_assistant_link_base(cfg)
    public_base = public_link_base(cfg)
    companion_enabled = (
        bool(getattr(cfg, "companion_app_links", True)) and companion_base is not None
    )
    return NtfyDispatcher(
        destination=target.destination,
        deep_link_base_url=deep_base,
        companion_link_base_url=companion_base,
        web_link_base_url=public_base,
        media_base_url=public_base,
        use_companion_app=companion_enabled,
    )


def _build_notification(
    cfg: LookoutConfig | None,
) -> tuple[NtfyDispatcher | None, ThreatLevel, str]:
    """Create the ntfy dispatcher from config (HA panel links if HA exists, else standalone)."""
    if cfg is None:
        return None, ThreatLevel.LOW, "default"
    target = next(
        (
            t
            for t in cfg.notification_targets
            if t.enabled and _target_type(t) in SUPPORTED_NOTIFICATION_TARGET_TYPES
        ),
        None,
    )
    if target is None:
        return None, ThreatLevel.LOW, "default"
    return _build_dispatcher(cfg, target), target.min_threat_level, "default"


def _build_notification_runtime(cfg: LookoutConfig | None) -> NotificationRuntime | None:
    """Build the observable fan-out notification runtime; ``None`` only for a missing config."""
    if cfg is None:
        return None
    targets: list[NotificationTargetRuntime] = []
    unsupported: list[dict[str, Any]] = []
    for target in cfg.notification_targets:
        enabled = bool(getattr(target, "enabled", True))
        target_type = _target_type(target)
        supported = target_type in SUPPORTED_NOTIFICATION_TARGET_TYPES
        dispatcher = _build_dispatcher(cfg, target) if supported else None
        if not supported and enabled:
            redacted = redact_destination(getattr(target, "destination", None))
            unsupported.append(
                {
                    "name": target.name,
                    "target_type": target_type,
                    "destination": redacted,
                }
            )
            logger.error(
                "Notification target %s has unsupported type %r (destination %s); "
                "this build only dispatches ntfy",
                target.name,
                target_type,
                redacted,
            )
        targets.append(
            NotificationTargetRuntime(
                name=target.name,
                target_type=target_type,
                destination=getattr(target, "destination", None),
                threshold=getattr(target, "min_threat_level", ThreatLevel.LOW),
                enabled=enabled,
                dispatcher=dispatcher,
                max_per_hour=getattr(target, "max_per_hour", None),
                cooldown_seconds=getattr(target, "cooldown_seconds", None),
            )
        )

    controls = getattr(cfg, "notifications", None)
    timezone = (
        (getattr(controls, "timezone", None) if controls is not None else None)
        or getattr(cfg, "display_timezone", None)
        or None
    )
    enabled_thresholds = [item.threshold for item in targets if item.enabled]
    threshold = min(enabled_thresholds) if enabled_thresholds else ThreatLevel.LOW
    return NotificationRuntime(
        targets=targets,
        controls=controls,
        timezone=timezone,
        cameras=getattr(cfg, "cameras", None),
        threshold=threshold,
        target="default",
        deep_link_base=get_deep_link_base(cfg),
        unsupported=unsupported,
    )


def rebind_notification(app: FastAPI) -> None:
    """Rebuild and swap the notification runtime after a config change.

    The new runtime is installed before the previous one is closed so an
    in-flight dispatch keeps its client and records a failure instead of
    crashing.
    """
    previous = getattr(app.state, "notification_runtime", None)
    runtime = _build_notification_runtime(getattr(app.state, "config", None))
    if previous is not None and runtime is not None:
        for target in getattr(runtime, "targets", []):
            prior = previous.target_for(target.name)
            if prior is None:
                continue
            target.last_attempt_at = prior.last_attempt_at
            target.last_success_at = prior.last_success_at
            target.last_failure_at = prior.last_failure_at
            target.last_status_code = prior.last_status_code
            target.last_error = prior.last_error
            target.dispatch_times = prior.dispatch_times.copy()
            target.suppressed_total = prior.suppressed_total
            target.suppressed_by_reason = dict(prior.suppressed_by_reason)
    app.state.notification_runtime = runtime
    service = getattr(app.state, "event_service", None)
    if service is not None:
        service.notification = runtime
        if runtime is not None:
            service.notification_threshold = runtime.threshold
            service.notification_target = runtime.target
    if previous is not None and previous is not runtime:
        with suppress(Exception):
            previous.close()


def rebind_audio_classifier(app: FastAPI) -> YamnetAudioClassifierAdapter:
    """Build and install a fresh acoustic classifier from the current config.

    The new adapter is created before the swap so a failed construction cannot
    leave the application without a classifier. The event service keeps sharing
    the same config object, and any cached runtime-health snapshot is cleared so
    the next ``api/health`` read probes the rebound adapter live.
    """
    config = getattr(app.state, "config", None)
    audio_config = getattr(config, "audio_classifier", None) if config is not None else None
    adapter = YamnetAudioClassifierAdapter(
        config=audio_config,
        model_factory=getattr(app.state, "audio_model_factory", None),
    )
    app.state.audio_classifier = adapter
    service = getattr(app.state, "event_service", None)
    if service is not None:
        service.audio_classifier = adapter
        service.audio_config = audio_config
    if getattr(app.state, "runtime_health_snapshot", None) is not None:
        app.state.runtime_health_snapshot = None
    return adapter


def rebind_native_runtime(app: FastAPI) -> None:
    """Point every native runtime reference at the current ``app.state.config``.

    ``POST /api/setup/finalize`` replaces ``app.state.config`` with a freshly
    validated object while the adapters, stream manager, and poller keep the
    pre-finalize instance.  Rebinding makes a post-finalize adoption live
    without a container restart.
    """
    config = getattr(app.state, "config", None)
    cameras = getattr(config, "cameras", None) if config is not None else []

    manager = getattr(app.state, "native_stream_manager", None)
    if manager is not None:
        manager.config = config

    wyze_native = getattr(app.state, "wyze_native", None)
    if wyze_native is not None:
        wyze_native.config = getattr(config, "wyze", None) or WyzeConfig()
        wyze_native.cameras = cameras
        wyze_native._client_instance = None

    ring_native = getattr(app.state, "ring_native", None)
    if ring_native is not None:
        ring_native.config = getattr(config, "ring", None) or RingConfig()
        ring_native.cameras = cameras

    poller = getattr(app.state, "native_event_poller", None)
    if poller is not None:
        poller.config = config


def _build_continuous_recorder(app: FastAPI, config: Any, media_dir: Path) -> Any:
    """Construct the continuous recorder with buffer + candidate injection."""
    from lookout.adapters.continuous_recorder import ContinuousRecorderService

    def _on_continuous_preload_change(ids: set[str]) -> None:
        nm = getattr(app.state, "native_stream_manager", None)
        if nm is not None and hasattr(nm, "set_recorded_cameras"):
            nm.set_recorded_cameras(ids)

    manager = getattr(app.state, "native_stream_manager", None)
    frame_provider: Callable[[str], Any] | None = None
    if manager is not None and hasattr(manager, "frame"):

        def _provider(camera_id: str) -> Any:
            return manager.frame(camera_id)

        frame_provider = _provider

    ring_native = getattr(app.state, "ring_native", None)
    snapshot_provider: Callable[[str], Any] | None = None
    capture_bytes = getattr(ring_native, "capture_snapshot_bytes", None)
    if callable(capture_bytes):

        def _snapshot(camera_id: str) -> Any:
            return capture_bytes(camera_id)

        snapshot_provider = _snapshot

    # Composition root wiring for buffered-clip audio: the recorder no longer
    # imports its muxer, and the muxer no longer imports the segment index.
    transcode = getattr(config, "transcode", None)
    ffmpeg_path = str(getattr(transcode, "ffmpeg_path", None) or "ffmpeg")
    ffprobe_path = str(getattr(transcode, "ffprobe_path", None) or "ffprobe")
    continuous_config = getattr(config, "continuous_recording", None)
    segment_seconds = int(getattr(continuous_config, "segment_seconds", None) or 60)

    def _segment_lookup(
        base: str | Path, camera_id: str, segment_seconds: int
    ) -> list[SegmentSpan]:
        return collect_segments(base, camera_id=camera_id, segment_seconds=segment_seconds)

    audio_muxer = ClipAudioMuxer(
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        segment_seconds=segment_seconds,
        segment_lookup=_segment_lookup,
    )

    storage_service = getattr(app.state, "storage_service", None)
    storage_hook = getattr(storage_service, "enforce_camera_quota", None)
    if not callable(storage_hook):
        storage_hook = None

    return ContinuousRecorderService(
        config=config,
        cameras=(config.cameras if config is not None else []),
        storage_base_path=media_dir,
        native_rtsp_port=(
            getattr(manager, "rtsp_port", None)
            or getattr(getattr(config, "go2rtc", None), "native_rtsp_port", None)
        ),
        native_stream_manager=manager,
        on_preload_change=_on_continuous_preload_change,
        frame_provider=frame_provider,
        snapshot_provider=snapshot_provider,
        on_local_candidate=getattr(app.state, "on_local_candidate", None),
        audio_muxer=audio_muxer,
        camera_storage_hook=storage_hook,
    )


def build_native_event_poller(app: FastAPI) -> NativeEventPoller:
    """Build the native event poller from the app-state dependencies."""
    from lookout.adapters.ffmpeg import FFmpegTranscoderAdapter

    config = getattr(app.state, "config", None)
    native_settings = getattr(app.state, "native_settings", None) or NativeConfig()
    runtime_health_config = (
        getattr(app.state, "runtime_health_config", None) or RuntimeHealthConfig()
    )
    event_service = getattr(app.state, "event_service", None)
    if event_service is None:
        raise RuntimeError("Native event poller requires an event service")
    ingest = getattr(app.state, "ingest_native_event", None) or event_service.ingest_raw_event
    story_cfg = getattr(config, "story", None)
    frames_per_clip = int(getattr(story_cfg, "frames_per_clip", 12) or 12)
    transcode = getattr(config, "transcode", None)
    extractor = ClipFrameExtractor(
        ffmpeg_path=str(getattr(transcode, "ffmpeg_path", "ffmpeg") or "ffmpeg"),
        timeout_seconds=20.0,
    )
    return NativeEventPoller(
        config=config,
        wyze=getattr(app.state, "wyze_native", None),
        ring=getattr(app.state, "ring_native", None),
        ingest=ingest,
        on_event=getattr(app.state, "broadcast_event", None),
        on_clip_ready=getattr(app.state, "on_clip_ready", None),
        stream_manager=getattr(app.state, "native_stream_manager", None),
        record_clip=True,
        clip_duration=10.0,
        storage_base_path=getattr(app.state, "media_dir", None),
        failure_backoff_seconds=60.0,
        max_concurrent_clips=runtime_health_config.max_concurrent_clips,
        clip_frame_extractor=lambda path, count: extractor.extract(path, count=count),
        clip_duration_probe=lambda path: extractor.probe_duration(path),
        story_frames_per_clip=frames_per_clip,
        transcoder=FFmpegTranscoderAdapter(config=transcode),
        interval=getattr(
            native_settings,
            "poll_interval_seconds",
            NativeConfig().poll_interval_seconds,
        ),
        lookback_seconds=getattr(
            native_settings, "lookback_seconds", NativeConfig().lookback_seconds
        ),
        event_queue_size=getattr(
            native_settings, "event_queue_size", NativeConfig().event_queue_size
        ),
        event_workers=getattr(native_settings, "event_workers", NativeConfig().event_workers),
    )


async def activate_native_runtime(app: FastAPI) -> dict[str, Any]:
    """Register native streams and start the stream manager and event poller.

    Used by the lifespan and by adoption.  Returns the activation snapshot the
    adoption API reports so a live start and a restart-required outcome are
    distinguishable to the caller.
    """
    rebind_native_runtime(app)

    config = getattr(app.state, "config", None)
    native_manager = getattr(app.state, "native_stream_manager", None)
    native_cameras = (
        [c for c in config.cameras if getattr(c, "native_provider", None)]
        if config is not None
        else []
    )
    native_enabled = bool(
        native_cameras
        or (config is not None and config.wyze.native_ingestion)
        or (config is not None and config.ring.native_ingestion)
    )
    detail: str | None = None

    # Register every enabled camera (generic + native) in embedded go2rtc.
    if config is not None and native_manager is not None:
        wyze_native = getattr(app.state, "wyze_native", None)
        ring_native = getattr(app.state, "ring_native", None)
        manager_running = bool(getattr(native_manager, "running", False))
        for cam in config.cameras:
            if not getattr(cam, "enabled", True):
                continue
            provider = (getattr(cam, "native_provider", None) or "").lower()
            source = getattr(cam, "stream_url", None)
            if provider == "wyze" and wyze_native is not None:
                try:
                    source = wyze_native._resolve_source(cam.id)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Skipping Wyze source pre-population for %s: %s", cam.id, exc)
            elif provider == "ring" and ring_native is not None:
                try:
                    source = ring_native._resolve_source(cam.id, snapshot=False)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Skipping Ring source pre-population for %s: %s", cam.id, exc)
            if not source:
                continue
            if manager_running and hasattr(native_manager, "ensure_stream"):
                try:
                    await native_manager.ensure_stream(cam.id, source)
                except Exception as exc:  # noqa: BLE001
                    if detail is None:
                        detail = redact_error(exc)
            else:
                native_manager.streams.setdefault(cam.id, source)

    continuous_requested = bool(
        getattr(getattr(config, "continuous_recording", None), "enabled", False)
    ) or any(
        getattr(c, "continuous_recording", None) is True
        for c in (config.cameras if config is not None else [])
    )
    if (native_enabled or continuous_requested) and native_manager is not None:
        ring_native = getattr(app.state, "ring_native", None)
        if ring_native is not None:
            for cam in native_cameras:
                if (
                    getattr(cam, "native_provider", None) == "ring"
                    and cam.id not in native_manager.streams
                ):
                    try:
                        native_manager.streams[cam.id] = ring_native._resolve_source(
                            cam.id, snapshot=False
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Skipping Ring stream pre-population for %s: %s", cam.id, exc)
        try:
            await native_manager.start()
        except Go2RtcUnavailableError as exc:
            logger.warning("Native streaming unavailable: %s", exc)
            if detail is None:
                detail = redact_error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start native stream manager: %s", exc)
            if detail is None:
                detail = redact_error(exc)
        if getattr(native_manager, "rtsp_bound", True) is False:
            logger.warning(
                "Embedded go2rtc RTSP listener unavailable on 127.0.0.1:%s (%s). "
                "Stop the legacy wyze-bridge or set go2rtc.native_rtsp_port to a free port.",
                getattr(native_manager, "rtsp_port", None),
                redact_error(getattr(native_manager, "last_bind_error", None)),
            )

    poller = getattr(app.state, "native_event_poller", None)
    if native_enabled:
        if poller is None:
            factory = getattr(app.state, "native_poller_factory", None)
            try:
                poller = factory() if factory is not None else build_native_event_poller(app)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to build native event poller: %s", exc)
                if detail is None:
                    detail = redact_error(exc)
                poller = None
            if poller is not None:
                poller.config = config
                app.state.native_event_poller = poller
        if poller is not None:
            try:
                poller.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to start native event poller: %s", exc)
                if detail is None:
                    detail = redact_error(exc)

    stream_manager_running = bool(
        native_manager is not None and getattr(native_manager, "running", False)
    )
    event_poller_running = bool(poller is not None and getattr(poller, "running", False))
    restart_required = bool(
        native_enabled and (not stream_manager_running or not event_poller_running)
    )
    return {
        "stream_manager_running": stream_manager_running,
        "event_poller_running": event_poller_running,
        "restart_required": restart_required,
        "detail": detail,
    }


def _build_immich_gallery_adapter(config: LookoutConfig) -> ImmichGalleryAdapter | None:
    """Build an Immich adapter only for an enabled, valid http(s) config with a key."""
    immich = getattr(config, "immich", None)
    if immich is None or not bool(getattr(immich, "enabled", False)):
        return None
    raw_url = str(getattr(immich, "url", "") or "").strip()
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    api_key = getattr(immich, "api_key", None)
    if not isinstance(api_key, str) or not api_key.strip():
        return None
    return ImmichGalleryAdapter(immich)


def create_app(
    config: LookoutConfig | None = None,
    repository: EventRepositoryPort | None = None,
    event_service: EventProcessingService | None = None,
    vision_adapter: CascadeVisionAdapter | None = None,
    config_path: Path | str | None = None,
    saved_search_repository: SavedSearchRepositoryPort | None = None,
) -> FastAPI:
    """Create and configure a modern Lookout FastAPI web application."""
    resolved_config_path: Path
    if config_path is not None:
        resolved_config_path = Path(config_path)
    elif "LOOKOUT_CONFIG" in os.environ:
        resolved_config_path = Path(os.environ["LOOKOUT_CONFIG"])
    else:
        resolved_config_path = Path("config.yaml")

    is_configured = False
    active_config: LookoutConfig | None = config
    config_load_error: dict[str, Any] | None = None

    if active_config is not None:
        is_configured = True
    elif resolved_config_path.exists():
        try:
            active_config = load_config(resolved_config_path)
            is_configured = True
        except Exception as exc:
            config_load_error = describe_load_error(resolved_config_path, exc)
            fields = ", ".join(config_load_error.get("fields") or []) or "<unknown>"
            logger.error(
                "Configuration at %s failed to load (%s); field(s): %s",
                resolved_config_path,
                config_load_error.get("cause"),
                fields,
            )
            is_configured = False

    # Resolve relative storage defaults under the persistent data root before
    # the SQLite repository is constructed, so a container mount is never
    # bypassed by a writable-layer fallback.
    if active_config is not None:
        active_config = resolve_lookout_storage(active_config)
        storage_config = getattr(active_config, "storage", None)
        if storage_config is not None:
            directories = [Path(storage_config.base_path)]
            if storage_config.database_path and storage_config.database_path != ":memory:":
                directories.append(Path(storage_config.database_path).expanduser().parent)
            for directory in directories:
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                except OSError:
                    logger.warning(
                        "Could not create storage directory at %s due to permissions",
                        directory,
                    )

    # Partial/mocked configs without a native section still get sane defaults.
    native_settings = getattr(active_config, "native", None)
    if native_settings is None:
        native_settings = NativeConfig()

    # Resolve runtime health settings before the vision adapter so the cascade
    # shares the same failure threshold and alert interval as the health probe.
    runtime_health_config = (
        getattr(active_config, "runtime_health", None) if active_config is not None else None
    ) or RuntimeHealthConfig()

    active_repo: EventRepositoryPort
    repository_fallback_error: str | None = None
    if repository is not None:
        active_repo = repository
    elif (
        active_config is not None
        and getattr(active_config, "storage", None) is not None
        and active_config.storage.database_path
    ):
        try:
            active_repo = SqliteEventRepository(db_path=active_config.storage.database_path)
        except Exception as exc:
            logger.warning(
                "Failed to initialize SqliteEventRepository at %s: %s; "
                "falling back to in-memory repository",
                active_config.storage.database_path,
                exc,
            )
            repository_fallback_error = redact_error(exc)
            active_repo = InMemoryEventRepository()
    else:
        active_repo = InMemoryEventRepository()

    def _build_saved_search_repository() -> SavedSearchRepositoryPort:
        """Derive an installation store on the same database file (or memory)."""
        if saved_search_repository is not None:
            return saved_search_repository
        candidate: str | None = None
        manager = getattr(active_repo, "manager", None)
        repository_path = getattr(manager, "db_path", None) if manager is not None else None
        if isinstance(repository_path, str) and repository_path != ":memory:":
            candidate = repository_path
        elif (
            active_config is not None
            and getattr(active_config, "storage", None) is not None
            and active_config.storage.database_path
            and active_config.storage.database_path != ":memory:"
        ):
            candidate = active_config.storage.database_path
        if candidate is None:
            return InMemorySavedSearchRepository()
        try:
            # A separate manager keeps the saved-search write lock independent
            # from the event repository's loop-bound connection.
            return SqliteSavedSearchRepository(db_path=candidate)
        except Exception as exc:  # noqa: BLE001 - a read-only data dir must not block startup
            logger.warning(
                "Failed to initialize saved-search repository at %s: %s; "
                "falling back to in-memory storage",
                candidate,
                exc,
            )
            return InMemorySavedSearchRepository()

    active_vision: CascadeVisionAdapter = (
        vision_adapter
        if vision_adapter is not None
        else CascadeVisionAdapter(
            cascade_config=active_config.cascade if active_config else None,
            ollama_config=active_config.ollama if active_config else None,
            opencode_config=active_config.opencode if active_config else None,
            gemini_config=active_config.gemini if active_config else None,
            light_ml_config=active_config.light_ml if active_config else None,
            alert_interval_seconds=runtime_health_config.alert_interval_seconds,
            failure_threshold=runtime_health_config.ai_failure_threshold,
        )
    )

    static_dir = Path(__file__).parent / "static"
    static_dir.mkdir(parents=True, exist_ok=True)

    media_dir = (
        Path(active_config.storage.base_path)
        if (active_config and getattr(active_config, "storage", None) is not None)
        else Path("/data/media")
        if Path("/data").is_dir()
        else Path("./data")
    )
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        logger.warning("Could not create media directory at %s due to permissions", media_dir)

    set_media_base_path = getattr(active_repo, "set_media_base_path", None)
    if callable(set_media_base_path):
        with suppress(Exception):
            set_media_base_path(media_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        log_level_name = os.getenv("LOOKOUT_LOG_LEVEL", "INFO").upper()
        log_level = getattr(logging, log_level_name, logging.INFO)
        logging.getLogger("lookout").setLevel(log_level)
        if not logging.getLogger().handlers:
            logging.basicConfig(level=log_level, format="%(levelname)s:     %(name)s - %(message)s")
        else:
            logging.getLogger().setLevel(log_level)
        configure_wyze_sdk_logging()

        logger.info("Lookout web application starting up (log_level=%s)", log_level_name)
        immich_sync_task: asyncio.Task[Any] | None = None
        immich_adapter = getattr(app.state, "immich_gallery", None)
        if immich_adapter is not None:
            config_obj = getattr(app.state, "config", None)
            immich_cfg = getattr(config_obj, "immich", None)
            try:
                interval_hours = float(getattr(immich_cfg, "sync_interval_hours", 24) or 24)
            except (TypeError, ValueError):
                interval_hours = 24.0
            sync_interval = max(1.0, interval_hours * 3600.0)
            face_target = getattr(app.state, "face_recognition", None)

            async def _immich_sync_loop() -> None:
                while True:
                    try:
                        await immich_adapter.sync_gallery(face_target)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - background sync is best effort
                        logger.warning("Immich gallery synchronization failed: %s", exc)
                    try:
                        await asyncio.sleep(sync_interval)
                    except asyncio.CancelledError:
                        raise

            immich_sync_task = asyncio.create_task(_immich_sync_loop())
            app.state.immich_sync_task = immich_sync_task

        if app.state.config is not None:
            try:
                SidecarConfigSynchronizer().sync_all(app.state.config)
            except Exception as exc:
                logger.warning("Sidecar configuration synchronization error: %s", exc)
        if hasattr(app.state, "storage_service") and app.state.storage_service is not None:
            app.state.storage_service.start()

        retention_worker = getattr(app.state, "media_retention_worker", None)
        if retention_worker is not None:
            try:
                await retention_worker.backfill_media_assets()
            except Exception as exc:  # noqa: BLE001 - backfill must not block startup
                logger.warning("Media retention startup backfill failed: %s", exc)
            retention_worker.start()

        try:
            hydrated = await hydrate_entity_matcher_from_members(app)
            if hydrated:
                logger.info("Hydrated %d pet/vehicle entities into the entity matcher", hydrated)
        except Exception as exc:  # noqa: BLE001 - startup hydration is best effort
            logger.warning("Could not hydrate entity matcher from members: %s", exc)

        try:
            migrated = await hydrate_catalog_references(app)
            if migrated:
                logger.info("Reconciled %d entity reference catalog entries", migrated)
        except Exception as exc:  # noqa: BLE001 - startup hydration is best effort
            logger.warning("Could not hydrate entity reference catalog: %s", exc)

        ha_sync_startup = getattr(app.state, "ha_sync", None)
        if ha_sync_startup is not None:
            try:
                _res = ha_sync_startup.sync_all()
                if inspect.isawaitable(_res):
                    await _res
            except Exception as exc:
                logger.warning("Home Assistant sync reconciliation error: %s", exc)

        native_manager = getattr(app.state, "native_stream_manager", None)
        # A poller holds an event-loop-bound stop event; a restarted lifespan
        # always builds a fresh one instead of reusing a stopped instance.
        app.state.native_event_poller = None
        await activate_native_runtime(app)
        if (
            native_manager is not None
            and getattr(native_manager, "running", False)
            and callable(getattr(native_manager, "start_maintenance", None))
        ):
            with suppress(Exception):
                native_manager.start_maintenance()

        # Continuous recorder service (start if enabled).
        recorder = getattr(app.state, "continuous_recorder", None)
        if recorder is None:
            try:
                recorder = _build_continuous_recorder(app, active_config, media_dir)
                app.state.continuous_recorder = recorder
            except Exception as exc:  # noqa: BLE001
                logger.warning("Continuous recorder unavailable: %s", exc)
                app.state.continuous_recorder = None
                recorder = None
        if recorder is not None:
            try:
                await recorder.start()
                # Post-start warning: surface unsupported/unhealthy recorders.
                status = recorder.status()
                if inspect.isawaitable(status):
                    status = await status
                bad = [
                    cid
                    for cid, st in (status or {}).items()
                    if not st.get("supported", True) or st.get("state") in {"unhealthy", "failed"}
                ]
                if bad:
                    logger.warning(
                        "Continuous recording not healthy for cameras: %s",
                        ", ".join(sorted(bad)),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Continuous recorder failed to start: %s", exc)

        # Start the deep-health monitor only once the native poller exists so the
        # first snapshot cannot report a transient ``native_event_poller_missing``.
        runtime_monitor = getattr(app.state, "runtime_health_monitor", None)
        if (
            runtime_monitor is not None
            and active_config is not None
            and active_config.runtime_health.enabled
        ):
            runtime_monitor.start()

        diagnostics_log = DiagnosticsLogBuffer()
        logging.getLogger("lookout").addHandler(diagnostics_log)
        app.state.diagnostics_log = diagnostics_log

        yield
        logger.info("Lookout web application shutting down")
        shutdown_immich = getattr(app.state, "immich_sync_task", None)
        if shutdown_immich is None:
            shutdown_immich = immich_sync_task
        if shutdown_immich is not None:
            shutdown_immich.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await shutdown_immich
        app.state.immich_sync_task = None
        shutdown_log = getattr(app.state, "diagnostics_log", None)
        if shutdown_log is not None:
            logging.getLogger("lookout").removeHandler(shutdown_log)
        app.state.diagnostics_log = None
        shutdown_monitor = getattr(app.state, "runtime_health_monitor", None)
        if shutdown_monitor is not None:
            with suppress(Exception):
                await shutdown_monitor.stop()
        recorder = getattr(app.state, "continuous_recorder", None)
        if recorder is not None:
            with suppress(Exception):
                await recorder.stop()
        shutdown_poller = getattr(app.state, "native_event_poller", None)
        if shutdown_poller is not None:
            await shutdown_poller.stop()
        ring_native = getattr(app.state, "ring_native", None)
        if ring_native is not None:
            with suppress(Exception):
                await ring_native.close()
        ring_device_settings = getattr(app.state, "ring_device_settings", None)
        if ring_device_settings is not None:
            with suppress(Exception):
                await ring_device_settings.close()
        if native_manager is not None:
            stop_maintenance = getattr(native_manager, "stop_maintenance", None)
            if callable(stop_maintenance):
                with suppress(Exception):
                    await stop_maintenance()
            with suppress(Exception):
                await native_manager.stop()
        shutdown_notification = getattr(app.state, "notification_runtime", None)
        if shutdown_notification is not None:
            with suppress(Exception):
                shutdown_notification.close()
        shutdown_retention = getattr(app.state, "media_retention_worker", None)
        if shutdown_retention is not None:
            with suppress(Exception):
                await shutdown_retention.stop()
        if hasattr(app.state, "storage_service") and app.state.storage_service is not None:
            await app.state.storage_service.stop()
        ha_sync_shutdown = getattr(app.state, "ha_sync", None)
        if ha_sync_shutdown is not None:
            with suppress(Exception):
                await ha_sync_shutdown.aclose()

    app = FastAPI(
        title="Lookout",
        description="Lightweight smart camera intelligence viewer and setup suite",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(IngressSimulationMiddleware)

    notification = _build_notification_runtime(active_config)
    notify_threshold = notification.threshold if notification is not None else ThreatLevel.LOW
    notify_target = notification.target if notification is not None else "default"

    active_audio = YamnetAudioClassifierAdapter(
        config=active_config.audio_classifier if active_config else None
    )
    try:
        audio_provisioner: AudioModelProvisioner | None = AudioModelProvisioner.from_environment()
    except Exception as exc:  # noqa: BLE001 - provisioning degrades to unsupported
        logger.warning("Audio model provisioning unavailable: %s", exc)
        audio_provisioner = None
    media_audio = FfmpegMediaAudioExtractor(
        active_config.transcode if active_config else None,
        media_dir,
        record_audio_resolver=lambda camera_id: resolve_record_audio(camera_id, active_config),
    )
    active_faces = (
        FaceRecognitionAdapter(
            config=active_config.face_recognition,
            residents=active_config.residents,
            media_root=media_dir,
        )
        if active_config
        else FaceRecognitionAdapter()
    )

    active_photo_matcher = (
        PhotoRecognitionAdapter(
            media_dir,
            min_similarity=active_config.entity_matching.photo_similarity_threshold,
            config=active_config.photo_recognition,
        )
        if active_config
        else None
    )

    reference_cropper: Any = None
    if active_config is not None:
        try:
            reference_cropper = build_reference_cropper(active_config)
        except Exception as exc:  # noqa: BLE001 - cropping is optional
            logger.warning("Reference auto-cropper unavailable: %s", exc)
            reference_cropper = None
    immich_gallery = (
        _build_immich_gallery_adapter(active_config) if active_config is not None else None
    )

    continuous_audio_source = None
    if active_config is not None and media_audio is not None:
        transcode_cfg = getattr(active_config, "transcode", None)
        ffmpeg_path = str(getattr(transcode_cfg, "ffmpeg_path", None) or "ffmpeg")
        ffprobe_path = str(getattr(transcode_cfg, "ffprobe_path", None) or "ffprobe")
        continuous_cfg = getattr(active_config, "continuous_recording", None)
        seg_seconds = int(getattr(continuous_cfg, "segment_seconds", None) or 60)

        def _segment_lookup(
            base: str | Path, camera_id: str, segment_seconds: int
        ) -> list[SegmentSpan]:
            return collect_segments(base, camera_id=camera_id, segment_seconds=segment_seconds)

        continuous_muxer = ClipAudioMuxer(
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            segment_seconds=seg_seconds,
            segment_lookup=_segment_lookup,
        )

        async def _continuous_audio_source(
            camera_id: str, window: TimeWindow, requested_duration_seconds: float | None
        ) -> Any:
            try:
                return await extract_audio_for_window(
                    media_audio,
                    storage_base=Path(media_dir),
                    camera_id=camera_id,
                    window=window,
                    muxer=continuous_muxer,
                )
            except Exception:  # noqa: BLE001 - fallback is best effort
                return None

        continuous_audio_source = _continuous_audio_source

    active_event_service: EventProcessingService = (
        event_service
        if event_service is not None
        else EventProcessingService(
            repository=active_repo,
            notification=notification,
            vision_inference=active_vision,
            face_recognition=active_faces,
            audio_classifier=active_audio,
            media_audio=media_audio,
            continuous_audio_source=continuous_audio_source,
            notification_threshold=notify_threshold,
            notification_target=notify_target,
            light_ml_detector=LightMLObjectDetector(
                config=active_config.light_ml if active_config else None
            ),
            pet_classifier=(
                PetPostureClassifier()
                if active_config is not None and active_config.light_ml.posture_detection
                else None
            ),
            zone_evaluator=SpatialZoneEvaluator(zones=active_config.zones if active_config else []),
            entity_matcher=(
                EntityCatalogMatcher(
                    residents=active_config.residents,
                    pets=active_config.pets,
                    vehicles=active_config.vehicles,
                    min_confidence=active_config.entity_matching.min_confidence,
                    ambiguity_margin=active_config.entity_matching.ambiguity_margin,
                    allow_singleton_match=active_config.entity_matching.allow_singleton_match,
                    photo_matcher=active_photo_matcher,
                )
                if active_config
                else None
            ),
            config=active_config,
        )
    )

    async def _broadcast_event(evt: Any) -> None:
        await app.state.broadcast_hub.broadcast_event(evt)

    def _story_settings() -> Any:
        return getattr(active_config, "story", None)

    def _story_detector_confidence_threshold(camera_id: str | None) -> float:
        """Resolve effective Pass 2 detector floor (issue #318)."""
        story_cfg = _story_settings()
        story_floor_raw = getattr(story_cfg, "min_track_confidence", None)
        story_floor = 0.35 if story_floor_raw is None else float(story_floor_raw)
        light_cfg = getattr(active_config, "light_ml", None)
        detector_floor_raw = getattr(light_cfg, "confidence_threshold", None)
        detector_floor = 0.45 if detector_floor_raw is None else float(detector_floor_raw)
        if camera_id and active_config is not None:
            for camera in getattr(active_config, "cameras", None) or []:
                if str(getattr(camera, "id", "")) == str(camera_id):
                    override = getattr(camera, "light_ml_confidence_threshold", None)
                    if override is not None:
                        detector_floor = float(override)
                    break
        return min(detector_floor, story_floor)

    def _story_window_policy() -> WindowPolicy:
        recorder = getattr(app.state, "continuous_recorder", None)
        if recorder is not None:
            policy = window_policy_from(recorder)
            if hasattr(recorder, "effective_window_policy") or policy != WindowPolicy():
                return policy
        continuous = getattr(active_config, "continuous_recording", None)
        return WindowPolicy(
            pre_seconds=float(getattr(continuous, "window_pre_seconds", 5.0) or 5.0),
            post_seconds=float(getattr(continuous, "window_post_seconds", 5.0) or 5.0),
            max_side_seconds=float(getattr(continuous, "window_max_side_seconds", 30.0) or 30.0),
            step_seconds=float(getattr(continuous, "window_step_seconds", 5.0) or 5.0),
            quiet_seconds=float(getattr(continuous, "window_quiet_seconds", 5.0) or 5.0),
        )

    def _story_clip_extractor() -> ClipFrameExtractor:
        extractor = getattr(app.state, "story_clip_extractor", None)
        if extractor is None:
            transcode = getattr(active_config, "transcode", None)
            extractor = ClipFrameExtractor(
                ffmpeg_path=str(getattr(transcode, "ffmpeg_path", "ffmpeg") or "ffmpeg"),
                timeout_seconds=20.0,
            )
            app.state.story_clip_extractor = extractor
        return extractor

    def _max_story_samples() -> int:
        story_cfg = _story_settings()
        configured = int(getattr(story_cfg, "frames_per_clip", 12) or 12)
        try:
            buffered = int(
                getattr(
                    getattr(active_config, "continuous_recording", None),
                    "window_max_samples",
                    configured,
                )
            )
        except (TypeError, ValueError):
            buffered = configured
        return max(1, min(configured, buffered) if buffered else configured)

    def _parse_frame_time(raw: Any) -> datetime | None:
        if isinstance(raw, datetime):
            return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
        if isinstance(raw, str):
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=UTC)
                return parsed.astimezone(UTC)
            except ValueError:
                return None
        return None

    def _probe_activity(anchor: datetime, policy: WindowPolicy) -> list[datetime]:
        """Synthesise activity that widens a probe window to ``max_side_seconds``.

        The first story pass must be able to see entities near the *maximum*
        edge; sampling only the base ±5 s window makes adaptive extension
        unreachable for buffer-backed footage.
        """
        step = max(0.0, float(policy.step_seconds))
        if step <= 0:
            return []
        probe: list[datetime] = []
        before = max(0.0, float(policy.pre_seconds)) + step
        after = max(0.0, float(policy.post_seconds)) + step
        max_side = max(0.0, float(policy.max_side_seconds))
        while after <= max_side:
            probe.append(anchor + timedelta(seconds=after))
            after += step
        while before <= max_side:
            probe.append(anchor - timedelta(seconds=before))
            before += step
        return probe

    def _window_from_payload(payload: Any) -> TimeWindow | None:
        if not isinstance(payload, dict):
            return None
        start = _parse_frame_time(payload.get("start"))
        end = _parse_frame_time(payload.get("end"))
        if start is None or end is None or end <= start:
            return None
        try:
            extended_before = float(payload.get("extended_before", 0.0) or 0.0)
            extended_after = float(payload.get("extended_after", 0.0) or 0.0)
        except (TypeError, ValueError):
            extended_before = extended_after = 0.0
        return TimeWindow(
            start=start,
            end=end,
            extended_before=extended_before,
            extended_after=extended_after,
        )

    async def _media_bounds_for_event(evt: Any) -> TimeWindow | None:
        """Resolve the persisted media span for an event."""
        bounds, _duration_unavailable = await _media_bounds_state(evt)
        return bounds

    async def _media_bounds_state(evt: Any) -> tuple[TimeWindow | None, bool]:
        """Resolve the persisted media span and whether its duration is unknown.

        The returned flag is true when a media file exists but neither metadata
        nor the duration probe can establish its duration. Fallback ordering is
        owned by :func:`resolve_media_bounds`; this wrapper only maps the
        resolved bounds back to ``TimeWindow``.
        """
        metadata = getattr(evt, "metadata", None)
        metadata = metadata if isinstance(metadata, dict) else {}
        resolution = await resolve_media_bounds(
            evt,
            media_dir,
            app.state.clip_duration_probe,
            stored_window=metadata.get("window"),
        )
        bounds = resolution.bounds
        if bounds is None:
            return None, resolution.duration_unavailable
        return TimeWindow(start=bounds.start, end=bounds.end), resolution.duration_unavailable

    def _recorder_has_buffer(camera_id: str) -> bool:
        recorder = getattr(app.state, "continuous_recorder", None)
        if recorder is None:
            return False
        check = getattr(recorder, "has_buffer", None)
        if callable(check):
            try:
                return bool(check(camera_id))
            except Exception:  # noqa: BLE001 - capability probe is best effort
                return False
        rings = getattr(recorder, "_rings", None)
        if isinstance(rings, dict):
            return camera_id in rings
        return False

    def _window_exceeds(window: TimeWindow, extent: tuple[datetime, datetime] | None) -> bool:
        if extent is None:
            return False
        tolerance = timedelta(seconds=0.5)
        start, end = extent
        return window.start < start - tolerance or window.end > end + tolerance

    def _clamp_window(window: TimeWindow, extent: tuple[datetime, datetime]) -> TimeWindow:
        start, end = extent
        clamped_start = max(window.start, start)
        clamped_end = min(window.end, end)
        if clamped_end <= clamped_start:
            return window
        return TimeWindow(
            start=clamped_start,
            end=clamped_end,
            extended_before=window.extended_before,
            extended_after=window.extended_after,
        )

    async def _gather_timed_frames(
        evt: Any,
        window: TimeWindow,
        *,
        explicit_samples: Any = (),
        explicit_times: Any = (),
        activity: Any = (),
    ) -> tuple[list[TimedFrame], str]:
        samples = list(explicit_samples or [])
        if samples:
            parsed_times = [
                moment
                for moment in (_parse_frame_time(raw) for raw in (explicit_times or ()))
                if moment is not None
            ]
            if len(parsed_times) != len(samples):
                parsed_times = evenly_spaced_times(window.start, window.end, len(samples))
            return [
                TimedFrame(at=at, data=bytes(data))
                for at, data in zip(parsed_times, samples, strict=False)
            ], "event"

        camera_id = str(getattr(evt, "camera_id", "") or "")
        anchor = getattr(evt, "timestamp", None)
        recorder = getattr(app.state, "continuous_recorder", None)
        window_samples = getattr(recorder, "window_samples", None) if recorder is not None else None
        if callable(window_samples) and isinstance(anchor, datetime):
            try:
                buffered = list(
                    window_samples(
                        camera_id,
                        anchor,
                        activity=activity,
                        max_samples=_max_story_samples(),
                    )
                )
            except Exception as buffer_err:  # noqa: BLE001 - buffer is best effort
                logger.debug("Buffered story frames unavailable: %s", buffer_err)
                buffered = []
            timed = [
                TimedFrame(at=sample.at, data=sample.data)
                for sample in buffered
                if isinstance(getattr(sample, "at", None), datetime)
                and isinstance(getattr(sample, "data", None), (bytes, bytearray))
            ]
            if timed:
                return timed, "buffer"

        media_uri = getattr(evt, "media_uri", None)
        extractor = _story_clip_extractor()
        if media_uri and extractor.available:
            for candidate in media_path_candidates(media_uri, media_dir):
                if not candidate.is_file():
                    continue
                try:
                    frames = await asyncio.to_thread(
                        extractor.extract,
                        candidate,
                        count=_max_story_samples(),
                        duration=window.duration_seconds,
                    )
                except Exception as extract_err:  # noqa: BLE001 - decode is best effort
                    logger.debug("Clip decode failed for %s: %s", candidate, extract_err)
                    frames = []
                if frames:
                    times = evenly_spaced_times(window.start, window.end, len(frames))
                    return [
                        TimedFrame(at=at, data=data)
                        for at, data in zip(times, frames, strict=False)
                    ], "clip"
        return [], "none"

    async def _resolve_story_window(
        camera_id: str,
        anchor: datetime,
        timed: list[TimedFrame],
        policy: WindowPolicy,
    ) -> tuple[TimeWindow, list[datetime]]:
        observations: list[Any] = []
        detector = getattr(active_event_service, "light_ml_detector", None)
        analyzer = getattr(detector, "analyze_timed_frames", None)
        if callable(analyzer) and timed:
            try:
                story_threshold = _story_detector_confidence_threshold(camera_id)
                try:
                    result = analyzer(
                        timed,
                        camera_id=camera_id,
                        confidence_threshold=story_threshold,
                    )
                except TypeError:
                    result = analyzer(timed, camera_id=camera_id)
                if inspect.isawaitable(result):
                    result = await result
                observations = list(getattr(result, "observations", []) or [])
            except Exception as analyze_err:  # noqa: BLE001 - first pass is best effort
                logger.debug("Story first pass failed for %s: %s", camera_id, analyze_err)
        story_cfg = _story_settings()
        activity = activity_times(
            observations,
            min_confidence=float(getattr(story_cfg, "min_track_confidence", 0.35) or 0.35),
        )
        return resolve_window(anchor, activity, policy), activity

    def _window_payload(window: TimeWindow) -> dict[str, Any]:
        return {
            "start": window.start.isoformat(),
            "end": window.end.isoformat(),
            "extended_before": round(float(window.extended_before), 3),
            "extended_after": round(float(window.extended_after), 3),
            "duration_seconds": round(float(window.duration_seconds), 3),
        }

    async def _extend_stored_buffer_clip(
        evt: Any,
        window: TimeWindow,
        activity: list[datetime],
        *,
        has_buffer: bool,
        source_extent: tuple[datetime, datetime] | None,
    ) -> tuple[TimeWindow | None, Any]:
        """Re-encode a buffer-backed clip when the resolved window needs it.

        The extension is not limited to ``frames_source == "buffer"``: a
        provider clip backed by a rolling buffer can still be widened. It is
        skipped only when the stored clip already covers the resolved window
        and the camera owns no buffer. Returns the actual encoded span plus the
        encoder's ``ClipWindowInfo`` (or ``None``) so the caller can persist the
        clip's real audio state.
        """
        exceeds = _window_exceeds(window, source_extent)
        if not has_buffer and not exceeds:
            return None, None
        if source_extent is not None and not exceeds:
            return None, None
        recorder = getattr(app.state, "continuous_recorder", None)
        info_fn = getattr(recorder, "clip_window_info", None) if recorder is not None else None
        legacy_fn = getattr(recorder, "clip_window", None) if recorder is not None else None
        if not callable(info_fn) and not callable(legacy_fn):
            return None, None
        camera_id = str(getattr(evt, "camera_id", "") or "")
        anchor = getattr(evt, "timestamp", None)
        if not camera_id or not isinstance(anchor, datetime):
            return None, None
        actual_window: TimeWindow = window
        info: Any = None
        try:
            if callable(info_fn):
                info = info_fn(
                    camera_id,
                    anchor,
                    duration=window.duration_seconds,
                    activity=activity,
                )
                if inspect.isawaitable(info):
                    info = await info
                if info is None:
                    return None, None
                clip = getattr(info, "path", None)
                info_window = getattr(info, "window", None)
                if isinstance(info_window, TimeWindow):
                    actual_window = info_window
            else:
                assert callable(legacy_fn)
                clip = legacy_fn(
                    camera_id,
                    anchor,
                    duration=window.duration_seconds,
                    activity=activity,
                )
                if inspect.isawaitable(clip):
                    clip = await clip
        except Exception as clip_err:  # noqa: BLE001 - clip extension is best effort
            logger.debug("Story clip extension failed for %s: %s", camera_id, clip_err)
            return None, None
        if clip is None:
            return None, None
        media_uri = getattr(evt, "media_uri", None)
        if not media_uri:
            return None, None
        target = next(
            (path for path in media_path_candidates(media_uri, media_dir) if path.parent.exists()),
            None,
        )
        if target is None:
            return None, None
        try:
            if isinstance(clip, (bytes, bytearray)):
                target.write_bytes(bytes(clip))
            else:
                await asyncio.to_thread(os.replace, Path(clip), target)
        except OSError as clip_err:
            logger.debug("Story clip adoption failed for %s: %s", camera_id, clip_err)
            return None, None
        return actual_window, info

    def _mark_story_partial(metadata: dict[str, Any], *, reason: str) -> None:
        """Mark the serialized story and pass2 audit block as partial."""
        story_payload = metadata.get("story")
        if isinstance(story_payload, dict):
            story_payload["partial"] = True
            story_payload["partial_reason"] = reason
        pass2_payload = metadata.get("pass2")
        if isinstance(pass2_payload, dict):
            pass2_payload["partial"] = True
            pass2_payload["partial_reason"] = reason

    async def _on_clip_ready(evt: Any) -> None:
        try:
            metadata = evt.metadata if isinstance(getattr(evt, "metadata", None), dict) else {}
            explicit_samples = metadata.pop("clip_frame_samples", None) or []
            explicit_times = metadata.pop("clip_frame_times", None) or []
            if explicit_samples:
                metadata["clip_frame_samples_count"] = len(explicit_samples)
            if active_repo is not None:
                await active_repo.save(evt)
            await app.state.broadcast_hub.broadcast_event(evt)

            # AI-disabled local candidates still persist and broadcast the
            # pass-1 event, but skip media enrichment and the pass-2
            # notification. Provider cloud events keep their normal
            # enrichment even when a `both`-mode camera disables local AI.
            is_local_candidate = bool(metadata.get("local_candidate"))
            if is_local_candidate and not _detection_ai_enabled(
                _camera_config(str(getattr(evt, "camera_id", "") or ""))
            ):
                return

            anchor = getattr(evt, "timestamp", None)
            if not isinstance(anchor, datetime):
                anchor = datetime.now(UTC)
            policy = _story_window_policy()
            camera_id = str(getattr(evt, "camera_id", "") or "")
            has_buffer = _recorder_has_buffer(camera_id)
            media_bounds_window, media_duration_unavailable = await _media_bounds_state(evt)
            source_extent = (
                (media_bounds_window.start, media_bounds_window.end)
                if media_bounds_window is not None
                else None
            )
            media_bounds = (
                MediaBounds(start=media_bounds_window.start, end=media_bounds_window.end)
                if media_bounds_window is not None
                else None
            )
            capped_by_source = False

            persisted_window = _window_from_payload(metadata.get("story_window"))
            persisted_activity = [
                moment
                for moment in (
                    _parse_frame_time(raw) for raw in (metadata.get("story_activity") or ())
                )
                if moment is not None
            ]
            activity: list[datetime] = []
            if persisted_window is not None:
                # A local candidate already resolved (and encoded) this window;
                # reuse it so the clip and the analysis share one span.
                window = persisted_window
                activity = persisted_activity
                if source_extent is not None:
                    capped_by_source = _window_exceeds(window, source_extent)
                    window = _clamp_window(window, source_extent)
                timed, frames_source = await _gather_timed_frames(
                    evt,
                    window,
                    explicit_samples=explicit_samples,
                    explicit_times=explicit_times,
                    activity=activity,
                )
            else:
                base_window = resolve_window(anchor, [], policy)
                probe_activity = _probe_activity(anchor, policy)
                probe_window = (
                    resolve_window(anchor, probe_activity, policy)
                    if probe_activity
                    else base_window
                )
                if source_extent is not None:
                    probe_window = _clamp_window(probe_window, source_extent)
                timed, frames_source = await _gather_timed_frames(
                    evt,
                    probe_window,
                    explicit_samples=explicit_samples,
                    explicit_times=explicit_times,
                    activity=probe_activity,
                )
                window = base_window
                if timed and active_event_service is not None:
                    window, activity = await _resolve_story_window(camera_id, anchor, timed, policy)
                    if source_extent is not None:
                        capped_by_source = _window_exceeds(window, source_extent)
                        window = _clamp_window(window, source_extent)
                    if window != probe_window:
                        extended, extended_source = await _gather_timed_frames(
                            evt,
                            window,
                            explicit_samples=explicit_samples,
                            explicit_times=explicit_times,
                            activity=activity,
                        )
                        if extended:
                            timed, frames_source = extended, extended_source

            updated = evt
            enrichment_succeeded = False
            if active_event_service is not None:
                try:
                    evt_id = str(getattr(evt, "id", "") or "")
                    enriched = await active_event_service.enrich_event_from_media(
                        evt_id,
                        [frame.data for frame in timed],
                        timed_frames=timed or None,
                        window=_window_payload(window),
                        frames_source=frames_source,
                        media_bounds=media_bounds,
                    )
                    if enriched is not None:
                        if enriched.media_uri is None and getattr(evt, "media_uri", None):
                            enriched.media_uri = evt.media_uri
                        if isinstance(getattr(enriched, "metadata", None), dict):
                            enriched.metadata.pop("clip_frame_samples", None)
                            enriched.metadata.pop("clip_frame_times", None)
                        extended_window, extended_info = await _extend_stored_buffer_clip(
                            enriched,
                            window,
                            activity,
                            has_buffer=has_buffer,
                            source_extent=source_extent,
                        )
                        if extended_window is not None and isinstance(enriched.metadata, dict):
                            enriched.metadata["clip_started_at"] = extended_window.start.isoformat()
                            enriched.metadata["clip_duration_seconds"] = (
                                extended_window.duration_seconds
                            )
                            enriched.metadata["clip_source"] = "buffer"
                            audio_status = getattr(extended_info, "audio_status", None)
                            if audio_status:
                                enriched.metadata["audio_state"] = audio_status
                                enriched.metadata["audio_reason"] = getattr(
                                    extended_info, "audio_reason", None
                                )
                                audio_duration = getattr(
                                    extended_info, "audio_duration_seconds", None
                                )
                                enriched.metadata["audio_duration_seconds"] = audio_duration
                                if audio_status in ("audio_present", "audio_partial"):
                                    enriched.metadata["audio_started_at"] = (
                                        extended_window.start.isoformat()
                                    )
                                    if audio_duration is not None:
                                        enriched.metadata["audio_ended_at"] = (
                                            extended_window.start
                                            + timedelta(
                                                seconds=min(
                                                    audio_duration,
                                                    extended_window.duration_seconds,
                                                )
                                            )
                                        ).isoformat()
                                classification = enriched.metadata.get("audio_classification")
                                if isinstance(classification, dict) and classification.get("label"):
                                    # The media changed after analysis: the label is
                                    # retained only for the span that was analyzed.
                                    classification["status"] = "audio_partial"
                                    classification["reason"] = "media_extended_after_analysis"
                            if (
                                abs(extended_window.duration_seconds - window.duration_seconds)
                                > 0.5
                            ):
                                _mark_story_partial(
                                    enriched.metadata, reason="analysis_window_subset"
                                )
                        if media_duration_unavailable and isinstance(enriched.metadata, dict):
                            _mark_story_partial(
                                enriched.metadata, reason="media_duration_unavailable"
                            )
                        updated = enriched
                        pass2 = enriched.metadata.get("pass2")
                        pass2 = pass2 if isinstance(pass2, dict) else {}
                        enrichment_succeeded = bool(pass2.get("analyzed"))
                        story_window = enriched.metadata.get("window")
                        if (
                            capped_by_source
                            and extended_window is None
                            and isinstance(story_window, dict)
                        ):
                            story_window["capped_by_source"] = True
                        if active_repo is not None:
                            await active_repo.save(updated)
                        await app.state.broadcast_hub.broadcast_event(updated)
                except Exception as enrich_err:
                    logger.warning(
                        "Second-pass enrichment failed for %s: %s",
                        getattr(evt, "id", "?"),
                        enrich_err,
                    )
                    enrichment_succeeded = False

            pass2 = updated.metadata.get("pass2") if isinstance(updated.metadata, dict) else None
            pass2 = pass2 if isinstance(pass2, dict) else {}
            story_cfg = _story_settings()
            requires_change = bool(getattr(story_cfg, "notification_requires_change", True))
            changed = bool(pass2.get("changed")) if requires_change else True
            digest = pass2.get("digest")
            already_notified = bool(digest) and digest == pass2.get("notified_digest")
            if (
                enrichment_succeeded
                and changed
                and digest
                and not already_notified
                and active_event_service is not None
                and active_event_service.notification is not None
                and active_event_service.should_notify(updated, pass_num=2)
            ):
                try:
                    # Dispatch in-place notification update via X-Sequence-ID
                    target = active_event_service.notification_target or "default"
                    message = active_event_service.build_notification_message(updated)
                    delivered = await active_event_service.notification.send_notification(
                        event=updated, target=target, message=message
                    )
                    if delivered is not False:
                        pass2["notified_digest"] = digest
                    delivery_written = isinstance(updated.metadata, dict) and bool(
                        updated.metadata.get("notification_delivery")
                    )
                    if active_repo is not None and (delivered is not False or delivery_written):
                        await active_repo.save(updated)
                    if delivered is False:
                        logger.debug("Notification for event %s was not delivered", updated.id)
                except Exception as notify_err:
                    logger.warning(
                        "Second-pass notification update failed for %s: %s",
                        getattr(updated, "id", "?"),
                        notify_err,
                    )
        except Exception as clip_err:  # pragma: no cover - defensive
            logger.warning("Clip-ready handling failed: %s", clip_err)

    def _camera_config(camera_id: str) -> Any | None:
        cameras = getattr(active_config, "cameras", None) if active_config is not None else None
        for cam in cameras or []:
            if str(getattr(cam, "id", "")) == camera_id:
                return cam
        return None

    def _global_local_enabled() -> bool:
        continuous = getattr(active_config, "continuous_recording", None)
        return bool(getattr(continuous, "local_detection_enabled", False))

    def _detection_mode_for(cam: Any | None) -> str:
        return resolve_detection_mode(
            getattr(cam, "detection_mode", None) if cam is not None else None,
            global_local_enabled=_global_local_enabled(),
        )

    def _detection_ai_enabled(cam: Any | None) -> bool:
        return bool(getattr(cam, "detection_ai_enabled", True))

    def _is_ring_camera(cam: Any | None) -> bool:
        if cam is None:
            return False
        provider = getattr(cam, "native_provider", None) or getattr(cam, "provider", None)
        return str(provider or "").strip().lower() == "ring"

    def _candidate_token(candidate_id: Any, at: datetime) -> str:
        raw = str(candidate_id or "").strip()
        if raw:
            return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)
        return at.strftime("%Y%m%d_%H%M%S_%f")

    def _local_clip_seconds(cam: Any | None, candidate: Any) -> float:
        raw = getattr(candidate, "clip_seconds", 0.0)
        try:
            if raw and float(raw) > 0:
                return float(raw)
        except (TypeError, ValueError):
            pass
        if cam is not None:
            configured = getattr(cam, "detection_clip_seconds", None)
            try:
                if configured and float(configured) > 0:
                    return float(configured)
            except (TypeError, ValueError):
                pass
            try:
                return float(getattr(cam, "record_duration", 10.0) or 10.0)
            except (TypeError, ValueError):
                pass
        return 10.0

    def _persist_local_snapshot(
        camera_id: str, at: datetime, frame: bytes, candidate_id: Any
    ) -> str | None:
        try:
            dest_dir = Path(media_dir) / "snapshots" / "events"
            dest_dir.mkdir(parents=True, exist_ok=True)
            token = _candidate_token(candidate_id, at)
            name = f"{camera_id}_local_{token}.jpg"
            (dest_dir / name).write_bytes(frame)
            return f"/media/snapshots/events/{name}"
        except OSError as exc:
            logger.debug("Local candidate snapshot write failed: %s", exc)
            return None

    async def _probe_local_clip_window(
        dest: Path, clip_window: TimeWindow | None, requested_at: datetime
    ) -> TimeWindow | None:
        """Probe a persisted local clip and derive the actual span."""
        probe = getattr(app.state, "clip_duration_probe", None)
        if not callable(probe):
            return clip_window
        try:
            probed = await asyncio.to_thread(probe, dest)
        except Exception as exc:  # noqa: BLE001 - probing is best effort
            logger.debug("Local clip duration probe failed for %s: %s", dest, exc)
            probed = None
        if probed is None or float(probed) <= 0:
            return clip_window
        duration = float(probed)
        if clip_window is not None:
            if duration < clip_window.duration_seconds - 0.05:
                start = clip_window.end - timedelta(seconds=duration)
            else:
                start = clip_window.start
        else:
            start = requested_at
        return TimeWindow(start=start, end=start + timedelta(seconds=duration))

    async def _acquire_local_clip(
        camera_id: str,
        at: datetime,
        duration: float,
        cam: Any | None,
        *,
        window: TimeWindow | None = None,
        activity: list[datetime] | None = None,
    ) -> tuple[Any, TimeWindow | None]:
        """Acquire a clip and the span the encoder actually claims, when known."""
        seam = getattr(app.state, "local_clip_recorder", None)
        if seam is not None:
            result = seam(camera_id, duration)
            if inspect.isawaitable(result):
                result = await result
            return result, None
        if _is_ring_camera(cam):
            ring_native = getattr(app.state, "ring_native", None)
            record = getattr(ring_native, "record_clip", None)
            if callable(record):
                return await record(camera_id, duration), None
            return None, None
        recorder = getattr(app.state, "continuous_recorder", None)
        if recorder is not None:
            info_fn = getattr(recorder, "clip_window_info", None)
            try:
                clip_duration = window.duration_seconds if window is not None else duration
                if callable(info_fn):
                    info = info_fn(
                        camera_id,
                        at,
                        duration=clip_duration,
                        activity=activity or (),
                    )
                    if inspect.isawaitable(info):
                        info = await info
                    if info is not None:
                        info_window = getattr(info, "window", None)
                        return getattr(info, "path", None), (
                            info_window if isinstance(info_window, TimeWindow) else None
                        )
                else:
                    clip = recorder.clip_window(
                        camera_id,
                        at,
                        duration=clip_duration,
                        activity=activity or (),
                    )
                    if inspect.isawaitable(clip):
                        clip = await clip
                    if clip is not None:
                        # A legacy buffered double only returns a path: the
                        # resolved window is the best available span.
                        return clip, window
            except Exception as clip_err:  # noqa: BLE001 - try the live fallback
                logger.debug("Buffered local clip unavailable for %s: %s", camera_id, clip_err)
        manager = getattr(app.state, "native_stream_manager", None)
        clip_fn = getattr(manager, "clip", None) if manager is not None else None
        if callable(clip_fn):
            return await clip_fn(camera_id, duration), None
        return None, None

    async def _record_local_clip(
        camera_id: str,
        at: datetime,
        duration: float,
        cam: Any | None,
        candidate_id: Any,
        *,
        window: TimeWindow | None = None,
        activity: list[datetime] | None = None,
    ) -> tuple[str | None, TimeWindow | None]:
        """Capture and move a local clip under the persistent media root.

        Returns the media URI and the actual persisted span when it can be
        established from the encoder result or a duration probe.
        """
        requested_at = datetime.now(UTC)
        try:
            source, clip_window = await _acquire_local_clip(
                camera_id,
                at,
                duration,
                cam,
                window=window,
                activity=activity,
            )
        except Exception as clip_err:  # noqa: BLE001 - clip is best effort
            logger.warning("Local candidate clip capture failed for %s: %s", camera_id, clip_err)
            return None, None
        if source is None:
            return None, None
        source_path: Path | None = None
        try:
            if isinstance(source, (bytes, bytearray)):
                data = bytes(source)
                suffix = ".mp4"
            else:
                source_path = Path(source)
                suffix = source_path.suffix or ".mp4"
            dest_dir = Path(media_dir) / "events"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{camera_id}_local_{_candidate_token(candidate_id, at)}{suffix}"
            if source_path is not None:
                try:
                    # Move rather than copy: the buffered/Ring source file must
                    # not survive as an unreferenced clip once adopted.
                    await asyncio.to_thread(os.replace, source_path, dest)
                except OSError:
                    # Cross-device move: copy then unlink the source.
                    data = await asyncio.to_thread(source_path.read_bytes)
                    await asyncio.to_thread(dest.write_bytes, data)
                    with suppress(OSError):
                        await asyncio.to_thread(source_path.unlink)
            else:
                await asyncio.to_thread(dest.write_bytes, data)
        except OSError as clip_err:
            logger.warning(
                "Local candidate clip persistence failed for %s: %s", camera_id, clip_err
            )
            return None, None
        return (
            f"/media/events/{dest.name}",
            await _probe_local_clip_window(dest, clip_window, requested_at),
        )

    def _dedupe_window() -> float:
        return float(
            getattr(
                getattr(active_config, "continuous_recording", None),
                "dedupe_window_seconds",
                60.0,
            )
        )

    async def _on_local_candidate(candidate: Any) -> None:
        """Persist a local candidate: dedupe, snapshot, AI event, and clip."""
        try:
            camera_id = str(getattr(candidate, "camera_id", "") or "")
            at = getattr(candidate, "at", None)
            if not camera_id or not isinstance(at, datetime) or active_event_service is None:
                return
            cam = _camera_config(camera_id)
            mode = _detection_mode_for(cam)
            ai_enabled = _detection_ai_enabled(cam)
            candidate_id = getattr(candidate, "candidate_id", None)
            recorder = getattr(app.state, "continuous_recorder", None)
            camera_has_buffer = _recorder_has_buffer(camera_id)
            window = _dedupe_window()
            recent: list[Any] = []
            if active_repo is not None:
                try:
                    recent = await active_repo.find(
                        camera_id=camera_id,
                        start_time=at - timedelta(seconds=window),
                        end_time=at + timedelta(seconds=window),
                        limit=20,
                    )
                except Exception as find_err:  # noqa: BLE001 - dedupe is best effort
                    logger.debug("Local candidate lookup failed: %s", find_err)
            target = choose_dedupe_target(recent, at=at, window_seconds=window, source="local")
            if target is not None:
                if recorder is not None:
                    recorder.note_candidate_suppressed(camera_id, "provider_event_in_window")
                return

            story_policy = _story_window_policy()
            story_window = resolve_window(at, [], story_policy)
            story_activity: list[datetime] = []
            probe_activity = _probe_activity(at, story_policy)
            window_samples = (
                getattr(recorder, "window_samples", None) if recorder is not None else None
            )
            if callable(window_samples) and active_event_service is not None:
                try:
                    buffered = list(
                        window_samples(
                            camera_id,
                            at,
                            activity=probe_activity,
                            max_samples=_max_story_samples(),
                        )
                    )
                    timed = [
                        TimedFrame(at=sample.at, data=sample.data)
                        for sample in buffered
                        if isinstance(getattr(sample, "at", None), datetime)
                        and isinstance(getattr(sample, "data", None), (bytes, bytearray))
                    ]
                    if timed:
                        story_window, story_activity = await _resolve_story_window(
                            camera_id, at, timed, story_policy
                        )
                except Exception as story_err:  # noqa: BLE001 - first pass is best effort
                    logger.debug("Local candidate story window failed: %s", story_err)

            frame = getattr(candidate, "frame", b"")
            frame = frame if isinstance(frame, bytes) else b""
            payload: dict[str, Any] = {
                "image": frame,
                "event_id": candidate_id,
                "metadata": {
                    "kind": "local_motion",
                    "local_candidate": True,
                    "motion_score": getattr(candidate, "motion_score", 0.0),
                    "timestamp": at.isoformat(),
                    "local_provider": getattr(candidate, "provider", "") or "",
                    "detection_mode": mode,
                    "ai_enabled": ai_enabled,
                },
            }
            if not ai_enabled:
                payload["skip_ai"] = True

            duration = _local_clip_seconds(cam, candidate)
            # Ring on-demand sessions are slow to establish: start the clip
            # before the vision cascade and await it afterwards so a slow tier
            # does not delay the post-trigger session.
            ring_clip_task: asyncio.Task[Any] | None = None
            if _is_ring_camera(cam):
                ring_clip_task = asyncio.create_task(
                    _record_local_clip(
                        camera_id,
                        at,
                        duration,
                        cam,
                        candidate_id,
                        window=story_window,
                        activity=story_activity,
                    )
                )

            event = await active_event_service.classify_raw_event(camera_id, payload)
            if not should_persist_local_candidate(event, ai_enabled=ai_enabled):
                # No-detection abstention: drop before any row, snapshot,
                # broadcast or clip is written. A pre-started Ring clip is
                # cancelled and any file it produced is removed.
                if ring_clip_task is not None:
                    ring_clip_task.cancel()
                    dropped_media: Any = None
                    with suppress(asyncio.CancelledError, Exception):
                        dropped_media = await ring_clip_task
                    dropped_uri = (
                        dropped_media[0] if isinstance(dropped_media, tuple) else dropped_media
                    )
                    if isinstance(dropped_uri, str):
                        for path in media_path_candidates(dropped_uri, media_dir):
                            with suppress(OSError):
                                await asyncio.to_thread(path.unlink)
                if recorder is not None:
                    try:
                        recorder.note_candidate_ai(camera_id, classified=False)
                    except Exception as note_err:  # noqa: BLE001 - counters are best effort
                        logger.debug("Local detection AI counter failed: %s", note_err)
                return

            if frame:
                snapshot_uri = _persist_local_snapshot(camera_id, at, frame, candidate_id)
                if snapshot_uri is not None:
                    event.snapshot_uri = snapshot_uri
            if isinstance(event.metadata, dict):
                # Persist the resolved window so `_on_clip_ready` analyses the
                # exact same span that the clip encoder used.
                event.metadata["story_window"] = _window_payload(story_window)
                event.metadata["story_activity"] = [moment.isoformat() for moment in story_activity]
            await active_event_service.process_event(event)
            await app.state.broadcast_hub.broadcast_event(event)

            if recorder is not None:
                try:
                    if ai_enabled:
                        recorder.note_candidate_ai(
                            camera_id,
                            classified=event.category != EventCategory.ABSTAINED,
                        )
                    else:
                        recorder.note_candidate_ai_skipped(camera_id)
                except Exception as note_err:  # noqa: BLE001 - counters are best effort
                    logger.debug("Local detection AI counter failed: %s", note_err)

            if ring_clip_task is not None:
                media_uri, clip_window = await ring_clip_task
            else:
                media_uri, clip_window = await _record_local_clip(
                    camera_id,
                    at,
                    duration,
                    cam,
                    candidate_id,
                    window=story_window,
                    activity=story_activity,
                )
            if media_uri is not None:
                event.media_uri = media_uri
                if isinstance(event.metadata, dict):
                    if isinstance(clip_window, TimeWindow):
                        # The persisted clip is the source of truth: replace the
                        # requested analysis span with the actual media span.
                        requested_window = story_window
                        story_window = clip_window
                        story_activity = [
                            moment
                            for moment in story_activity
                            if story_window.start <= moment <= story_window.end
                        ]
                        event.metadata["story_window"] = _window_payload(story_window)
                        event.metadata["story_activity"] = [
                            moment.isoformat() for moment in story_activity
                        ]
                        event.metadata["clip_started_at"] = story_window.start.isoformat()
                        event.metadata["clip_duration_seconds"] = story_window.duration_seconds
                        event.metadata["clip_source"] = "buffer"
                        underflow = (
                            story_window.duration_seconds < requested_window.duration_seconds - 0.75
                        )
                        pre_roll_missing = story_window.start > requested_window.start + (
                            timedelta(seconds=0.5)
                        )
                        event.metadata["clip_partial"] = underflow or pre_roll_missing
                        if underflow:
                            event.metadata["clip_partial_reason"] = "buffer_underflow"
                        elif pre_roll_missing:
                            event.metadata["clip_partial_reason"] = "pre_roll_unavailable"
                        else:
                            event.metadata["clip_partial_reason"] = None
                    elif camera_has_buffer:
                        # No trustworthy span: do not claim a duration the media
                        # cannot prove. `_on_clip_ready` probes the file instead.
                        event.metadata["clip_partial"] = True
                        event.metadata["clip_partial_reason"] = "media_duration_unavailable"
                if active_repo is not None:
                    await active_repo.save(event)
                if recorder is not None:
                    try:
                        recorder.note_candidate_recorded(camera_id)
                    except Exception as note_err:  # noqa: BLE001 - counters are best effort
                        logger.debug("Local detection record counter failed: %s", note_err)

            await app.state.on_clip_ready(event)
        except Exception as candidate_err:  # noqa: BLE001 - candidate handling is best effort
            logger.warning("Local candidate handling failed: %s", candidate_err)

    async def ingest_native_event(camera_id: str, payload: dict[str, Any]) -> Any:
        """Ingest a provider event, adopting a recent local candidate id when present."""
        service = getattr(app.state, "event_service", None)
        if service is None:
            raise RuntimeError("Native event ingestion requires an event service")
        if isinstance(payload, dict):
            metadata = payload.get("metadata")
            raw_ts = metadata.get("timestamp") if isinstance(metadata, dict) else None
            at = parse_event_timestamp(raw_ts)
            window = _dedupe_window()
            repo = getattr(app.state, "repository", None)
            recent: list[Any] = []
            if repo is not None:
                try:
                    recent = await repo.find(
                        camera_id=camera_id,
                        start_time=at - timedelta(seconds=window),
                        end_time=at + timedelta(seconds=window),
                        limit=20,
                    )
                except Exception as find_err:  # noqa: BLE001 - dedupe is best effort
                    logger.debug("Native event dedupe lookup failed: %s", find_err)
            target = choose_dedupe_target(recent, at=at, window_seconds=window, source="provider")
            if target is not None:
                payload["event_id"] = target.id
        return await service.ingest_raw_event(camera_id, payload)

    app.state.on_local_candidate = _on_local_candidate
    app.state.ingest_native_event = ingest_native_event

    # Attach application state. Resolve the optional local-control key once so
    # production, viewer, HA, and tests share one source of truth.
    app.state.config = active_config
    app.state.api_key = (
        getattr(active_config, "api_key", None) or os.getenv("LOOKOUT_API_KEY") or None
    )
    app.state.config_path = resolved_config_path
    app.state.config_path_explicit = config_path is not None or (
        config is None and ("LOOKOUT_CONFIG" in os.environ or resolved_config_path.exists())
    )
    app.state.is_configured = is_configured
    app.state.config_load_error = config_load_error
    app.state.notification_runtime = notification
    app.state.repository = active_repo
    app.state.saved_searches = _build_saved_search_repository()
    app.state.event_service = active_event_service
    app.state.broadcast_event = _broadcast_event
    app.state.media_dir = media_dir
    app.state.clip_duration_probe = lambda path: _story_clip_extractor().probe_duration(path)
    # Reads share one cached probe so a stored story is clamped to the same
    # media bounds the write path used, without re-probing every poll.
    app.state.media_duration_probe = CachedDurationProbe(
        lambda path: app.state.clip_duration_probe(path)
    )
    app.state.native_settings = native_settings
    app.state.vision_adapter = active_vision
    app.state.face_recognition = active_faces
    app.state.photo_matcher = active_photo_matcher
    app.state.reference_cropper = reference_cropper
    app.state.immich_gallery = immich_gallery
    app.state.audio_classifier = active_audio
    app.state.audio_provisioner = audio_provisioner
    app.state.audio_validation = (
        audio_provisioner.read_last_validation() if audio_provisioner is not None else None
    )
    app.state.audio_provisioning_lock = asyncio.Lock()
    app.state.audio_model_factory = None
    app.state.media_audio_extractor = media_audio
    app.state.audio_capability_detector = CameraAudioCapabilityDetector(
        ffprobe_path=str(
            getattr(getattr(active_config, "transcode", None), "ffprobe_path", None) or "ffprobe"
        )
    )
    app.state.broadcast_hub = SSEBroadcastHub()
    app.state.custom_entities = {}
    app.state.sd_coverage = None

    app.state.repository_fallback_error = repository_fallback_error
    app.state.runtime_health_config = runtime_health_config
    app.state.started_at = datetime.now(UTC)
    app.state.runtime_health_probe = RuntimeHealthProbe(
        config=runtime_health_config,
        state=app.state,
        repository=active_repo,
    )
    app.state.runtime_health_monitor = RuntimeHealthMonitor(
        app.state.runtime_health_probe,
        state=app.state,
        check_interval_seconds=runtime_health_config.check_interval_seconds,
        alert_interval_seconds=runtime_health_config.alert_interval_seconds,
    )

    audit_db = ":memory:"
    if (
        active_config
        and getattr(active_config, "storage", None) is not None
        and active_config.storage.database_path
    ):
        audit_db = active_config.storage.database_path
    app.state.audit_logger = AuditLogger(db_path=audit_db)

    app.state.media_retention_worker = None
    sqlite_repository_type = (
        SqliteEventRepository if isinstance(SqliteEventRepository, type) else None
    )
    if sqlite_repository_type is not None and isinstance(active_repo, sqlite_repository_type):
        retention_storage = (
            active_config.storage
            if (active_config is not None and getattr(active_config, "storage", None) is not None)
            else StorageConfig()
        )
        app.state.media_retention_worker = MediaRetentionWorker(
            repository=active_repo,
            routine_retention_days=retention_storage.routine_retention_days,
            critical_retention_days=retention_storage.critical_retention_days,
            audit_logger=app.state.audit_logger,
            check_interval_seconds=retention_storage.cleanup_interval_seconds,
            base_path=media_dir,
        )

    # Native ingestion: one embedded go2rtc manager shared by all native adapters.
    native_manager = NativeStreamManager(config=active_config)
    app.state.native_stream_manager = native_manager
    app.state.native_poller_factory = None
    app.state.on_clip_ready = _on_clip_ready
    app.state.continuous_recorder = None
    wyze_native_config = active_config.wyze if active_config is not None else WyzeConfig()
    ring_native_config = active_config.ring if active_config is not None else RingConfig()
    app.state.wyze_native = WyzeNativeAdapter(
        config=wyze_native_config,
        stream_manager=native_manager,
        cameras=(active_config.cameras if active_config is not None else []),
        page_limit=getattr(native_settings, "wyze_page_limit", NativeConfig().wyze_page_limit),
        max_pages=getattr(native_settings, "wyze_max_pages", NativeConfig().wyze_max_pages),
    )
    app.state.ring_native = RingNativeAdapter(
        config=ring_native_config,
        stream_manager=native_manager,
        cameras=(active_config.cameras if active_config is not None else []),
        history_limit=getattr(
            native_settings, "ring_history_limit", NativeConfig().ring_history_limit
        ),
        history_max_pages=getattr(
            native_settings, "ring_history_max_pages", NativeConfig().ring_history_max_pages
        ),
    )

    # Typed Ring device settings/health. Best-effort like the Wyze capability
    # adapters: a missing token or import must not stop create_app.
    app.state.ring_device_settings = None
    try:
        app.state.ring_device_settings = build_ring_device_settings_adapter(
            ring_native_config, native=app.state.ring_native
        )
    except Exception as exc:  # noqa: BLE001 - feature degrades to unsupported
        logger.warning("Ring device settings adapter unavailable: %s", type(exc).__name__)

    # Motion tagging over two lanes: the Wyze device-management cloud API first
    # (HL_CAM4-class) and the HL/Hualai camera-property lane second (cam v3 /
    # Pan v3). Construction is best-effort so a missing optional dependency
    # cannot break app startup.
    motion_tag_adapter: Any = None
    try:
        cloud_adapter = WyzeMotionTagAdapter(
            iot_cloud=WyzeIotCloudAdapter(
                config=wyze_native_config,
                native_adapter=app.state.wyze_native,
            ),
            cameras=lambda: active_config.cameras if active_config is not None else [],
            native_adapter=app.state.wyze_native,
            model_allowlist=set(wyze_native_config.motion_tag_models),
        )
        hl_transport = (
            HualaiBridgePropertyTransport(
                base_url=wyze_native_config.external_bridge_url,
                timeout=wyze_native_config.hl_control_timeout_seconds,
            )
            if wyze_native_config.external_bridge_url
            else None
        )
        hl_adapter = WyzeHlMotionTagAdapter(
            transport=hl_transport,
            cameras=lambda: active_config.cameras if active_config is not None else [],
            native_adapter=app.state.wyze_native,
            model_allowlist=set(wyze_native_config.hl_motion_tag_models),
        )
        motion_tag_adapter = WyzeMotionTagRouter(cloud=cloud_adapter, hl=hl_adapter)
    except Exception as exc:  # noqa: BLE001 - feature degrades to unsupported
        logger.warning("Wyze motion-tag adapter unavailable: %s", exc)

    # Pan Scan over the cloud device-management lane. A dedicated cloud instance
    # keeps the cached capability map isolated from the motion-tag probe: the
    # map is replaced on each probe, so sharing one instance could pin
    # ``camera-pnt`` as known-absent. Its own try/except keeps the two features'
    # failures independent.
    pan_scan_adapter: Any = None
    try:
        pan_scan_adapter = WyzePanScanAdapter(
            iot_cloud=WyzeIotCloudAdapter(
                config=wyze_native_config,
                native_adapter=app.state.wyze_native,
            ),
            cameras=lambda: active_config.cameras if active_config is not None else [],
            native_adapter=app.state.wyze_native,
        )
    except Exception as exc:  # noqa: BLE001 - feature degrades to unsupported
        logger.warning("Wyze pan-scan adapter unavailable: %s", exc)

    # Push-notification settings over the same cloud lane. Like Pan Scan it owns
    # a dedicated cloud instance: the capability map is replaced on each probe,
    # so a shared instance could pin sibling push capabilities as known-absent.
    push_settings_adapter: Any = None
    try:
        push_settings_adapter = WyzePushSettingsAdapter(
            iot_cloud=WyzeIotCloudAdapter(
                config=wyze_native_config,
                native_adapter=app.state.wyze_native,
            ),
            cameras=lambda: active_config.cameras if active_config is not None else [],
            native_adapter=app.state.wyze_native,
        )
    except Exception as exc:  # noqa: BLE001 - feature degrades to unsupported
        logger.warning("Wyze push-settings adapter unavailable: %s", exc)

    # Read-only SD coverage over its own dedicated cloud instance: the cached
    # capability map is per-instance, so sharing it could pin ``sd-card`` as
    # known-absent for the sibling lanes (#70/#85 lesson).
    sd_coverage_adapter: Any = None
    try:
        sd_coverage_adapter = WyzeSdCoverageAdapter(
            iot_cloud=WyzeIotCloudAdapter(
                config=wyze_native_config,
                native_adapter=app.state.wyze_native,
            ),
            cameras=lambda: active_config.cameras if active_config is not None else [],
            native_adapter=app.state.wyze_native,
            model_allowlist=set(wyze_native_config.sd_coverage_models),
        )
    except Exception as exc:  # noqa: BLE001 - feature degrades to unsupported
        logger.warning("Wyze SD coverage adapter unavailable: %s", exc)
    app.state.sd_coverage = sd_coverage_adapter

    # Pre-populate embedded go2rtc streams for all enabled cameras (no process start).
    if active_config is not None and native_manager is not None:
        wyze_native = app.state.wyze_native
        ring_native = app.state.ring_native
        for cam in active_config.cameras:
            if not getattr(cam, "enabled", True):
                continue
            provider = (getattr(cam, "native_provider", None) or "").lower()
            source = getattr(cam, "stream_url", None)
            if provider == "wyze" and wyze_native is not None:
                with suppress(Exception):
                    source = wyze_native._resolve_source(cam.id)
            elif provider == "ring" and ring_native is not None:
                with suppress(Exception):
                    source = ring_native._resolve_source(cam.id, snapshot=False)
            if source:
                native_manager.streams.setdefault(cam.id, source)
        # Do not pre-seed continuous-recording preload from config inheritance.
        # Healthy/supported recorders will register preload via on_preload_change.
    # Build per-camera PTZ adapters based on configured protocol
    ptz_adapters: dict[str, Any] = {}
    default_ptz_adapter = Go2RtcPtzAdapter(config=(active_config.go2rtc if active_config else None))
    cam_name_map = {}
    if active_config is not None:
        for cam in active_config.cameras:
            proto = getattr(cam, "ptz_protocol", "none")
            bridge_name = getattr(cam, "ptz_cam_name", None) or cam.id
            cam_name_map[cam.id] = bridge_name
            if proto == "native-wyze" or getattr(cam, "native_provider", None) == "wyze":
                ptz_adapters[cam.id] = build_wyze_ptz_adapter(
                    config=wyze_native_config,
                    client=app.state.wyze_native,
                    stream_manager=native_manager,
                    cameras=lambda: active_config.cameras if active_config is not None else [],
                    native_adapter=app.state.wyze_native,
                )
            elif proto in ("go2rtc-wyze", "go2rtc-onvif"):
                ptz_adapters[cam.id] = Go2RtcPtzAdapter(
                    config=(active_config.go2rtc if active_config else None)
                )
    app.state.ptz_service = PtzControlService(
        cameras=(active_config.cameras if active_config else []),
        ptz_adapter=default_ptz_adapter,
        ptz_adapters=ptz_adapters,
        audit_logger=app.state.audit_logger,
        video_recorder=NativeAwareRecorder(
            config=active_config,
            wyze=app.state.wyze_native,
            ring=app.state.ring_native,
            fallback=Go2RtcAdapter(
                config=(active_config.go2rtc if active_config else None),
                lookout_config=active_config,
            ),
        ),
        motion_tag_adapter=motion_tag_adapter,
        pan_scan_adapter=pan_scan_adapter,
        push_settings_adapter=push_settings_adapter,
        device_settings_adapter=app.state.ring_device_settings,
        config=active_config,
        config_store=AtomicConfigStore(resolved_config_path),
    )

    from lookout.adapters.sqlite.members import HouseholdMembersRepository

    db_path = ":memory:"
    if (
        active_config
        and getattr(active_config, "storage", None) is not None
        and active_config.storage.database_path
    ):
        db_path = active_config.storage.database_path
    app.state.members_repo = HouseholdMembersRepository(db_path=db_path)

    storage_cfg = (
        active_config.storage
        if (active_config and getattr(active_config, "storage", None) is not None)
        else StorageConfig()
    )
    storage_svc = StorageService(
        config=storage_cfg,
        repository=active_repo,
        continuous_config=getattr(active_config, "continuous_recording", None),
        cameras=(active_config.cameras if active_config is not None else []),
    )
    app.state.storage_service = storage_svc

    # Home Assistant sync manager.
    from lookout.adapters.home_assistant_sync import HomeAssistantSyncManager

    ha_state_path: Path | None = None
    if (
        active_config is not None
        and getattr(active_config, "storage", None) is not None
        and active_config.storage.database_path
        and active_config.storage.database_path != ":memory:"
    ):
        ha_state_path = Path(active_config.storage.database_path).parent / "ha_sync_state.json"
    else:
        ha_state_path = media_dir / "ha_sync_state.json"

    ha_sync = HomeAssistantSyncManager(
        config=active_config,
        storage_base_path=str(media_dir),
        state_path=ha_state_path,
        cameras=(active_config.cameras if active_config is not None else []),
    )
    app.state.ha_sync = ha_sync

    # Continuous recorder service (instantiated eagerly so status/endpoints work).
    try:
        app.state.continuous_recorder = _build_continuous_recorder(app, active_config, media_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Continuous recorder unavailable: %s", exc)
        app.state.continuous_recorder = None

    # Mount REST API routers
    app.include_router(events_router, prefix="/api")
    app.include_router(backup_router, prefix="/api")
    app.include_router(native_router, prefix="/api")
    app.include_router(native_alias_router, prefix="/api")
    app.include_router(cameras_router, prefix="/api")
    app.include_router(entities_router, prefix="/api")
    app.include_router(event_feedback_router, prefix="/api")
    app.include_router(zones_router, prefix="/api")
    app.include_router(settings_router, prefix="/api")
    app.include_router(home_assistant_router, prefix="/api")
    app.include_router(setup_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    app.include_router(providers_router, prefix="/api")
    app.include_router(storage_router, prefix="/api")
    app.include_router(story_corrections_router, prefix="/api")
    app.include_router(saved_searches_router, prefix="/api")
    app.include_router(recordings_router, prefix="/api")
    app.include_router(reset_router, prefix="/api")
    app.include_router(system_router, prefix="/api")

    # Static assets with no-cache revalidation
    class NoCacheStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any) -> Response:
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response

    app.mount("/static", NoCacheStaticFiles(directory=str(static_dir)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        """Return 204 No Content for favicon requests to prevent console 404 noise."""
        return Response(status_code=204)

    # Transparent multi-tier media stream resolver
    @app.api_route("/media/{file_path:path}", methods=["GET", "HEAD"])
    async def serve_media(file_path: str, request: Request) -> Response:
        """Serve media transparently across local base_path and network archive_path."""
        clean_path = Path(file_path)
        if clean_path.is_absolute() or ".." in clean_path.parts:
            return JSONResponse(status_code=400, content={"error": "Invalid file path"})

        # 1. Local hot tier
        candidate_paths: list[Path] = [
            media_dir / clean_path,
            media_dir / "media" / clean_path,
            media_dir / "events" / clean_path,
            media_dir / "events" / clean_path.name,
            media_dir / "recordings" / clean_path,
            media_dir / "recordings" / clean_path.name,
        ]

        # 2. Warm archive tier
        cfg = getattr(app.state, "config", None)
        if cfg and getattr(cfg, "storage", None) is not None and cfg.storage.archive_path:
            archive_base = Path(cfg.storage.archive_path).resolve()
            candidate_paths.extend(
                [
                    archive_base / clean_path,
                    archive_base / "media" / clean_path,
                    archive_base / "events" / clean_path,
                    archive_base / "events" / clean_path.name,
                ]
            )

        # 3. Container mount fallbacks
        candidate_paths.extend(
            [
                media_dir / "snapshots" / "events" / clean_path.name,
                Path("/tmp/lookout_snapshots") / clean_path.name,
                Path("/media") / clean_path,
                Path("/media/events") / clean_path,
                Path("/media/events") / clean_path.name,
                Path("/snapshots") / clean_path,
                Path("/snapshots/events") / clean_path.name,
                Path("/snapshots") / clean_path.name,
            ]
        )

        for candidate in candidate_paths:
            try:
                resolved = candidate.resolve()
                if resolved.is_file():
                    return FileResponse(resolved, headers={"Accept-Ranges": "bytes"})
            except (OSError, PermissionError):
                continue

        # If .jpg requested and not found, extract thumbnail from matching .mp4 if available
        if clean_path.suffix.lower() in (".jpg", ".jpeg"):
            cache_dirs = [
                media_dir / "snapshots" / "events",
                Path("/tmp/lookout_snapshots"),
            ]
            for candidate in candidate_paths:
                mp4_cand = candidate.with_suffix(".mp4")
                try:
                    if mp4_cand.resolve().is_file():
                        import subprocess

                        target_jpg: Path | None = None
                        for c_dir in cache_dirs:
                            try:
                                c_dir.mkdir(parents=True, exist_ok=True)
                                target_candidate = c_dir / f"{clean_path.stem}.jpg"
                                if target_candidate.is_file():
                                    return FileResponse(target_candidate, media_type="image/jpeg")
                                target_jpg = target_candidate
                                break
                            except Exception:
                                continue

                        if target_jpg is not None:
                            await asyncio.to_thread(
                                subprocess.run,
                                [
                                    "ffmpeg",
                                    "-y",
                                    "-ss",
                                    "00:00:00.500",
                                    "-i",
                                    str(mp4_cand),
                                    "-frames:v",
                                    "1",
                                    "-q:v",
                                    "2",
                                    str(target_jpg),
                                ],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=6.0,
                            )
                            if target_jpg.is_file():
                                return FileResponse(target_jpg, media_type="image/jpeg")
                except Exception:
                    continue

        # Purged/missing event snapshots are expected after retention eviction.
        # Serve the bundled placeholder for image requests instead of a hard 404.
        if clean_path.suffix.lower() in (".jpg", ".jpeg"):
            placeholder = static_dir / "placeholder.jpg"
            if placeholder.is_file():
                return FileResponse(
                    placeholder,
                    media_type="image/jpeg",
                    headers={"Cache-Control": "no-cache"},
                )

        return JSONResponse(
            status_code=404,
            content={
                "error": "Media file not found or has been purged by retention policy",
                "path": file_path,
            },
        )

    @app.get("/health")
    async def health_check() -> Any:
        """Deep health check: 503 when runtime/ingestion checks fail."""
        storage_root = _resolved_storage_root(app)
        probe = getattr(app.state, "runtime_health_probe", None)
        if probe is None:
            return {
                "status": "ok",
                "configured": app.state.is_configured,
                "version": __version__,
                "storage_root": storage_root,
            }
        # The monitor probes in the background (interval = check_interval_seconds),
        # so serving its cached snapshot keeps this endpoint well inside the
        # container HEALTHCHECK timeout. Fall back to a live probe before the
        # first snapshot exists.
        payload = getattr(app.state, "runtime_health_snapshot", None)
        if not isinstance(payload, dict):
            payload = await probe.collect()
        else:
            # Never mutate the cached snapshot dict.
            payload = dict(payload)
            checks = payload.get("checks")
            checks = dict(checks) if isinstance(checks, dict) else {}
            runtime = getattr(app.state, "notification_runtime", None)
            if runtime is not None:
                # The notification snapshot changes on every dispatch, so overlay
                # it live instead of serving the monitor's older cached copy.
                try:
                    notification_status = runtime.status()
                except Exception:  # noqa: BLE001 - health telemetry is best effort
                    notification_status = None
                if isinstance(notification_status, dict):
                    checks["notifications"] = notification_status
                    payload["checks"] = checks
                    reasons = list(payload.get("reasons") or [])
                    for reason in notification_status.get("reasons") or []:
                        if reason not in reasons:
                            reasons.append(reason)
                    if reasons:
                        payload["reasons"] = reasons
                        if payload.get("status") == "ok":
                            payload["status"] = "degraded"
            face_status = getattr(probe, "_face_health", None)
            if callable(face_status):
                try:
                    live_face = face_status()
                except Exception:  # noqa: BLE001 - health telemetry is best effort
                    live_face = None
                if isinstance(live_face, dict):
                    checks["face_recognition"] = live_face
                    payload["checks"] = checks
            photo_status = getattr(probe, "_photo_health", None)
            if callable(photo_status):
                try:
                    live_photo = photo_status()
                except Exception:  # noqa: BLE001 - health telemetry is best effort
                    live_photo = None
                if isinstance(live_photo, dict):
                    checks["photo_recognition"] = live_photo
                    payload["checks"] = checks
        payload["storage_root"] = storage_root
        if payload.get("status") == "unhealthy":
            return JSONResponse(status_code=503, content=payload)
        return payload

    @app.get("/api/health", include_in_schema=False)
    async def api_health_alias() -> Any:
        """Exact alias of ``/health`` (same status code and payload)."""
        return await health_check()

    @app.get("/api/config/public")
    async def public_viewer_config() -> dict[str, Any]:
        """Non-secret viewer preferences only; never expose the raw config.

        The viewer uses display_timezone to format event timestamps in a fixed
        zone while still showing the browser-local value ("show both").
        """
        cfg = getattr(app.state, "config", None)
        timezone = getattr(cfg, "display_timezone", "") if cfg is not None else ""
        return {
            "display_timezone": timezone or "",
            "api_key_required": bool(getattr(app.state, "api_key", None)),
        }

    @app.post("/api/v1/events/trigger")
    @app.post("/api/events/trigger")
    async def trigger_event(request: Request) -> dict[str, Any]:
        """Ingest event trigger request from Home Assistant or external webhook."""
        try:
            payload = await request.json()
        except Exception as exc:
            logger.warning("Failed to parse trigger event JSON payload: %s", exc)
            payload = {}
        if not isinstance(payload, dict):
            logger.warning(
                "Trigger event payload must be a JSON dictionary; received %s",
                type(payload).__name__,
            )
            payload = {"data": payload}
        camera_id = str(
            payload.get("camera_id")
            or payload.get("camera")
            or payload.get("cameraId")
            or "default"
        )
        svc: EventProcessingService = app.state.event_service
        event = await svc.ingest_raw_event(camera_id, payload)
        hub: SSEBroadcastHub = app.state.broadcast_hub
        await hub.broadcast_event(event)
        return {"status": "ok", "event_id": event.id, "id": event.id}

    # WebRTC live streaming WebSocket and HTTP signaling proxies to go2rtc
    @app.websocket("/api/ws")
    async def websocket_proxy(websocket: WebSocket) -> None:
        """Proxy client WebRTC WebSocket connections directly to go2rtc."""
        await websocket.accept()
        query_str = str(websocket.query_params)
        upstream_url = await _prepare_live_upstream(
            app, websocket, websocket.query_params.get("src"), query_str
        )
        if upstream_url is None:
            return
        await _proxy_websocket_to_upstream(websocket, upstream_url)

    @app.websocket("/api/webrtc/{camera_id}/ws")
    async def websocket_camera_proxy(websocket: WebSocket, camera_id: str) -> None:
        """Proxy camera-specific WebRTC WebSocket connections to go2rtc."""
        await websocket.accept()
        query_parts = [f"src={camera_id}"]
        if str(websocket.query_params):
            query_parts.append(str(websocket.query_params))
        query_str = "&".join(query_parts)
        upstream_url = await _prepare_live_upstream(app, websocket, camera_id, query_str)
        if upstream_url is None:
            return
        await _proxy_websocket_to_upstream(websocket, upstream_url)

    @app.get("/api/cameras/{camera_id}/live/diagnostics")
    async def live_diagnostics(camera_id: str) -> dict[str, Any]:
        """Report which go2rtc holds the stream and which codecs it serves."""
        manager = getattr(app.state, "native_stream_manager", None)
        source = (getattr(manager, "streams", None) or {}).get(camera_id)
        registered = False
        codecs: list[str] = []
        if manager is not None and getattr(manager, "api_url", None) and source:
            with suppress(Exception):
                registered = bool(await manager._stream_exists(camera_id))
            with suppress(Exception):
                codecs = list(await manager.stream_codecs(camera_id))
        stream_health: dict[str, Any] = {}
        if manager is not None and hasattr(manager, "stream_health"):
            with suppress(Exception):
                stream_health = manager.stream_health(_base_camera_id(camera_id) or camera_id)
        # NativeStreamManager.stream_health already carries a recommendation
        # (None when healthy). Fall back to the static text only for managers
        # that omit the key, and only when the stream is actually unhealthy.
        if "recommendation" in stream_health:
            recommendation = stream_health.get("recommendation")
        elif stream_health.get("status") not in (None, "ok"):
            recommendation = _STREAM_HEALTH_RECOMMENDATION
        else:
            recommendation = None
        return {
            "stream_registered": registered,
            "source_scheme": _source_scheme(source),
            "source": _redact_source(source),
            "codecs": codecs,
            "h264": any("H264" in c.upper() for c in codecs),
            "go2rtc_target": _resolve_go2rtc_target(app, camera_id),
            "stream_health": stream_health,
            "error": stream_health.get("error"),
            "recommendation": recommendation,
        }

    @app.post("/api/webrtc")
    async def proxy_webrtc_post(request: Request) -> Response:
        """Proxy WebRTC HTTP signaling to go2rtc."""
        query_str = str(request.url.query)
        src = request.query_params.get("src")
        try:
            await _ensure_native_stream(app, src)
        except Exception as exc:
            logger.warning("Native stream registration failed for %s: %s", src, exc)
            return JSONResponse(status_code=502, content={"error": "stream unavailable"})
        go2rtc_api = _resolve_go2rtc_target(app, src)
        upstream_url = f"{go2rtc_api}/api/webrtc"
        if query_str:
            upstream_url = f"{upstream_url}?{query_str}"

        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() != "host"}

        try:
            import httpx

            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(upstream_url, content=body, headers=headers)
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"),
                )
        except Exception as exc:
            logger.debug("Error proxying /api/webrtc POST to go2rtc: %s", exc)
            return JSONResponse(status_code=502, content={"error": "go2rtc unavailable"})

    # Root viewer entrypoint with setup redirection guardrail
    @app.get("/", include_in_schema=False)
    async def root_view(request: Request) -> Response:
        ingress_path = _get_ingress_path(request)
        if not app.state.is_configured:
            setup_redirect = f"{ingress_path}/setup" if ingress_path else "/setup"
            return RedirectResponse(url=setup_redirect, status_code=307)

        index_file = static_dir / "index.html"
        if index_file.exists():
            content = index_file.read_text(encoding="utf-8")
            return HTMLResponse(_inject_base_href(content, ingress_path))
        return HTMLResponse("<!DOCTYPE html><html><body><h1>Lookout Web Viewer</h1></body></html>")

    # Deep-linked viewer entrypoints (NTFY action buttons & Home Assistant links)
    @app.get("/events/{event_id}", include_in_schema=False)
    @app.get("/cameras/{camera_id}/live", include_in_schema=False)
    async def deep_link_viewer(request: Request) -> Response:
        """Serve the viewer SPA for deep-linked event or camera views."""
        return await root_view(request)

    # Setup wizard entrypoint
    @app.get("/setup", include_in_schema=False)
    async def setup_view(request: Request) -> Response:
        ingress_path = _get_ingress_path(request)
        setup_file = static_dir / "setup.html"
        # Setup assets are versioned, but the document itself must revalidate so
        # a fresh deploy is picked up without a hard refresh.
        headers = {"Cache-Control": "no-cache, must-revalidate"}
        if setup_file.exists():
            content = setup_file.read_text(encoding="utf-8")
            return HTMLResponse(_inject_base_href(content, ingress_path), headers=headers)
        return HTMLResponse(
            "<!DOCTYPE html><html><body><h1>Lookout Setup Wizard</h1></body></html>",
            headers=headers,
        )

    return app
