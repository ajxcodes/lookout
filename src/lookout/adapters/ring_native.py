"""Native Ring ingestion adapter (REST API + go2rtc) implementing VideoRecorderPort."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import tempfile
import uuid
from collections import OrderedDict
from collections.abc import Sequence, Set
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from lookout.adapters.native_event_poller import PollEventsResult
from lookout.adapters.native_stream_manager import (
    MediaCaptureError,
    NativeStreamManager,
    redact_error,
)
from lookout.adapters.ring_api_compat import (
    RingProfileState,
    is_authz_denied,
    skip_legacy_session,
)
from lookout.adapters.ring_api_compat import apply as apply_profile
from lookout.adapters.ring_evm import (
    RingCloudMedia,
    RingEvmClient,
    RingEvmEvent,
    is_mp4_payload,
    redact_url,
)
from lookout.adapters.ring_rendering_control import RING_CV_MODEL_NAME, extract_rendering_control
from lookout.adapters.ring_snapshot import RingSnapshotClient
from lookout.config.schema import RingConfig
from lookout.domain.models import CameraEvent, DetectionMetrics, EventCategory, ThreatLevel
from lookout.ports.egress import VideoRecorderPort

logger = logging.getLogger(__name__)

_JPEG_MAGIC = b"\xff\xd8"
_MP4_FTYP = b"ftyp"
_EVM_MEDIA_CACHE_SIZE = 128
_EVM_MAX_PAGES = 5
_LOCAL_MEDIA_PREFIX = "media/"
_BLOCKED_METADATA_KEYS = frozenset({"media_url", "signed_url", "download_url", "recording_url"})
_EVM_REASON_TOKENS = frozenset(
    {
        "e2ee_unsupported",
        "hls_not_downloadable",
        "dash_not_downloadable",
        "webm_not_mp4",
        "unsupported_content_type",
        "invalid_mp4_payload",
        "media_too_large",
        "network_error",
        "missing_url",
    }
)
_RING_INGESTIBLE_KINDS = frozenset(
    {
        "motion",
        "ding",
        "doorbell",
        "alarm",
        "package",
        "vehicle",
        "car",
        "animal",
        "pet",
        "person",
        "human",
        "wildlife",
    }
)
_RING_LIVE_SESSION_KINDS = frozenset(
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


class RingAuthError(RuntimeError):
    """Raised when no usable Ring refresh token is configured."""


class RingApiError(RuntimeError):
    """Raised when a Ring cloud API call fails."""


class RingStreamSourceError(RuntimeError):
    """Raised when a Ring device lacks the fields required to build a go2rtc source."""


def decode_ring_token(raw: str) -> dict[str, Any]:
    """Decode the base64-wrapped outer Ring token into its ``{rt,hid,pnc}`` payload."""
    if not raw:
        raise RingAuthError("Ring refresh token is empty")
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded)
        inner = json.loads(decoded)
    except (ValueError, json.JSONDecodeError) as exc:
        raise RingAuthError(f"Invalid Ring refresh token: {exc}") from exc
    if not isinstance(inner, dict) or not inner.get("rt"):
        raise RingAuthError("Ring refresh token is missing the 'rt' field")
    return inner


def encode_ring_token(inner: dict[str, Any]) -> str:
    """Encode a ``{rt,hid,pnc}`` payload back into the base64 outer token."""
    return base64.urlsafe_b64encode(
        json.dumps(inner, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def _as_utc(value: Any) -> datetime:
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)):
        number = float(value)
        if abs(number) >= 1e12:
            number = number / 1000.0
        return datetime.fromtimestamp(number, tz=UTC)
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return _as_utc(datetime.fromisoformat(stripped.replace("Z", "+00:00")))
        except ValueError:
            pass
        try:
            return _as_utc(float(stripped))
        except ValueError:
            pass
    raise ValueError(f"Cannot normalize value to UTC datetime: {value!r}")


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, (int, float)):
        try:
            return _as_utc(value)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        stripped = value.strip()
        try:
            return _as_utc(datetime.fromisoformat(stripped.replace("Z", "+00:00")))
        except ValueError:
            pass
        try:
            return _as_utc(float(stripped))
        except ValueError:
            return None
    return None


def _category_from(kind: Any, detection_type: Any) -> EventCategory:
    text = f"{kind or ''} {detection_type or ''}".lower()
    if "package" in text:
        return EventCategory.PACKAGE_EVENT
    if "vehicle" in text or "car" in text:
        return EventCategory.VEHICLE
    if "animal" in text or "pet" in text or "dog" in text or "cat" in text:
        return EventCategory.ANIMAL_WILDLIFE
    if "shadow" in text or "wind" in text or "leaves" in text:
        return EventCategory.FALSE_POSITIVE
    if "person" in text or "human" in text:
        return EventCategory.UNKNOWN_VISITOR
    if "motion" in text or "ding" in text or "doorbell" in text:
        return EventCategory.ABSTAINED
    return EventCategory.ABSTAINED


def _stable_event_type(kind: Any, detection_type: Any) -> str:
    """Return the stable transport trigger for an event.

    This vocabulary remains ``ding``/``package``/``vehicle``/``animal``/
    ``person``/``motion``/``unknown`` and is the transport trigger, **not** a
    replacement for ``EventCategory``.
    """
    text = f"{kind or ''} {detection_type or ''}".lower()
    if "ding" in text or "doorbell" in text:
        return "ding"
    if "package" in text:
        return "package"
    if "vehicle" in text or "car" in text:
        return "vehicle"
    if "animal" in text or "pet" in text or "dog" in text or "cat" in text:
        return "animal"
    if "person" in text or "human" in text:
        return "person"
    if "motion" in text or "shadow" in text or "wind" in text or "leaves" in text:
        return "motion"
    return "unknown"


def is_ingestible_ring_event(kind: Any, detection_type: Any = None) -> bool:
    """True only for real Ring events; live-session rows are always rejected.

    Live-view / on-demand rows are produced by continuous-recording retries and
    are not events. They must never become ``CameraEvent``s or trigger snapshot
    and clip work. Known CV/detection kinds (``person_detection``,
    ``cv_motion_detection``, ``package_delivery``, ...) are accepted through the
    stable event-type fallback.
    """
    text = str(kind or "").strip().lower().replace(" ", "_")
    if text in _RING_LIVE_SESSION_KINDS:
        return False
    if text in _RING_INGESTIBLE_KINDS:
        return True
    detection = str(detection_type or "").strip().lower()
    if detection and any(
        token in detection
        for token in (
            "person",
            "human",
            "package",
            "vehicle",
            "car",
            "animal",
            "pet",
            "dog",
            "cat",
            "motion",
            "ding",
            "doorbell",
            "alarm",
            "wildlife",
        )
    ):
        return True
    return _stable_event_type(kind, detection_type) in _RING_INGESTIBLE_KINDS


def _cv_properties(cv: Any) -> dict[str, Any]:
    """Normalise a CV block (mapping or typed object) onto payload keys.

    The three historical snake_case keys are always present; ``detection_details``
    is added only when the response carried a value. ``cv.profiles`` stays in
    the raw ``metadata["cv"]`` dump.
    """

    def read(*names: str) -> Any:
        if cv is None:
            return None
        if isinstance(cv, dict):
            for name in names:
                if name in cv and cv[name] is not None:
                    return cv[name]
            return None
        for name in names:
            value = getattr(cv, name, None)
            if value is not None:
                return value
        return None

    properties: dict[str, Any] = {
        "detection_type": read("detectionType", "detection_type"),
        "person_detected": read("personDetected", "person_detected"),
        "other_motion": read("otherMotion", "other_motion"),
    }
    detection_details = read("detectionDetails", "detection_details")
    if detection_details is not None:
        properties["detection_details"] = detection_details
    return properties


def _access_token_from(source: Any) -> str | None:
    """Extract a usable bearer token from a ring_doorbell auth/client object."""
    if source is None:
        return None
    for attr in ("token", "_token"):
        try:
            value = getattr(source, attr, None)
        except Exception:  # noqa: BLE001 - a guarded attribute probe
            continue
        if isinstance(value, dict):
            token = value.get("access_token") or value.get("token")
            if token:
                return str(token)
        elif isinstance(value, str) and value:
            return value
    return None


def _strip_native_prefix(event_id: str) -> str:
    """Strip a Lookout ``ring-`` id prefix so the native id is addressed."""
    prefix = "ring-"
    if event_id.startswith(prefix) and len(event_id) > len(prefix):
        return event_id[len(prefix) :]
    return event_id


def _local_media_uri(value: Any) -> str | None:
    """Accept only a local ``media/`` server path, never an external URL."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or "://" in candidate or candidate.startswith("//"):
        return None
    if candidate.lstrip("/").startswith(_LOCAL_MEDIA_PREFIX):
        return candidate
    return None


