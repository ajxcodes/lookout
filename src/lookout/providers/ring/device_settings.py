"""Ring device-settings provider glue: bearer refresh and adapter construction.

The provider layer is the only place that combines the issue #74 OAuth client
with the native adapter: ``RingBearerRefresher`` turns the stored
``{rt,hid,pnc}`` token envelope into an access token through
``RingAuthClient.refresh`` while preserving ``pnc`` and unknown envelope keys,
and ``build_ring_device_settings_adapter`` injects the native token/discovery
callables. No sibling adapter is imported by the HTTP adapter itself.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from lookout.adapters.ring_auth import RingAuthClient, RingOAuthError, merge_ring_token
from lookout.adapters.ring_device_settings import RingDeviceSettingsAdapter
from lookout.adapters.ring_native import RingAuthError, decode_ring_token

if TYPE_CHECKING:
    from lookout.config.schema import RingConfig

_DEFAULT_USER_AGENT = "android:com.ringapp"


@runtime_checkable
class RingDeviceSource(Protocol):
    """Minimal native surface the settings adapter needs."""

    def access_token(self) -> str | None: ...

    async def discover_devices(self) -> list[dict[str, Any]]: ...


class RingBearerRefresher:
    """Single-flight Ring bearer refresh built on the auth spike's client."""

    def __init__(
        self,
        config: RingConfig,
        *,
        auth_client: Any | None = None,
        hardware_id: str | None = None,
    ) -> None:
        self._config = config
        self._auth_client = auth_client or RingAuthClient(config)
        self._hardware_id = hardware_id
        self._lock = asyncio.Lock()

    def _current_token(self) -> str | None:
        return getattr(self._config, "refresh_token", None) or getattr(
            self._config, "auth_token", None
        )

    async def __call__(self) -> str | None:
        """Return a fresh access token, or ``None`` on any safe failure."""
        async with self._lock:
            raw = self._current_token()
            try:
                inner = decode_ring_token(raw or "")
            except RingAuthError:
                return None
            hardware_id = inner.get("hid") or self._hardware_id
            try:
                tokens = await self._auth_client.refresh(inner["rt"], hardware_id=hardware_id)
            except RingOAuthError:
                return None
            access_token = getattr(tokens, "access_token", None)
            if not access_token:
                return None
            issued = getattr(tokens, "refresh_token", None) or inner["rt"]
            # The access token is still usable if the merge fails; the on-disk
            # write stays issue #64's responsibility.
            with contextlib.suppress(RingAuthError):
                self._config.refresh_token = merge_ring_token(raw, str(issued))
            return str(access_token)


def build_ring_device_settings_adapter(
    config: RingConfig,
    *,
    native: RingDeviceSource,
    client: Any | None = None,
) -> RingDeviceSettingsAdapter:
    """Build the typed settings adapter around the native Ring source."""
    hardware_id: str | None = None
    raw = getattr(config, "refresh_token", None) or getattr(config, "auth_token", None)
    try:
        inner = decode_ring_token(raw or "")
    except RingAuthError:
        inner = {}
    hardware_id = inner.get("hid")

    refresher = RingBearerRefresher(config, hardware_id=hardware_id)
    return RingDeviceSettingsAdapter(
        base_url=config.api_url,
        token_provider=native.access_token,
        token_refresher=refresher,
        devices_provider=native.discover_devices,
        client=client,
        timeout=config.timeout_seconds,
        user_agent=config.api_user_agent or _DEFAULT_USER_AGENT,
        hardware_id=hardware_id,
        client_api_version=config.api_version,
    )
