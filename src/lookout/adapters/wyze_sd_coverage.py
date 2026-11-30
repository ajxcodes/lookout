"""Read-only Wyze SD-card coverage adapter (#72).

Coverage comes from the device-management ``sd-card::query-playback-info``
action (or the Hualai ``get_playback_info_by_minute`` data-channel envelope).
The adapter only gates, pages 60-minute windows, decodes the returned minute
bitmap, and merges/clips the intervals; it never requests media. V1 is scoped
to V3-class models (Cam v3 / Pan v3); the legacy gwell playback path is out of
scope.
"""

from __future__ import annotations

import inspect
import itertools
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from lookout.adapters.wyze_device_identity import (
    iter_cameras,
    resolve_wyze_device_identity,
)
from lookout.domain.models import SdCoverageInterval, SdCoverageResult
from lookout.domain.sd_coverage import (
    DEFAULT_SLOTS,
    SdCoverageDecodeError,
    decode_sd_bit_mask,
    ensure_utc,
    merge_sd_intervals,
)

logger = logging.getLogger(__name__)

SD_CAPABILITY = "sd-card"
QUERY_PLAYBACK_INFO = "sd-card::query-playback-info"
DEFAULT_SD_COVERAGE_MODELS = frozenset({"WYZE_CAKP2JFUS", "HL_PAN3"})
WINDOW_MINUTES = 60
WINDOW_SECONDS = 3600
MAX_WINDOWS = 25

_CONTAINER_KEYS = ("response", "data", "result", "params", "body", "payload")
_START_KEYS = ("start_time", "startTime")
_MASK_KEYS = ("bit_mask", "bitMask")
_MESSAGE_KEYS = ("msg", "message", "error", "errmsg")
_SUCCESS_CODES = frozenset({0, 1, 200})
_NO_SD_CARD_MARKERS = (
    "no sdcard",
    "no sd card",
    "no card",
    "sdcard not",
    "sd card not",
    "not inserted",
    "unsupported",
    "not support",
)


class WyzeSdCoverageError(RuntimeError):
    """Raised when the SD coverage control lane fails or returns garbage."""

    status_code = 502


