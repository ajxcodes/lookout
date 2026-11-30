"""Typed async client for the Ring REST snapshot candidate endpoint.

This module is deliberately self-contained: it depends only on ``httpx``,
``pydantic``, ``lookout.config.schema`` and the standard library so that
``ring_native`` can import it without a module cycle. The endpoint path and
response envelope are pinned *candidates*, not confirmed protocol facts. See
``docs/reverse-engineering/ring-snapshot-status.md``.

A snapshot URL is a short-lived credential. This client never logs a URL or a
token, and its dataclasses never render one in ``repr``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from lookout.config.schema import RingConfig

logger = logging.getLogger(__name__)

# A signed snapshot URL is a credential. httpx logs every request at INFO, so
# pin its logger above INFO before any snapshot request can run.
logging.getLogger("httpx").setLevel(logging.WARNING)

SNAPSHOT_NEXT_PATH = "clients_api/next/{device_id}"
DEFAULT_SNAPSHOT_USER_AGENT = "android:com.ringapp"
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_JPEG_MAGIC = b"\xff\xd8"


def _is_jpeg_type(content_type: str | None) -> bool:
    """Return whether a MIME content type is ``image/jpeg`` (parameters tolerated)."""
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().lower() == "image/jpeg"


class RingSnapshotError(RuntimeError):
    """Raised when a Ring snapshot request fails (message is always fixed text)."""


class RingSnapshotAuthError(RingSnapshotError):
    """Raised when the Ring snapshot access token is missing or rejected."""


class RingSnapshotResponseError(RingSnapshotError):
    """Raised when a Ring snapshot response cannot be interpreted."""


class RingSnapshotRef(BaseModel):
    """A snapshot reference returned by ``next/{device_id}``; the URL is never rendered."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    url: str | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices("url", "snapshotUrl", "snapshot_url"),
    )
    snapshot_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("id", "snapshotId", "snapshot_id"),
    )
    content_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("contentType", "content_type", "fileType"),
    )
    expires_in: float | None = Field(
        default=None,
        validation_alias=AliasChoices("expiresIn", "expires_in", "ttl"),
    )


@dataclass(frozen=True)
class RingSnapshotNext:
    """Outcome of ``GET next/{device_id}``: inline bytes, a reference, or a reason."""

    ref: RingSnapshotRef | None = None
    content: bytes | None = None
    content_type: str | None = None
    reason: str | None = None

    @property
    def usable(self) -> bool:
        """Whether the response carries JPEG bytes or a downloadable reference URL."""
        if self.content is not None:
            return self.content.startswith(_JPEG_MAGIC)
        return self.ref is not None and bool(self.ref.url)


@dataclass(frozen=True)
class RingSnapshotProbe:
    """Outcome of validating a signed snapshot URL without exposing it."""

    content: bytes | None = None
    content_type: str | None = None
    reason: str | None = None

    @property
    def usable(self) -> bool:
        """Whether the probe carries validated JPEG bytes."""
        return self.content is not None and self.content.startswith(_JPEG_MAGIC)


def _extract_snapshot_dict(body: Any) -> dict[str, Any] | None:
    """Return a snapshot object from a bare object or a ``snapshot``/``data`` wrapper."""
    if not isinstance(body, dict):
        return None
    for key in ("snapshot", "data"):
        nested = body.get(key)
        if isinstance(nested, dict):
            return nested
    return body