def _evm_reason_token(text: str) -> str:
    """Return only a known media reason token, never free-form error text."""
    for token in _EVM_REASON_TOKENS:
        if token in text:
            return token
    return "media_unavailable"


def _sanitise_metadata_value(value: Any) -> Any:
    """Recursively drop URL-bearing keys and redact URL queries."""
    if isinstance(value, str):
        return redact_url(value)
    if isinstance(value, dict):
        return {
            key: _sanitise_metadata_value(item)
            for key, item in value.items()
            if key not in _BLOCKED_METADATA_KEYS
        }
    if isinstance(value, list):
        return [_sanitise_metadata_value(item) for item in value]
    return value


class RingNativeAdapter(VideoRecorderPort):
    """Native Ring adapter using the Ring REST API and embedded go2rtc streaming."""

    def __init__(
        self,
        config: RingConfig | None = None,
        temp_manager: Any | None = None,
        stream_manager: NativeStreamManager | None = None,
        client: Any | None = None,
        cameras: list[Any] | None = None,
        evm_client: Any | None = None,
        snapshot_client: Any | None = None,
        history_limit: int = 50,
        history_max_pages: int = 2,
        **kwargs: Any,
    ) -> None:
        self.config = config or RingConfig()
        self.temp_manager = temp_manager
        self.stream_manager = stream_manager
        self._external_client = client
        self.cameras = list(cameras) if cameras is not None else []
        self._ring_client: Any | None = None
        self._auth: Any | None = None
        self._evm_client: Any | None = evm_client
        self._owns_evm_client = False
        self._snapshot_client: Any | None = snapshot_client
        self._owns_snapshot_client = False
        self._evm_media_cache: OrderedDict[str, RingCloudMedia] = OrderedDict()
        self._lock = asyncio.Lock()
        self._devices_cache: list[dict[str, Any]] = []
        self._last_error: str | None = None
        self._last_success: Any | None = None
        self._last_event_count: int = 0
        self._ring_client_created_at: Any | None = None
        self._last_ring_raw_empty: bool = False
        self.consecutive_failures: int = 0
        self.history_limit = max(1, min(1000, int(history_limit)))
        self.history_max_pages = max(1, min(10, int(history_max_pages)))
        runtime_dir = (
            kwargs.get("runtime_dir")
            or os.environ.get("LOOKOUT_GO2RTC_DIR")
            or Path(tempfile.gettempdir()) / "lookout-go2rtc"
        )
        self._profile_state = RingProfileState.from_config(config, runtime_dir)

    # ------------------------------------------------------------------
    # Auth / client
    # ------------------------------------------------------------------
    def _token(self) -> str:
        token = getattr(self.config, "refresh_token", None) or getattr(
            self.config, "auth_token", None
        )
        if not token:
            raise RingAuthError(
                "Ring credentials are not configured. Set ring.refresh_token "
                "(the full base64-wrapped token) to use native Ring ingestion."
            )
        return str(token)

    async def _invalidate_ring_client(self) -> None:
        auth, self._auth = self._auth, None
        self._ring_client = None
        self._ring_client_created_at = None
        if auth is not None:
            async_close = getattr(auth, "async_close", None)
            if async_close is not None:
                with contextlib.suppress(Exception):
                    await async_close()

    async def _ring(self, force: bool = False) -> Any:
        if self._external_client is not None and not force:
            return self._external_client
        if force and self._external_client is None:
            await self._invalidate_ring_client()
        if self._external_client is not None:
            return self._external_client
        if self._ring_client is not None:
            return self._ring_client
        async with self._lock:
            if self._ring_client is not None:
                return self._ring_client
            try:
                from ring_doorbell import Auth, Ring
            except ImportError as exc:  # pragma: no cover - dependency guard
                raise RingAuthError(
                    "ring-doorbell is not installed; install 'ring-doorbell>=0.9.14' "
                    "to use native Ring ingestion"
                ) from exc

            profile = self._profile_state.current()
            apply_profile(profile)
            inner = decode_ring_token(self._token())
            # Ring's ext_authz gateway rejects the product's own lookout/<version>
            # signature; always present a device-compatible user agent.
            auth = Auth(
                profile.user_agent,
                token={"refresh_token": inner["rt"]},
                hardware_id=inner.get("hid"),
            )
            await auth.async_refresh_tokens()
            ring = Ring(auth)
            # Ring's ext_authz gateway rejects the legacy clients_api/session
            # bootstrap with 406. The data endpoints work with the bearer token
            # alone, so mark the client session-ready without that POST.
            skip_legacy_session(ring)
            await ring.async_update_devices()
            self._auth = auth
            self._ring_client = ring
            self._ring_client_created_at = datetime.now(UTC)
            self._persist_refreshed_token(auth)
            self._profile_state.mark_success()
            return ring

    @property
    def last_success_at(self) -> Any | None:
        """Timestamp of the last successful event poll (no credential material)."""
        return self._last_success

    async def refresh_client(self) -> Any:
        return await self._ring(force=True)

    async def recreate_client(self) -> Any:
        return await self._ring(force=True)

    async def reset_client(self) -> None:
        await self._invalidate_ring_client()

    def _persist_refreshed_token(self, auth: Any) -> None:
        """Re-encode the refreshed token so go2rtc keeps working across restarts."""
        token = getattr(auth, "token", None)
        if not isinstance(token, dict):
            return
        refreshed = token.get("refresh_token")
        if not refreshed:
            return
        try:
            inner = decode_ring_token(self._token())
        except RingAuthError:
            inner = {}
        inner["rt"] = refreshed
        hardware_id = getattr(auth, "hardware_id", None) or inner.get("hid")
        if hardware_id:
            inner["hid"] = hardware_id
        self.config.refresh_token = encode_ring_token(inner)
        setter = getattr(self.stream_manager, "set_ring_refresh_token", None)
        if callable(setter):
            setter(self.config.refresh_token)

    def _evm_access_token(self) -> str | None:
        """Return the current Ring bearer token for EVM history calls, if any."""
        token = _access_token_from(self._auth)
        if token:
            return token
        return _access_token_from(getattr(self._external_client, "auth", None))

    def access_token(self) -> str | None:
        """Public additive accessor for the current Ring bearer, or ``None``."""
        return self._evm_access_token()

    def _evm_client_or_none(self) -> Any | None:
        """Return the EVM client only when the opt-in flag is enabled."""
        if not getattr(self.config, "evm_history", False):
            return None
        if self._evm_client is None:
            self._evm_client = RingEvmClient(
                self.config,
                token_provider=self._evm_access_token,
                hardware_id=self._evm_hardware_id(),
                user_agent=self.config.api_user_agent or self._profile_state.current().user_agent,
            )
            self._owns_evm_client = True
        return self._evm_client

    def _evm_hardware_id(self) -> str | None:
        """Resolve the Ring hardware id for header parity (never logged).

        An unconfigured token must not hide a hardware id the live auth state
        already carries, so every source is tried before giving up.
        """
        try:
            inner = decode_ring_token(self._token())
        except RingAuthError:
            inner = {}
        hardware_id = inner.get("hid")
        if hardware_id:
            return str(hardware_id)
        for source in (self._auth, getattr(self._external_client, "auth", None)):
            hardware_id = getattr(source, "hardware_id", None)
            if hardware_id:
                return str(hardware_id)
        return None

    def _snapshot_client_or_none(self) -> Any | None:
        """Return the REST snapshot client only when the opt-in flag is enabled."""
        if not getattr(self.config, "snapshot_rest", False):
            return None
        if self._snapshot_client is None:
            self._snapshot_client = RingSnapshotClient(
                self.config, token_provider=self._evm_access_token
            )
            self._owns_snapshot_client = True
        return self._snapshot_client

    def _snapshot_device_id(self, camera_id: str) -> str | None:
        """Resolve the device id for the REST snapshot lane without a network call."""
        camera = self._camera_config(camera_id)
        if camera is not None:
            native_id = getattr(camera, "native_device_id", None)
            if native_id:
                return str(native_id)
        device = self._find_cached(str(camera_id))
        if device is None and camera is not None:
            native_id = getattr(camera, "native_device_id", None)
            if native_id:
                device = self._find_cached(str(native_id))
        if device is None:
            return None
        for key in ("device_api_id", "device_id", "id"):
            value = device.get(key)
            if value:
                return str(value)
        return None

    def _cache_evm_media(self, event_id: str, media: RingCloudMedia) -> None:
        self._evm_media_cache[event_id] = media
        self._evm_media_cache.move_to_end(event_id)
        while len(self._evm_media_cache) > _EVM_MEDIA_CACHE_SIZE:
            self._evm_media_cache.popitem(last=False)

    def _cached_evm_media(self, event_id: str) -> RingCloudMedia | None:
        return self._evm_media_cache.get(event_id)

    async def close(self) -> None:
        """Close the underlying Ring auth session and any owned clients."""
        auth, self._auth = self._auth, None
        self._ring_client = None
        if self._owns_evm_client and self._evm_client is not None:
            close_client = getattr(self._evm_client, "close", None)
            if close_client is not None:
                with contextlib.suppress(Exception):
                    await close_client()
            self._evm_client = None
            self._owns_evm_client = False
        if self._owns_snapshot_client and self._snapshot_client is not None:
            close_snapshot = getattr(self._snapshot_client, "close", None)
            if close_snapshot is not None:
                with contextlib.suppress(Exception):
                    await close_snapshot()
            self._snapshot_client = None
            self._owns_snapshot_client = False
        if auth is not None:
            async_close = getattr(auth, "async_close", None)
            if async_close is not None:
                await async_close()

    # ------------------------------------------------------------------
    # Discovery / connection
    # ------------------------------------------------------------------
    @staticmethod
    def _video_devices(ring: Any) -> list[Any]:
        devices = ring.devices()
        video = getattr(devices, "video_devices", [])
        if callable(video):
            video = video()
        return list(video)

    def _map_device(self, device: Any) -> dict[str, Any]:
        api_id = getattr(device, "device_api_id", None)
        device_id = getattr(device, "device_id", None)
        mapped: dict[str, Any] = {
            "id": str(api_id) if api_id is not None else str(device_id),
            "name": getattr(device, "name", None) or str(api_id),
            "device_api_id": api_id,
            "device_id": device_id,
            "model": getattr(device, "model", None),
            "kind": getattr(device, "kind", None),
            "family": getattr(device, "family", None),
            "connection_status": getattr(device, "connection_status", None),
            "native_provider": "ring",
            "stream_source": None,
        }
        try:
            mapped["stream_source"] = self.build_stream_source(mapped)
        except RingStreamSourceError as exc:
            logger.warning("Skipping stream source for Ring device %s: %s", api_id, exc)
        return mapped

    async def test_connection(self) -> dict[str, Any]:
        """Refresh the Ring token and list video devices."""
        try:
            ring = await self._ring()
            devices = [self._map_device(dev) for dev in self._video_devices(ring)]
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            logger.info("Ring connection test failed: %s", exc)
            return {
                "reachable": False,
                "provider": "ring",
                "devices": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
        return {
            "reachable": True,
            "provider": "ring",
            "devices": devices,
            "error": None,
        }

    async def discover_devices(self) -> list[dict[str, Any]]:
        """Discover Ring video devices and cache them for source resolution."""
        ring = await self._ring()
        devices = [self._map_device(dev) for dev in self._video_devices(ring)]
        self._devices_cache = devices
        return devices

    def build_stream_source(self, device: dict[str, Any], snapshot: bool = False) -> str:
        """Build the exact go2rtc ``ring:`` source URL for a device."""
        camera_id = device.get("device_api_id") or device.get("camera_id") or device.get("id")
        device_id = device.get("device_id")
        if camera_id is None or device_id is None:
            raise RingStreamSourceError(
                "Cannot build ring: source: missing device_api_id or device_id"
            )
        token = quote(self._token(), safe="")
        source = f"ring:?camera_id={camera_id}&device_id={device_id}&refresh_token={token}"
        if snapshot:
            source += "&snapshot"
        return source

    # ------------------------------------------------------------------
    # Camera resolution
    # ------------------------------------------------------------------
    def _camera_config(self, camera_id: str) -> Any | None:
        cameras = self.cameras or getattr(self.config, "cameras", None) or []
        for camera in cameras:
            if str(getattr(camera, "id", "")) == str(camera_id):
                return camera
            if str(getattr(camera, "native_device_id", "") or "") == str(camera_id):
                return camera
        return None

    def _find_cached(self, camera_id: str) -> dict[str, Any] | None:
        for device in self._devices_cache:
            for key in (
                device.get("id"),
                device.get("device_api_id"),
                device.get("device_id"),
                device.get("name"),
            ):
                if key is not None and str(key) == str(camera_id):
                    return device
        return None

    def build_bridge_source(self, camera_id: str, refresh_token: str | None = None) -> str:
        """Build the go2rtc ``exec:`` source using the ring-client-api H.264 bridge."""
        bridge_path = Path(__file__).resolve().parent / "ring_bridge" / "index.mjs"
        token = refresh_token if refresh_token is not None else self._token()
        setter = getattr(self.stream_manager, "set_ring_refresh_token", None)
        if callable(setter):
            setter(token)
        return f"exec:node {bridge_path} --camera-id {camera_id}"

    def _resolve_source(self, camera_id: str, snapshot: bool = False) -> str:
        camera = self._camera_config(camera_id)
        if camera is not None:
            stream_url = getattr(camera, "stream_url", None)
            if stream_url and str(stream_url).startswith("ring:"):
                source = str(stream_url)
                if snapshot:
                    if "&snapshot" not in source:
                        source += "&snapshot"
                    return source
                params = parse_qs(urlsplit(source).query)
                bridge_cam_id = (
                    params.get("camera_id", [None])[0]
                    or params.get("device_id", [None])[0]
                    or getattr(camera, "native_device_id", None)
                    or camera_id
                )
                token = params.get("refresh_token", [None])[0]
                return self.build_bridge_source(str(bridge_cam_id), refresh_token=token)
        device = None
        if camera is not None:
            device = self._find_cached(str(camera.native_device_id or ""))
        if device is None:
            device = self._find_cached(camera_id)
        if device is None:
            raise RingStreamSourceError(
                f"No Ring device resolved for camera '{camera_id}'. Run native discovery first."
            )
        if snapshot:
            return self.build_stream_source(device, snapshot=True)
        bridge_cam_id = (
            device.get("device_api_id")
            or device.get("camera_id")
            or device.get("id")
            or device.get("device_id")
            or camera_id
        )
        return self.build_bridge_source(str(bridge_cam_id))

    async def _resolve_ring_device(self, camera_id: str) -> Any:
        camera = self._camera_config(camera_id)
        ring = await self._ring()
        native_id = getattr(camera, "native_device_id", None) if camera else None
        wanted = {str(camera_id)}
        if native_id:
            wanted.add(str(native_id))
        for device in self._video_devices(ring):
            api_id = getattr(device, "device_api_id", None)
            device_id = getattr(device, "device_id", None)
            name = getattr(device, "name", None)
            identifiers = {str(value) for value in (api_id, device_id, name) if value}
            if wanted & identifiers:
                return device
        raise RingStreamSourceError(
            f"Ring device '{camera_id}' was not found in the account device list"
        )

    # ------------------------------------------------------------------
    # Media capture
    # ------------------------------------------------------------------
    def _require_stream_manager(self) -> NativeStreamManager:
        if self.stream_manager is None:
            raise MediaCaptureError("No NativeStreamManager configured for native Ring capture")
        return self.stream_manager

    def _write_temp(self, suffix: str, content: bytes) -> str:
        if self.temp_manager is not None:
            temp_path = Path(self.temp_manager.create_temp_file(suffix=suffix))
            temp_path.write_bytes(content)
            return str(temp_path)
        fd, temp_name = tempfile.mkstemp(suffix=suffix, prefix="lookout-ring-")
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        return temp_name

    async def _capture_rest_snapshot(self, camera_id: str) -> bytes | None:
        """Try the opt-in REST snapshot lane, returning ``None`` on any failure."""
        client = self._snapshot_client_or_none()
        if client is None:
            return None
        device_id = self._snapshot_device_id(camera_id)
        if not device_id:
            return None
        try:
            content: bytes = await client.capture(device_id)
        except Exception as exc:  # noqa: BLE001 - the go2rtc lane is the fallback
            logger.info(
                "Ring REST snapshot unavailable for '%s': %s",
                camera_id,
                redact_error(str(exc)),
            )
            return None
        if not content.startswith(_JPEG_MAGIC):
            return None
        return content

    async def capture_snapshot_bytes(self, camera_id: str) -> bytes:
        """Capture a validated JPEG frame as bytes, with nothing written to disk.

        Prefers the opt-in REST snapshot lane, then the go2rtc bridge frame
        (including cleanup of a stale ``{camera_id}_snapshot`` stream left by an
        older build). ``RingConfig.snapshot_rest`` off never constructs the REST
        client.
        """
        camera_id = str(camera_id)
        rest = await self._capture_rest_snapshot(camera_id)
        if rest is not None:
            return rest
        manager = self._require_stream_manager()
        # Best-effort cleanup of a stale snapshot stream left by an older build,
        # so it stops reconnecting and logging 406 from go2rtc.
        stale_stream_id = f"{camera_id}_snapshot"
        streams = getattr(manager, "streams", None)
        if isinstance(streams, dict) and stale_stream_id in streams:
            remove_stream = getattr(manager, "remove_stream", None)
            if callable(remove_stream):
                try:
                    await remove_stream(stale_stream_id)
                except Exception as exc:  # noqa: BLE001 - best-effort cleanup
                    logger.debug(
                        "Could not remove stale Ring snapshot stream '%s': %s",
                        stale_stream_id,
                        exc,
                    )
            else:
                streams.pop(stale_stream_id, None)
        source = self._resolve_source(camera_id, snapshot=False)
        await manager.ensure_stream(camera_id, source)
        content = await manager.frame(camera_id)
        if not content.startswith(_JPEG_MAGIC):
            raise MediaCaptureError(
                f"Snapshot for '{camera_id}' is not a JPEG ({len(content)} bytes)"
            )
        return content

    async def capture_snapshot(self, camera_id: str) -> str:
        """Capture a real JPEG frame, preferring the opt-in REST snapshot lane.

        The old ``ring:...&snapshot`` producer re-ran Ring's 406-prone
        ``clients_api/session`` bootstrap inside go2rtc. The documented fallback
        chain is REST snapshot → go2rtc bridge frame → snapshot polling; with
        ``RingConfig.snapshot_rest`` off the REST lane is never constructed.
        """
        content = await self.capture_snapshot_bytes(camera_id)
        return self._write_temp(".jpg", content)

    async def _record_live_clip(self, camera_id: str, duration_seconds: float) -> str:
        """Record a live go2rtc MP4 clip for a native Ring camera."""
        camera_id = str(camera_id)
        source = self._resolve_source(camera_id, snapshot=False)
        manager = self._require_stream_manager()
        await manager.ensure_stream(camera_id, source)
        content = await manager.clip(camera_id, duration_seconds)
        if _MP4_FTYP not in content[:64]:
            raise MediaCaptureError(f"Clip for '{camera_id}' is not an MP4 ({len(content)} bytes)")
        return self._write_temp(".mp4", content)

    async def _record_cloud_clip(self, camera_id: str, event_id: str) -> str:
        """Download and validate the recorded cloud MP4 for an EVM event.

        The validated cloud bytes are written verbatim: Ring already provides
        the final MP4 (including any audio track), so this path must never
        transcode or remux and strip an existing audio stream.
        """
        client = self._evm_client_or_none()
        if client is None:
            raise MediaCaptureError(f"No Ring EVM client for event '{event_id}'")
        media = self._cached_evm_media(event_id)
        if media is None:
            event = await client.get_event(event_id)
            if event is None:
                raise MediaCaptureError(f"Ring EVM event '{event_id}' was not found")
            media = event.primary_media()
        if media is None:
            raise MediaCaptureError(f"Ring EVM event '{event_id}' has no usable media")
        probe = await client.fetch_media(media)
        if not probe.usable or probe.content is None:
            reason = probe.reason or probe.kind.value
            raise MediaCaptureError(f"Ring EVM media for '{event_id}' is unusable: {reason}")
        if not is_mp4_payload(probe.content):
            raise MediaCaptureError(
                f"Ring EVM media for '{event_id}' is unusable: invalid_mp4_payload"
            )
        return self._write_temp(".mp4", probe.content)

    async def record_clip(
        self,
        camera_id: str,
        duration_seconds: float = 10.0,
        *,
        event_id: str | None = None,
    ) -> str:
        """Record a clip using the documented EVM → go2rtc → snapshot chain.

        Without ``event_id`` this is exactly the historical go2rtc-only path.
        With ``event_id`` a validated cloud MP4 is preferred, then the live
        go2rtc clip, then a snapshot.
        """
        camera_id = str(camera_id)
        if event_id is None:
            return await self._record_live_clip(camera_id, duration_seconds)
        native_id = _strip_native_prefix(str(event_id))
        media_reason = "media_unavailable"
        try:
            return await self._record_cloud_clip(camera_id, native_id)
        except Exception as exc:  # noqa: BLE001 - fall through to the live clip
            media_reason = _evm_reason_token(str(exc))
        try:
            return await self._record_live_clip(camera_id, duration_seconds)
        except MediaCaptureError as exc:
            logger.info(
                "Ring clip fallback for camera '%s' event '%s': clip_fallback=snapshot "
                "(media=%s, live=%s)",
                camera_id,
                native_id,
                media_reason,
                redact_error(str(exc)),
            )
            return await self.capture_snapshot(camera_id)

    async def record_event_clip(
        self, camera_id: str, event_id: str, duration_seconds: float = 10.0
    ) -> str:
        """Event-scoped clip capability preferred by the native event poller."""
        return await self.record_clip(camera_id, duration_seconds, event_id=str(event_id))

    async def ensure_h264_stream(self, camera_id: Any = None, **kwargs: Any) -> Any:
        """Resolve/register the transcoded H.264 stream for a Ring camera."""
        camera_id = camera_id if camera_id is not None else kwargs.get("camera_id")
        camera_id = str(camera_id)
        manager = self._require_stream_manager()
        if hasattr(manager, "ensure_h264_stream"):
            return await manager.ensure_h264_stream(camera_id)
        # Fallback for managers that only expose ensure_stream; keep audio so
        # Ring-provided audio reaches go2rtc clips and streams.
        return await manager.ensure_stream(
            f"{camera_id}_h264", f"ffmpeg:{camera_id}#video=h264#audio=aac"
        )

    # Compatibility aliases for H.264 transcoding helpers.
    async def ensure_transcoded_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def register_h264_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def register_transcoded_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def start_h264_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def create_h264_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def add_h264_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def ensure_ring_h264_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def transcode_stream(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    async def ensure_h264(self, *args: Any, **kwargs: Any) -> Any:
        return await self.ensure_h264_stream(*args, **kwargs)

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def _evm_device_id(self, camera_id: str, device: Any) -> str:
        """Resolve the device id used by the EVM history request."""
        camera = self._camera_config(camera_id)
        for value in (
            getattr(device, "device_api_id", None),
            getattr(camera, "native_device_id", None) if camera is not None else None,
            camera_id,
        ):
            if value:
                return str(value)
        return camera_id

    def _map_evm_event(
        self,
        camera_id: str,
        event: RingEvmEvent,
        *,
        since: datetime | None = None,
        counters: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        """Map a typed EVM event onto the legacy payload shape, URL-safe."""
        started = event.started_at
        if since is not None and started is not None and started < _as_utc(since):
            if counters is not None:
                counters["filtered_stale"] = counters.get("filtered_stale", 0) + 1
            return None
        event_id = str(event.event_id or "")
        if not event_id:
            return None
        cv = event.cv
        detection_type = cv.detection_type if cv is not None else None
        if not is_ingestible_ring_event(event.event_type, detection_type):
            if counters is not None:
                counters["filtered_kind"] = counters.get("filtered_kind", 0) + 1
            return None
        media = event.primary_media()
        if media is not None:
            self._cache_evm_media(event_id, media)
        elif any(item.is_e2ee for item in event.media):
            logger.info("Ring EVM media skipped for event %s: e2ee_unsupported", event_id)
        descriptor = media.public_descriptor() if media is not None else {"available": False}
        cv_properties = _cv_properties(cv)
        metadata: dict[str, Any] = {
            "provider": "ring",
            "sources": ["evm"],
            "media": descriptor,
            "cv_properties": cv_properties,
            "cv": cv.model_dump() if cv is not None else None,
        }
        snapshot_url = _sanitise_metadata_value(event.snapshot_url())
        if snapshot_url:
            metadata["snapshot_url"] = snapshot_url
        return {
            "event_id": event_id,
            "camera_id": camera_id,
            "timestamp": started.isoformat() if started is not None else None,
            "kind": event.event_type,
            "answered": None,
            "detection_type": cv.detection_type if cv is not None else None,
            "event_type": _stable_event_type(
                event.event_type, cv.detection_type if cv is not None else None
            ),
            "metadata": metadata,
        }

    async def _poll_evm(
        self,
        camera_id: str,
        device: Any | None,
        since: datetime | None,
        *,
        counters: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch EVM history, falling back to the activity feed, and dedupe.

        A failed device resolution must not block the EVM lane: ``_evm_device_id``
        already falls back to the camera config and then the camera id.
        """
        client = self._evm_client_or_none()
        if client is None:
            return []
        device_id = self._evm_device_id(camera_id, device)
        payloads: list[dict[str, Any]] = []
        try:
            page: int | None = 0
            fetched = 0
            while page is not None and fetched < _EVM_MAX_PAGES:
                result = await client.get_events(device_id, since=since, page=page)
                for event in getattr(result, "events", ()):
                    if counters is not None:
                        counters["fetched"] = counters.get("fetched", 0) + 1
                    payload = self._map_evm_event(camera_id, event, since=since, counters=counters)
                    if payload is not None:
                        payloads.append(payload)
                page = getattr(result, "next_page", None)
                fetched += 1
        except Exception as exc:  # noqa: BLE001 - the activity feed is the fallback
            logger.info(
                "Ring EVM history unavailable for '%s': %s (status=%s reason=%s)",
                camera_id,
                type(exc).__name__,
                getattr(exc, "status_code", None),
                getattr(exc, "reason", None),
            )
            payloads = []
        if not payloads:
            payloads = await self._poll_activity_feed(
                client, device_id, since, camera_id, counters=counters
            )
        return self._dedupe_payloads(payloads)

    async def _poll_activity_feed(
        self,
        client: Any,
        device_id: str,
        since: datetime | None,
        camera_id: str,
        *,
        counters: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch the EVM activity feed as the second EVM source, best-effort."""
        fetch = getattr(client, "get_activity_feed", None)
        if not callable(fetch):
            return []
        try:
            result = await fetch(device_id, since=since, page=0)
        except Exception as exc:  # noqa: BLE001 - the feed is best-effort
            logger.info(
                "Ring EVM activity feed unavailable for '%s': %s (status=%s reason=%s)",
                camera_id,
                type(exc).__name__,
                getattr(exc, "status_code", None),
                getattr(exc, "reason", None),
            )
            return []
        payloads: list[dict[str, Any]] = []
        for event in getattr(result, "events", ()):
            if counters is not None:
                counters["fetched"] = counters.get("fetched", 0) + 1
            payload = self._map_evm_event(camera_id, event, since=since, counters=counters)
            if payload is not None:
                payloads.append(payload)
        return payloads

    @staticmethod
    def _dedupe_payloads(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the first payload per non-empty ``event_id``."""
        seen: set[str] = set()
        deduped: list[dict[str, Any]] = []
        for payload in payloads:
            event_id = str(payload.get("event_id") or "")
            if event_id:
                if event_id in seen:
                    continue
                seen.add(event_id)
            deduped.append(payload)
        return deduped

    @staticmethod
    def _combine_payloads(legacy: dict[str, Any], evm: dict[str, Any]) -> dict[str, Any]:
        """Enrich a legacy payload with EVM metadata; never erase a legacy value."""
        combined = dict(legacy)
        metadata = dict(legacy.get("metadata") or {})
        evm_metadata = evm.get("metadata") or {}
        metadata["provider"] = "ring"
        metadata["sources"] = ["ring_history", "evm"]
        for key in ("media", "cv"):
            if key in evm_metadata:
                metadata[key] = evm_metadata[key]
        legacy_cv = metadata.get("cv_properties")
        merged_cv = dict(legacy_cv) if isinstance(legacy_cv, dict) else {}
        evm_cv = evm_metadata.get("cv_properties")
        if isinstance(evm_cv, dict):
            merged_cv.update({key: value for key, value in evm_cv.items() if value is not None})
        if merged_cv:
            metadata["cv_properties"] = merged_cv
        metadata = _sanitise_metadata_value(metadata)
        combined["metadata"] = metadata
        if combined.get("detection_type") is None:
            combined["detection_type"] = evm.get("detection_type")
        return combined

    def _merge_payloads(
        self, legacy: list[dict[str, Any]], evm: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Merge legacy and EVM payloads, deduplicating on ``event_id``."""
        evm_by_id: dict[str, dict[str, Any]] = {}
        for payload in evm:
            event_id = str(payload.get("event_id") or "")
            if event_id and event_id not in evm_by_id:
                evm_by_id[event_id] = payload
        merged: list[dict[str, Any]] = []
        merged_ids: set[str] = set()
        for payload in legacy:
            event_id = str(payload.get("event_id") or "")
            enriched = evm_by_id.get(event_id) if event_id else None
            if enriched is not None:
                merged.append(self._combine_payloads(payload, enriched))
            else:
                merged.append(payload)
            if event_id:
                merged_ids.add(event_id)
        for payload in evm:
            event_id = str(payload.get("event_id") or "")
            if event_id and event_id in merged_ids:
                continue
            merged.append(payload)
            if event_id:
                merged_ids.add(event_id)
        return merged

    async def poll_events(
        self,
        camera_id: str,
        since: datetime | None = None,
        *,
        seen_event_ids: Set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Poll real Ring history events for a camera."""
        camera_id = str(camera_id)
        resolved_device: Any | None = None

        async def _attempt() -> tuple[list[dict[str, Any]], int, int, int, bool, bool]:
            nonlocal resolved_device
            device = await self._resolve_ring_device(camera_id)
            resolved_device = device
            since_moment = _as_utc(since) if since is not None else None

            # Ring history is capped per call. Page backwards with ``older_than``
            # (a native event id) until the lookback is covered or the cap is hit.
            raw_history: list[dict[str, Any]] = []
            seen_raw_ids: set[str] = set()
            older_than: int | None = None
            page_full = False
            for _ in range(self.history_max_pages):
                call: dict[str, Any] = {"limit": self.history_limit}
                if older_than is not None:
                    call["older_than"] = older_than
                page = await device.async_history(**call)
                if not isinstance(page, Sequence):
                    break
                rows = [item for item in page if isinstance(item, dict)]
                if not rows:
                    break
                page_full = len(rows) >= self.history_limit
                page_all_seen = bool(seen_event_ids) and bool(rows)
                oldest_created: datetime | None = None
                oldest_id: int | None = None
                for item in rows:
                    raw_id = str(item.get("id") or item.get("ding_id") or "")
                    if (
                        page_all_seen
                        and seen_event_ids is not None
                        and (not raw_id or raw_id not in seen_event_ids)
                    ):
                        page_all_seen = False
                    if raw_id and raw_id in seen_raw_ids:
                        continue
                    if raw_id:
                        seen_raw_ids.add(raw_id)
                    raw_history.append(item)
                    created = _parse_datetime(item.get("created_at"))
                    if created is not None and (oldest_created is None or created < oldest_created):
                        oldest_created = created
                    try:
                        numeric_id = int(raw_id)
                    except (TypeError, ValueError):
                        numeric_id = None
                    if numeric_id is not None and (oldest_id is None or numeric_id < oldest_id):
                        oldest_id = numeric_id
                if page_all_seen:
                    break
                if (
                    since_moment is not None
                    and oldest_created is not None
                    and oldest_created < since_moment
                ):
                    break
                if not page_full:
                    break
                if oldest_id is None:
                    break
                older_than = oldest_id

            fetched_count = len(raw_history)
            filtered_stale_count = 0
            filtered_kind_count = 0
            # Track raw emptiness for caller's retry decision.
            raw_empty = not raw_history

            payloads: list[dict[str, Any]] = []
            for item in raw_history:
                created = _parse_datetime(item.get("created_at"))
                if since_moment is not None and created is not None and created < since_moment:
                    filtered_stale_count += 1
                    continue
                cv_properties = _cv_properties(item.get("cv_properties"))
                detection_type = cv_properties["detection_type"]
                kind = item.get("kind")
                if not is_ingestible_ring_event(kind, detection_type):
                    filtered_kind_count += 1
                    continue
                event_id = str(item.get("id") or item.get("ding_id") or "")
                snapshot_url = _sanitise_metadata_value(item.get("snapshot_url"))
                metadata: dict[str, Any] = {
                    "provider": "ring",
                    "recording": item.get("recording"),
                    "snapshot_url": snapshot_url,
                    "cv_properties": cv_properties,
                }
                if snapshot_url:
                    metadata["snapshot_available"] = True
                payloads.append(
                    {
                        "event_id": event_id,
                        "camera_id": camera_id,
                        "timestamp": created.isoformat() if created else None,
                        "kind": kind,
                        "answered": item.get("answered"),
                        "detection_type": detection_type,
                        "event_type": _stable_event_type(kind, detection_type),
                        "metadata": metadata,
                    }
                )
            return (
                payloads,
                fetched_count,
                filtered_stale_count,
                filtered_kind_count,
                page_full,
                raw_empty,
            )

        payloads: list[dict[str, Any]] = []
        fetched_count = 0
        filtered_stale_count = 0
        filtered_kind_count = 0
        page_full = False
        raw_empty = True
        legacy_error: Exception | None = None
        max_attempts = max(2, len(self._profile_state.profiles) + 1)
        denials = 0
        for attempt in range(max_attempts):
            try:
                (
                    payloads,
                    fetched_count,
                    filtered_stale_count,
                    filtered_kind_count,
                    page_full,
                    raw_empty,
                ) = await _attempt()
            except Exception as exc:  # noqa: BLE001 - caller handles
                self.consecutive_failures += 1
                self._last_error = redact_error(f"{type(exc).__name__}: {exc}")
                if is_authz_denied(exc):
                    denials += 1
                    if denials >= len(self._profile_state.profiles):
                        auth_error = RingAuthError(
                            "ring_authz_denied: Ring rejected all available client profiles "
                            f"({denials} of {len(self._profile_state.profiles)} profile(s)) "
                            f"after {attempt + 1} attempt(s); check the refresh token "
                            "and retry later."
                        )
                        if not getattr(self.config, "evm_history", False):
                            raise auth_error from exc
                        legacy_error = auth_error
                        break
                    self._profile_state.rotate()
                    await self._invalidate_ring_client()
                    continue
                if getattr(self.config, "evm_history", False):
                    legacy_error = exc
                    break
                if attempt == 0:
                    await self._invalidate_ring_client()
                    continue
                raise

            # Retry once on suspicious empty history for internal (non-external) clients.
            if raw_empty and attempt == 0 and self._external_client is None:
                await self._invalidate_ring_client()
                continue
            break

        # The EVM lane fetches exactly once per tick, after the legacy retry
        # decision, so a quiet camera no longer issues two EVM requests.
        evm_counters: dict[str, int] = {"fetched": 0, "filtered_stale": 0, "filtered_kind": 0}
        if getattr(self.config, "evm_history", False):
            try:
                evm_payloads = await self._poll_evm(
                    camera_id, resolved_device, since, counters=evm_counters
                )
            except Exception as exc:  # noqa: BLE001 - EVM is best-effort only
                logger.info(
                    "Ring EVM history unavailable for '%s': %s",
                    camera_id,
                    type(exc).__name__,
                )
                evm_payloads = []
            if evm_payloads:
                payloads = self._merge_payloads(payloads, evm_payloads)
        fetched_count += int(evm_counters.get("fetched") or 0)
        filtered_stale_count += int(evm_counters.get("filtered_stale") or 0)
        filtered_kind_count += int(evm_counters.get("filtered_kind") or 0)

        if legacy_error is not None and not payloads:
            raise legacy_error
        if legacy_error is not None:
            logger.info(
                "Ring legacy history unavailable for '%s': %s",
                camera_id,
                type(legacy_error).__name__,
            )

        # Persist rotated tokens after a successful fetch.
        if self._auth is not None:
            with contextlib.suppress(Exception):
                self._persist_refreshed_token(self._auth)

        self._last_success = datetime.now(UTC)
        self._last_event_count = len(payloads)
        self._last_error = None
        self.consecutive_failures = 0
        return PollEventsResult(
            payloads,
            fetched_count=fetched_count,
            filtered_stale_count=filtered_stale_count,
            filtered_kind_count=filtered_kind_count,
            page_full=page_full,
        )

    async def ingest_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        """Build a CameraEvent from a real Ring event payload."""
        if not isinstance(payload, dict) or not payload:
            raise ValueError(
                "RingNativeAdapter.ingest_event requires a real event payload; "
                "refusing to invent one"
            )
        camera_id = str(
            payload.get("camera_id")
            or payload.get("device_id")
            or payload.get("device_api_id")
            or ""
        )
        if not camera_id:
            raise ValueError("Ring event payload does not identify a camera")
        event_id = str(payload.get("event_id") or uuid.uuid4())
        timestamp = _parse_datetime(payload.get("timestamp")) or datetime.now(UTC)
        kind = payload.get("kind")
        detection_type = payload.get("detection_type")
        if not is_ingestible_ring_event(kind, detection_type):
            raise ValueError(
                "RingNativeAdapter refuses to build a CameraEvent from a live-session row"
            )
        category = _category_from(kind, detection_type)
        event_type = str(payload.get("event_type") or _stable_event_type(kind, detection_type))
        summary = f"Ring {kind or 'event'}"
        if detection_type:
            summary += f" ({detection_type})"
        boxes, ring_provenance = extract_rendering_control(payload)
        metrics = DetectionMetrics(
            confidence=0.0,
            bounding_boxes=boxes,
            duration_seconds=float(payload.get("duration_seconds") or 0.0),
        )
        raw_metadata = _sanitise_metadata_value(dict(payload.get("metadata") or {}))
        metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        metadata.pop("rendering_control", None)
        if boxes:
            metadata["motion_tagging"] = {"source": RING_CV_MODEL_NAME, "boxes": len(boxes)}
        metadata.setdefault("provider", "ring")
        metadata.setdefault("event_type", event_type)
        media_uri = _local_media_uri(payload.get("media_uri"))
        snapshot_uri = _local_media_uri(payload.get("snapshot_uri"))
        return CameraEvent(
            id=f"ring-{event_id}",
            camera_id=camera_id,
            timestamp=timestamp,
            category=category,
            threat_level=ThreatLevel.MEDIUM
            if category == EventCategory.UNKNOWN_VISITOR
            else ThreatLevel.LOW,
            summary=summary,
            metrics=metrics,
            provenance=[ring_provenance] if ring_provenance is not None else [],
            media_uri=media_uri,
            snapshot_uri=snapshot_uri,
            metadata=metadata,
        )

    # Compatibility aliases used by the previous scaffold and application code.
    async def ingest(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def ingest_ring_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def capture_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def handle_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def on_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def process_event(self, payload: dict[str, Any] | None = None) -> CameraEvent:
        return await self.ingest_event(payload)

    async def fetch_events(
        self, camera_id: str, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        return await self.poll_events(camera_id, since)

    async def get_events(
        self, camera_id: str, since: datetime | None = None
    ) -> list[dict[str, Any]]:
        return await self.poll_events(camera_id, since)