class SdCoverageUnsupported(WyzeSdCoverageError):
    """Raised when a transport proves the device cannot answer coverage."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@runtime_checkable
class SdCoverageTransport(Protocol):
    """One 60-minute playback-info window over an injected control lane."""

    async def query_playback_info(
        self, camera_id: str, start_time: int, duration_minutes: int = WINDOW_MINUTES
    ) -> Any:
        """Return the raw device reply for one coverage window."""
        ...


def _iter_mappings(payload: Any) -> Iterator[Mapping[str, Any]]:
    """Yield payload mappings, outermost first, descending documented containers."""
    if not isinstance(payload, Mapping):
        return
    yield payload
    for key in _CONTAINER_KEYS:
        nested = payload.get(key)
        if isinstance(nested, Mapping):
            yield from _iter_mappings(nested)


def _coerce_code(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _find_value(payload: Any, keys: Iterable[str]) -> Any:
    for mapping in _iter_mappings(payload):
        for key in keys:
            if key in mapping:
                return mapping[key]
    return None


def _first_message(payload: Any) -> str:
    for mapping in _iter_mappings(payload):
        for key in _MESSAGE_KEYS:
            value = mapping.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def _rejection_reason(payload: Any) -> str:
    message = _first_message(payload).lower()
    if any(marker in message for marker in _NO_SD_CARD_MARKERS):
        return "no_sd_card"
    return "device_rejected"


def _classify(payload: Any) -> str | None:
    """Return an unsupported reason, or ``None`` for a successful reply.

    A nested ``result`` (inside ``response``/``data``/``payload``) is visited
    after the envelope, so it takes precedence over an envelope-level
    ``code: 1`` transport ACK.
    """
    if not isinstance(payload, Mapping):
        raise WyzeSdCoverageError("SD coverage payload is not an object")
    for mapping in _iter_mappings(payload):
        if "result" in mapping:
            code = _coerce_code(mapping["result"])
            if code is not None and code not in _SUCCESS_CODES:
                return _rejection_reason(payload)
        if "code" in mapping:
            code = _coerce_code(mapping["code"])
            if code is not None and code not in _SUCCESS_CODES:
                return _rejection_reason(payload)
    return None


def _payload_start(payload: Any, fallback: int) -> int:
    value = _find_value(payload, _START_KEYS)
    if value is None:
        return fallback
    if isinstance(value, bool):
        raise WyzeSdCoverageError("SD coverage start_time is malformed")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise WyzeSdCoverageError("SD coverage start_time is malformed") from exc


def _unsupported(reason: str) -> SdCoverageResult:
    return SdCoverageResult(supported=False, intervals=[], reason=reason)


class CloudSdCoverageTransport:
    """``SdCoverageTransport`` over the Wyze device-management control lane."""

    def __init__(
        self,
        *,
        iot_cloud: Any,
        cameras: Any = (),
        device_resolver: Any = None,
        native_adapter: Any = None,
        user_id: str | None = None,
    ) -> None:
        self.iot_cloud = iot_cloud
        self._cameras_source = cameras
        self.cameras = cameras if callable(cameras) else list(cameras or [])
        self.device_resolver = device_resolver
        self.native_adapter = native_adapter
        self._user_id = user_id
        self._identities: dict[str, tuple[str, str]] = {}
        self._capability_iids: dict[str, int] = {}
        self._primed: set[str] = set()
        self._unsupported_devices: set[str] = set()

    def _iter_cameras(self) -> list[Any]:
        return iter_cameras(self._cameras_source)

    def _resolve_identity(self, camera_id: str) -> tuple[str, str] | None:
        cid = str(camera_id)
        cached = self._identities.get(cid)
        if cached is not None:
            return cached
        identity = resolve_wyze_device_identity(
            cid,
            cameras=self._cameras_source,
            device_resolver=self.device_resolver,
            native_adapter=self.native_adapter,
        )
        if identity is None:
            return None
        self._identities[cid] = (identity.device_id, identity.model)
        return self._identities[cid]

    def _request_user_id(self) -> str | None:
        cloud = self.iot_cloud
        cloud_user_id = getattr(cloud, "user_id", None)
        if cloud_user_id:
            return str(cloud_user_id)
        native = self.native_adapter
        if native is not None:
            native_user_id = getattr(native, "user_id", None)
            if native_user_id:
                return str(native_user_id)
        if self._user_id is not None:
            return self._user_id
        return None

    async def _ensure_capability(self, device_id: str, model: str) -> int | None:
        if device_id in self._unsupported_devices:
            raise SdCoverageUnsupported("unsupported_capability")
        cached = self._capability_iids.get(device_id)
        if cached is not None:
            return cached
        if device_id in self._primed:
            return None
        self._primed.add(device_id)
        try:
            probe = await self.iot_cloud.get_iot_prop(
                device_id,
                model,
                user_id=self._request_user_id(),
                capabilities=[SD_CAPABILITY],
                properties=[QUERY_PLAYBACK_INFO],
            )
        except Exception:  # noqa: BLE001 - probe failure degrades to a null iid
            # Log by field presence only: never values, ids, or tokens.
            logger.debug("Wyze sd-card capability probe failed; iid unknown")
            return None
        iid_map = getattr(probe, "capability_iids", None) or {}
        iid = iid_map.get(SD_CAPABILITY) if isinstance(iid_map, Mapping) else None
        if isinstance(iid, int) and not isinstance(iid, bool):
            self._capability_iids[device_id] = iid
            return iid
        if getattr(probe, "capability_map_known", False):
            self._unsupported_devices.add(device_id)
            raise SdCoverageUnsupported("unsupported_capability")
        return None

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        if isinstance(payload, Mapping):
            for key in ("response", "data"):
                nested = payload.get(key)
                if isinstance(nested, Mapping):
                    return nested
        return payload

    async def query_playback_info(
        self, camera_id: str, start_time: int, duration_minutes: int = WINDOW_MINUTES
    ) -> Any:
        identity = self._resolve_identity(camera_id)
        if identity is None:
            raise SdCoverageUnsupported("no_device_identity")
        device_id, model = identity
        capability_iid = await self._ensure_capability(device_id, model)
        result = await self.iot_cloud.run_action(
            device_id,
            model,
            user_id=self._request_user_id(),
            capability=SD_CAPABILITY,
            properties=[
                {
                    "separator": "::",
                    "prop": QUERY_PLAYBACK_INFO,
                    "value": {
                        "start_time": int(start_time),
                        "duration": int(duration_minutes),
                    },
                }
            ],
            capability_iid=capability_iid,
        )
        return self._unwrap(result)


class DataChannelSdCoverageTransport:
    """Protocol-exact Hualai seam behind an injected async/sync sender.

    The envelope mirrors the observed app command; this transport never opens
    a channel by itself and never touches the media plane.
    """

    def __init__(
        self,
        *,
        send: Callable[[str, dict[str, Any]], Any],
    ) -> None:
        self._send = send
        self._tids = itertools.count(1)

    async def query_playback_info(
        self, camera_id: str, start_time: int, duration_minutes: int = WINDOW_MINUTES
    ) -> Any:
        envelope: dict[str, Any] = {
            "command": "get_playback_info_by_minute",
            "tid": next(self._tids),
            "ts": int(datetime.now(tz=UTC).timestamp() * 1000),
            "params": {
                "start_time": int(start_time),
                "duration": int(duration_minutes),
            },
        }
        reply = self._send(str(camera_id), envelope)
        if inspect.isawaitable(reply):
            reply = await reply
        if not isinstance(reply, Mapping):
            raise WyzeSdCoverageError("data-channel playback-info reply is not an object")
        return dict(reply)


class WyzeSdCoverageAdapter:
    """Camera-aware ``SdCoveragePort`` over a coverage transport."""

    def __init__(
        self,
        *,
        iot_cloud: Any = None,
        transport: SdCoverageTransport | None = None,
        cameras: Any = (),
        device_resolver: Any = None,
        native_adapter: Any = None,
        model_allowlist: Iterable[str] | None = None,
        user_id: str | None = None,
    ) -> None:
        self.iot_cloud = iot_cloud
        self._cameras_source = cameras
        self.cameras = cameras if callable(cameras) else list(cameras or [])
        self.device_resolver = device_resolver
        self.native_adapter = native_adapter
        self.model_allowlist: set[str] = (
            set(model_allowlist) if model_allowlist is not None else set(DEFAULT_SD_COVERAGE_MODELS)
        )
        self._user_id = user_id
        if transport is None and iot_cloud is not None:
            transport = CloudSdCoverageTransport(
                iot_cloud=iot_cloud,
                cameras=cameras,
                device_resolver=device_resolver,
                native_adapter=native_adapter,
                user_id=user_id,
            )
        self.transport = transport

    def _iter_cameras(self) -> list[Any]:
        return iter_cameras(self._cameras_source)

    def _camera(self, camera_id: str) -> Any:
        for camera in self._iter_cameras():
            if str(getattr(camera, "id", "")) == str(camera_id):
                return camera
        return None

    def _gate(self, camera_id: str) -> SdCoverageResult | None:
        camera = self._camera(camera_id)
        if camera is None:
            return _unsupported("unknown_camera")
        if getattr(camera, "sd_coverage_enabled", False) is not True:
            return _unsupported("disabled")
        identity = resolve_wyze_device_identity(
            str(camera_id),
            cameras=self._cameras_source,
            device_resolver=self.device_resolver,
            native_adapter=self.native_adapter,
        )
        if identity is None:
            return _unsupported("no_device_identity")
        if identity.model not in self.model_allowlist:
            return _unsupported("unsupported_model")
        if self.transport is None:
            return _unsupported("no_transport")
        return None

    @staticmethod
    def _find_value(payload: Any, keys: Iterable[str]) -> Any:
        return _find_value(payload, keys)

    @staticmethod
    def _classify(payload: Any) -> str | None:
        return _classify(payload)

    @staticmethod
    def _payload_start(payload: Any, fallback: int) -> int:
        return _payload_start(payload, fallback)

    def _decode_payload(
        self, payload: Any, cursor: int, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        """Decode one window payload, clipped to the requested range."""
        bit_mask = self._find_value(payload, _MASK_KEYS)
        if bit_mask is None:
            return []
        if not isinstance(bit_mask, str | bytes):
            raise WyzeSdCoverageError("SD coverage bit_mask is malformed")
        window_epoch = self._payload_start(payload, cursor)
        window_start = datetime.fromtimestamp(window_epoch, tz=UTC)
        try:
            decoded = decode_sd_bit_mask(bit_mask, window_start, slots=DEFAULT_SLOTS)
        except SdCoverageDecodeError as exc:
            raise WyzeSdCoverageError("invalid SD coverage bit mask") from exc
        clipped: list[tuple[datetime, datetime]] = []
        for slot_start, slot_end in decoded:
            clip_start = max(slot_start, start)
            clip_end = min(slot_end, end)
            if clip_start < clip_end:
                clipped.append((clip_start, clip_end))
        return clipped

    async def get_sd_coverage(
        self, camera_id: str, start: datetime, end: datetime
    ) -> SdCoverageResult:
        gated = self._gate(camera_id)
        if gated is not None:
            return gated
        transport = self.transport
        if transport is None:  # defensive: the gate already rejected this
            return _unsupported("no_transport")

        start_dt = ensure_utc(start)
        end_dt = ensure_utc(end)
        start_epoch = int(start_dt.timestamp())
        end_epoch = int(end_dt.timestamp())
        if start_epoch >= end_epoch:
            raise ValueError("SD coverage range must be positive")

        intervals: list[tuple[datetime, datetime]] = []
        cursor = start_epoch
        windows = 0
        while cursor < end_epoch:
            windows += 1
            if windows > MAX_WINDOWS:
                raise ValueError(f"SD coverage range exceeds {MAX_WINDOWS} windows")
            try:
                payload = await transport.query_playback_info(
                    str(camera_id), cursor, WINDOW_MINUTES
                )
            except SdCoverageUnsupported as exc:
                return _unsupported(exc.reason)

            reason = self._classify(payload)
            if reason is not None:
                return _unsupported(reason)

            intervals.extend(self._decode_payload(payload, cursor, start_dt, end_dt))
            cursor += WINDOW_SECONDS

        merged = merge_sd_intervals(intervals)
        return SdCoverageResult(
            supported=True,
            intervals=[
                SdCoverageInterval(start=interval_start, end=interval_end)
                for interval_start, interval_end in merged
            ],
            reason=None,
        )


__all__ = [
    "DEFAULT_SD_COVERAGE_MODELS",
    "MAX_WINDOWS",
    "QUERY_PLAYBACK_INFO",
    "SD_CAPABILITY",
    "WINDOW_MINUTES",
    "WINDOW_SECONDS",
    "CloudSdCoverageTransport",
    "DataChannelSdCoverageTransport",
    "SdCoverageTransport",
    "SdCoverageUnsupported",
    "WyzeSdCoverageAdapter",
    "WyzeSdCoverageError",
]