class RingSnapshotClient:
    """Async Ring snapshot client with fixed, redacted error text."""

    def __init__(
        self,
        config: RingConfig | None = None,
        *,
        access_token: str | None = None,
        token_provider: Any | None = None,
        client: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        next_path: str | None = None,
    ) -> None:
        self._config = config or RingConfig()
        self._access_token = access_token
        self._token_provider = token_provider
        self._client = client
        self._owns_client = client is None
        self.base_url = (base_url or self._config.api_url).rstrip("/")
        self.timeout = float(timeout if timeout is not None else self._config.timeout_seconds)
        self.next_path = next_path or SNAPSHOT_NEXT_PATH
        self._user_agent = self._config.api_user_agent or DEFAULT_SNAPSHOT_USER_AGENT

    def __repr__(self) -> str:
        return f"RingSnapshotClient(base_url={self.base_url!r})"

    async def close(self) -> None:
        """Close the owned HTTP client (an injected client is never closed)."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout), follow_redirects=True
            )
            self._owns_client = True
        return self._client

    def _resolve_token(self) -> str | None:
        if self._access_token:
            return self._access_token
        if self._token_provider is None:
            return None
        try:
            token = self._token_provider()
        except Exception:  # noqa: BLE001 - a broken token source is auth failure
            return None
        return str(token) if token else None

    def _request_headers(self) -> dict[str, str]:
        token = self._resolve_token()
        if not token:
            raise RingSnapshotAuthError("Ring snapshot access token is unavailable")
        return {
            "accept": "application/json",
            "authorization": f"Bearer {token}",
            "user-agent": self._user_agent,
        }

    def _media_headers(self) -> dict[str, str]:
        # The signed URL is the only credential presented to the CDN; the Ring
        # bearer token must never accompany a snapshot image request.
        return {"accept": "image/jpeg", "user-agent": self._user_agent}

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        status = response.status_code
        if status in (401, 403):
            raise RingSnapshotAuthError(f"Ring snapshot request was rejected (HTTP {status})")
        if status == 429:
            raise RingSnapshotResponseError(
                f"Ring snapshot request was rate limited (HTTP {status})"
            )
        if status >= 500:
            raise RingSnapshotResponseError(f"Ring snapshot upstream failed (HTTP {status})")
        if status >= 400:
            raise RingSnapshotResponseError(f"Ring snapshot request was rejected (HTTP {status})")

    async def get_next(self, device_id: str) -> RingSnapshotNext:
        """Fetch the snapshot reference (or inline JPEG bytes) for a device."""
        path = self.next_path.format(device_id=quote(str(device_id), safe=""))
        url = f"{self.base_url}/{path}"
        try:
            response = await self._http().get(
                url,
                headers=self._request_headers(),
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise RingSnapshotError("Ring snapshot request failed: network error") from exc
        if response.status_code in (204, 404):
            return RingSnapshotNext(reason="not_found")
        self._raise_for_status(response)
        content_type = response.headers.get("content-type")
        if _is_jpeg_type(content_type):
            content = response.content
            if len(content) > MAX_SNAPSHOT_BYTES:
                return RingSnapshotNext(content_type=content_type, reason="snapshot_too_large")
            if not content.startswith(_JPEG_MAGIC):
                return RingSnapshotNext(content_type=content_type, reason="invalid_jpeg_payload")
            return RingSnapshotNext(content=content, content_type="image/jpeg")
        try:
            payload = response.json()
        except ValueError as exc:
            raise RingSnapshotResponseError("Ring snapshot response was not valid JSON") from exc
        raw = _extract_snapshot_dict(payload)
        if raw is None:
            raise RingSnapshotResponseError("Ring snapshot response had an unexpected shape")
        try:
            ref = RingSnapshotRef.model_validate(raw)
        except ValueError as exc:
            raise RingSnapshotResponseError("Ring snapshot response was malformed") from exc
        return RingSnapshotNext(ref=ref, content_type=ref.content_type or content_type)

    async def fetch_image(self, ref: RingSnapshotRef | str | None) -> RingSnapshotProbe:
        """Validate a signed snapshot URL, returning JPEG bytes only."""
        if isinstance(ref, str):
            url = ref
        elif ref is None:
            url = None
        else:
            url = ref.url
        if not url:
            return RingSnapshotProbe(reason="missing_url")
        try:
            async with self._http().stream(
                "GET",
                url,
                headers=self._media_headers(),
                timeout=self.timeout,
                follow_redirects=True,
            ) as response:
                if response.status_code >= 400:
                    return RingSnapshotProbe(reason="http_error")
                content_type = response.headers.get("content-type")
                if not _is_jpeg_type(content_type):
                    return RingSnapshotProbe(
                        content_type=content_type, reason="unsupported_content_type"
                    )
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_SNAPSHOT_BYTES:
                        return RingSnapshotProbe(
                            content_type=content_type, reason="snapshot_too_large"
                        )
                payload = bytes(content)
                if not payload.startswith(_JPEG_MAGIC):
                    return RingSnapshotProbe(
                        content_type=content_type, reason="invalid_jpeg_payload"
                    )
                return RingSnapshotProbe(content=payload, content_type="image/jpeg")
        except httpx.HTTPError:
            return RingSnapshotProbe(reason="network_error")

    async def capture(self, device_id: str) -> bytes:
        """Return validated JPEG bytes for a device, or raise ``RingSnapshotError``."""
        next_ref = await self.get_next(device_id)
        if next_ref.content is not None:
            return next_ref.content
        probe = await self.fetch_image(next_ref.ref)
        if not probe.usable or probe.content is None:
            reason = probe.reason or next_ref.reason or "not_found"
            raise RingSnapshotError(f"Ring snapshot unavailable: {reason}")
        return probe.content
