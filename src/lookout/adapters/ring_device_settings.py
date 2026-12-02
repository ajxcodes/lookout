"""Typed Ring device-settings and health adapter over the documented REST bases.

Every upstream path/verb is taken from
``docs/reverse-engineering/ring-protocol-notes.md`` §3.3, §3.4 and §6. The
adapter imports only the standard library, ``httpx`` and the domain models: no
sibling adapter, config module or provider module is imported. Identity,
bearer tokens and discovery are injected by the provider factory so the
``RingNativeAdapter`` mapping stays the single source of ``device_api_id``.

Verification status (protocol notes win over the issue sketch):

- ``GET devices/v1/devices/{device_api_id}`` — path/verb high-confidence (§3.3).
  Response field casing is **UNVERIFIED**; the mapped discovery seed fills any
  missing typed field.
- ``GET clients_api/ring_devices/{device_api_id}`` — legacy fallback, high
  (§3.4), used only when the v1 read answers 404/405.
- ``GET clients_api/doorbots/{device_api_id}/motion_sensitivity_profile`` —
  path/verb high (§3.4/§6). The response body wrapper is **UNVERIFIED**; the
  ``motion_sensitivity_profile`` object is preserved verbatim (redacted).
- ``PUT clients_api/doorbots/{device_api_id}`` — path/verb high (§3.4/§6).
  The write-body wrapper is **UNVERIFIED** and isolated in
  ``MOTION_PROFILE_WRITE_BODY_KEY``.
- ``GET clients_api/doorbots/{device_api_id}/event_types`` — path/verb high
  (§3.4/§6). The envelope shape is **UNVERIFIED**; a bare list and an
  ``event_types`` key are the only accepted forms.
- ``GET`` device health — there is no dedicated health endpoint in the notes.
  Reachability is **UNVERIFIED** beyond ``connection_status == "online"``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit

import httpx

from lookout.domain.models import (
    DeviceEventTypes,
    DeviceHealth,
    DeviceInfo,
    MotionProfile,
    MotionProfileWriteResult,
)

DEVICE_PATH = "devices/v1/devices/{device_api_id}"
LEGACY_DEVICE_PATH = "clients_api/ring_devices/{device_api_id}"
MOTION_PROFILE_PATH = "clients_api/doorbots/{device_api_id}/motion_sensitivity_profile"
MOTION_PROFILE_WRITE_PATH = "clients_api/doorbots/{device_api_id}"
EVENT_TYPES_PATH = "clients_api/doorbots/{device_api_id}/event_types"

# UNVERIFIED: the upstream write body wrapper. The notes confirm the PUT path
# and verb, not the body shape. Keep the wrapper in one place so a live capture
# can correct it without touching the route, service or tests.
MOTION_PROFILE_WRITE_BODY_KEY = "motion_sensitivity_profile"

_DEFAULT_BASE_URL = "https://api.ring.com"
_DEFAULT_USER_AGENT = "android:com.ringapp"
_REDACTION_DEPTH = 8
_REDACTED = "<redacted>"
_SECRET_KEYS = frozenset(
    {
        "token",
        "refresh_token",
        "password",
        "secret",
        "authorization",
        "cookie",
        "credential",
        "stream_source",
    }
)
_QUERY_SECRET_KEYS = frozenset({"token", "sig", "signature", "access_token", "refresh_token"})
_TYPED_DEVICE_FIELDS = (
    "device_id",
    "name",
    "model",
    "kind",
    "family",
    "connection_status",
)
_MISSING = object()


class RingDeviceSettingsError(RuntimeError):
    """A safe, fixed-message Ring device-settings failure."""

    def __init__(self, message: str, *, reason: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


class RingDeviceSettingsAuthError(RingDeviceSettingsError):
    """401/403 after the single allowed refresh, or a failed refresh."""


class RingDeviceSettingsNotFoundError(RingDeviceSettingsError):
    """The device id is not in the mapped discovery set, or upstream 404s."""


class RingDeviceSettingsResponseError(RingDeviceSettingsError):
    """The upstream response is not the expected JSON shape."""


class RingDeviceSettingsAdapter:
    """``DeviceSettingsPort`` implementation over the Ring REST bases."""

    def __init__(
        self,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        token_provider: Callable[[], str | None],
        token_refresher: Callable[[], Awaitable[str | None]] | None = None,
        devices_provider: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        user_agent: str | None = None,
        hardware_id: str | None = None,
        client_api_version: int | str | None = None,
    ) -> None:
        self.base_url = (base_url or _DEFAULT_BASE_URL).rstrip("/")
        self._token_provider = token_provider
        self._token_refresher = token_refresher
        self._devices_provider = devices_provider
        self._client = client
        self._owns_client = client is None
        self.timeout = float(timeout)
        self._user_agent = user_agent or _DEFAULT_USER_AGENT
        self._hardware_id = str(hardware_id) if hardware_id else None
        self._client_api_version = (
            str(client_api_version) if client_api_version is not None else None
        )
        self._access_token: str | None = None

    # ------------------------------------------------------------------
    # Lifecycle / representation
    # ------------------------------------------------------------------
    def __repr__(self) -> str:
        return f"RingDeviceSettingsAdapter(base_url={self.base_url!r})"

    async def close(self) -> None:
        """Close only an owned HTTP client; an injected client is left open."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout), follow_redirects=False
            )
            self._owns_client = True
        return self._client

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    # ------------------------------------------------------------------
    # Token acquisition and refresh
    # ------------------------------------------------------------------
    def _provider_token(self) -> str | None:
        try:
            token = self._token_provider()
        except Exception:  # noqa: BLE001 - a broken token source is auth failure
            return None
        return str(token) if token else None

    async def _refresh_token(self) -> str | None:
        if self._token_refresher is None:
            return None
        try:
            token = await self._token_refresher()
        except Exception:  # noqa: BLE001 - mapped to refresh_failed by the caller
            return None
        if not token:
            return None
        self._access_token = str(token)
        return self._access_token

    async def _acquire_token(self) -> str:
        if self._access_token:
            return self._access_token
        token = self._provider_token()
        if token:
            self._access_token = token
            return token
        refreshed = await self._refresh_token()
        if not refreshed:
            raise RingDeviceSettingsAuthError(
                "Ring device settings authorization is unavailable",
                reason="auth_unavailable",
            )
        return refreshed

    # ------------------------------------------------------------------
    # Redaction
    # ------------------------------------------------------------------
    @staticmethod
    def _is_secret_key(key: str) -> bool:
        normalized = key.strip().lower()
        return normalized in _SECRET_KEYS or normalized.endswith("_token")

    @staticmethod
    def _redact_url(value: str) -> str:
        if "://" not in value:
            return value
        parts = urlsplit(value)
        if not parts.scheme or not parts.netloc:
            return value
        query = parse_qs(parts.query)
        if any(key in query for key in _QUERY_SECRET_KEYS):
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        return value

    def _redact_value(self, value: Any, depth: int = 0) -> Any:
        """Bound the payload depth and redact secret keys/query values."""
        if depth > _REDACTION_DEPTH:
            return _REDACTED
        if isinstance(value, dict):
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                text = str(key)
                redacted[text] = (
                    _REDACTED if self._is_secret_key(text) else self._redact_value(item, depth + 1)
                )
            return redacted
        if isinstance(value, list):
            return [self._redact_value(item, depth + 1) for item in value]
        if isinstance(value, str):
            return self._redact_url(value)
        return value

    def _metadata_from(
        self, payload: dict[str, Any], *, exclude: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        for key, value in payload.items():
            text = str(key)
            if text in _TYPED_DEVICE_FIELDS or text in {"device_api_id", "id"}:
                continue
            if text in exclude:
                continue
            metadata[text] = _REDACTED if self._is_secret_key(text) else self._redact_value(value)
        return metadata

    # ------------------------------------------------------------------
    # Device resolution
    # ------------------------------------------------------------------
    @staticmethod
    def _safe_seed(device: dict[str, Any]) -> dict[str, Any]:
        """Copy only the safe mapped-device fields; never the stream source."""
        api_id = device.get("device_api_id", device.get("id", device.get("device_id")))
        seed: dict[str, Any] = {
            "device_api_id": str(api_id) if api_id is not None else None,
            "device_id": device.get("device_id"),
            "name": device.get("name"),
            "model": device.get("model"),
            "kind": device.get("kind"),
            "family": device.get("family"),
            "connection_status": device.get("connection_status"),
            "metadata": {},
        }
        return seed

    async def _resolve_device(self, device_id: str) -> dict[str, Any]:
        key = str(device_id)
        if self._devices_provider is not None:
            try:
                devices = await self._devices_provider()
            except Exception:  # noqa: BLE001 - discovery failure degrades, not fails
                return {
                    "device_api_id": key,
                    "device_id": None,
                    "name": None,
                    "model": None,
                    "kind": None,
                    "family": None,
                    "connection_status": None,
                    "metadata": {"discovery": "unavailable"},
                }
            for device in devices or []:
                if not isinstance(device, dict):
                    continue
                keys = {
                    str(device.get("device_api_id")),
                    str(device.get("id")),
                    str(device.get("device_id")),
                }
                if key in keys:
                    seed = self._safe_seed(device)
                    if not seed["device_api_id"]:
                        break
                    return seed
            raise RingDeviceSettingsNotFoundError("Ring device not found", reason="not_found")
        return {
            "device_api_id": key,
            "device_id": None,
            "name": None,
            "model": None,
            "kind": None,
            "family": None,
            "connection_status": None,
            "metadata": {"discovery": "unavailable"},
        }

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------
    def _headers(self, token: str, *, json_body: bool) -> dict[str, str]:
        headers = {
            "accept": "application/json",
            "authorization": f"Bearer {token}",
            "user-agent": self._user_agent,
        }
        if self._hardware_id:
            headers["hardware_id"] = self._hardware_id
        if self._client_api_version is not None:
            headers["client-api-version"] = self._client_api_version
        if json_body:
            headers["content-type"] = "application/json"
        return headers

    @staticmethod
    def _raise_for_status(response: httpx.Response, *, allow_status: frozenset[int]) -> None:
        status = response.status_code
        if status in allow_status or 200 <= status < 300:
            return
        if status == 404:
            raise RingDeviceSettingsNotFoundError(
                "Ring device settings resource not found",
                reason="not_found",
                status_code=status,
            )
        if 300 <= status < 400:
            raise RingDeviceSettingsError(
                "Ring device settings request was redirected",
                reason="redirected",
                status_code=status,
            )
        if status == 429:
            raise RingDeviceSettingsError(
                "Ring device settings request was rate limited",
                reason="rate_limited",
                status_code=status,
            )
        if status >= 500:
            raise RingDeviceSettingsError(
                "Ring device settings upstream failed",
                reason="upstream_failed",
                status_code=status,
            )
        raise RingDeviceSettingsError(
            "Ring device settings request was rejected",
            reason="http_rejected",
            status_code=status,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_status: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        client = self._http()
        token = await self._acquire_token()
        for attempt in range(2):
            try:
                response = await client.request(
                    method,
                    self._url(path),
                    headers=self._headers(token, json_body=json_body is not None),
                    json=json_body,
                )
            except httpx.RequestError as exc:
                raise RingDeviceSettingsError(
                    "Ring device settings request failed", reason="network_error"
                ) from exc
            if response.status_code in (401, 403):
                if attempt == 0:
                    refreshed = await self._refresh_token()
                    if refreshed:
                        token = refreshed
                        continue
                    raise RingDeviceSettingsAuthError(
                        "Ring device settings token refresh failed",
                        reason="refresh_failed",
                        status_code=response.status_code,
                    )
                raise RingDeviceSettingsAuthError(
                    "Ring device settings request was rejected",
                    reason="auth_rejected",
                    status_code=response.status_code,
                )
            self._raise_for_status(response, allow_status=allow_status)
            return response
        raise RingDeviceSettingsAuthError(
            "Ring device settings request was rejected", reason="auth_rejected"
        )

    @staticmethod
    def _json_payload(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise RingDeviceSettingsResponseError(
                "Ring device settings response was not JSON", reason="non_json"
            ) from exc

    def _json_dict(self, response: httpx.Response) -> dict[str, Any]:
        payload = self._json_payload(response)
        if not isinstance(payload, dict):
            raise RingDeviceSettingsResponseError(
                "Ring device settings response had an unexpected shape",
                reason="invalid_shape",
            )
        return payload

    # ------------------------------------------------------------------
    # Port methods
    # ------------------------------------------------------------------
    async def get_device(self, device_id: str) -> DeviceInfo:
        """Read the typed device record, falling back to the legacy endpoint."""
        seed = await self._resolve_device(device_id)
        api_id = str(seed["device_api_id"])
        escaped = quote(api_id, safe="")
        response = await self._request(
            "GET", DEVICE_PATH.format(device_api_id=escaped), allow_status=frozenset({404, 405})
        )
        if response.status_code in (404, 405):
            response = await self._request("GET", LEGACY_DEVICE_PATH.format(device_api_id=escaped))
        payload = self._json_dict(response)

        fields: dict[str, str | None] = {}
        for name in _TYPED_DEVICE_FIELDS:
            value = payload.get(name, _MISSING)
            if value is _MISSING or value is None:
                value = seed.get(name)
            fields[name] = None if value is None else str(value)

        metadata = self._metadata_from(payload)
        for key, value in dict(seed.get("metadata") or {}).items():
            metadata.setdefault(str(key), value)

        return DeviceInfo(device_api_id=api_id, metadata=metadata, **fields)

    async def get_health(self, device_id: str, *, device: DeviceInfo | None = None) -> DeviceHealth:
        """Derive reachability; a supplied device avoids a second HTTP read."""
        info = device if device is not None else await self.get_device(device_id)
        status = info.connection_status
        return DeviceHealth(
            device_api_id=info.device_api_id,
            reachable=(status or "").lower() == "online",
            connection_status=status,
            metadata=dict(info.metadata),
        )

    async def get_motion_profile(self, device_id: str) -> MotionProfile:
        """Read the motion-sensitivity profile; 404/405 degrades to unsupported."""
        seed = await self._resolve_device(device_id)
        api_id = str(seed["device_api_id"])
        response = await self._request(
            "GET",
            MOTION_PROFILE_PATH.format(device_api_id=quote(api_id, safe="")),
            allow_status=frozenset({404, 405}),
        )
        if response.status_code in (404, 405):
            return MotionProfile(device_api_id=api_id, supported=False, reason="unsupported")
        payload = self._json_dict(response)
        raw_profile = payload.get("motion_sensitivity_profile", _MISSING)
        if raw_profile is _MISSING:
            redacted = self._redact_value(payload)
            profile = redacted if isinstance(redacted, dict) else {}
            metadata: dict[str, Any] = {}
        else:
            redacted = self._redact_value(raw_profile)
            profile = redacted if isinstance(redacted, dict) else {}
            metadata = self._metadata_from(
                payload, exclude=frozenset({"motion_sensitivity_profile"})
            )
        return MotionProfile(
            device_api_id=api_id,
            supported=True,
            profile=profile,
            metadata=metadata,
        )

    async def set_motion_profile(
        self, device_id: str, profile: dict[str, Any]
    ) -> MotionProfileWriteResult:
        """Write the motion-sensitivity profile over the documented PUT path."""
        seed = await self._resolve_device(device_id)
        api_id = str(seed["device_api_id"])
        body = {MOTION_PROFILE_WRITE_BODY_KEY: dict(profile)}
        response = await self._request(
            "PUT",
            MOTION_PROFILE_WRITE_PATH.format(device_api_id=quote(api_id, safe="")),
            json_body=body,
        )
        raw: dict[str, Any] = {}
        if response.content:
            try:
                parsed = response.json()
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                redacted = self._redact_value(parsed)
                raw = redacted if isinstance(redacted, dict) else {}
        return MotionProfileWriteResult(
            device_api_id=api_id,
            supported=True,
            profile=dict(profile),
            raw=raw,
        )

    async def list_event_types(self, device_id: str) -> DeviceEventTypes:
        """Read event types; 404/405 degrades to unsupported."""
        seed = await self._resolve_device(device_id)
        api_id = str(seed["device_api_id"])
        response = await self._request(
            "GET",
            EVENT_TYPES_PATH.format(device_api_id=quote(api_id, safe="")),
            allow_status=frozenset({404, 405}),
        )
        if response.status_code in (404, 405):
            return DeviceEventTypes(device_api_id=api_id, supported=False, reason="unsupported")
        payload = self._json_payload(response)
        if isinstance(payload, list):
            event_types = [str(item) for item in payload]
            metadata: dict[str, Any] = {}
        elif isinstance(payload, dict) and isinstance(payload.get("event_types"), list):
            event_types = [str(item) for item in payload["event_types"]]
            metadata = self._metadata_from(payload, exclude=frozenset({"event_types"}))
        else:
            raise RingDeviceSettingsResponseError(
                "Ring device settings response had an unexpected shape",
                reason="invalid_shape",
            )
        return DeviceEventTypes(
            device_api_id=api_id,
            supported=True,
            event_types=event_types,
            metadata=metadata,
        )
