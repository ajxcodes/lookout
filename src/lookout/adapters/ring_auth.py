"""Ring OAuth wire adapter, token models, and signaling headers.

This module is the offline-testable half of the Ring authentication spike.  It
speaks Ring's primary OAuth token endpoint, the scoped PKCE authorization-code
flow, and the v2 two-factor verification endpoints through an injected
``httpx.AsyncClient``.  Every call is a single attempt: no automatic retry,
redirect following, or token synthesis happens here.

Secret material (access tokens, refresh tokens, passwords, OTPs, PKCE
verifiers, authorization codes) is excluded from ``repr`` output.  Failures are
mapped to fixed, safe messages; raw response bodies and descriptions are never
retained or logged.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from lookout.adapters.ring_native import RingAuthError, decode_ring_token, encode_ring_token
from lookout.config.schema import RingConfig

RING_CLIENT_ID = "ring_official_android"
DEFAULT_USER_AGENT = "android:com.ringapp"
SIGNALING_API_VERSION = "4.1"

_ALLOWED_TSV_STATES = frozenset({"pending", "required", "verification_required"})
_VERIFY_ENDPOINTS = frozenset({"/oauth/v2/verify", "/oauth/v2/verify_otp", "/2fa/verify_code"})


@dataclass(frozen=True)
class RingOAuthTokens:
    """A validated Ring OAuth token response.

    Access and refresh tokens are never rendered by ``repr``.
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    token_type: str = "Bearer"
    expires_in: int | None = None
    created_at: datetime | None = None
    scope: str | None = None


class RingOAuthError(RingAuthError):
    """A safe, fixed-message Ring OAuth failure.

    ``kind`` is one of ``two_factor_required``, ``invalid_two_factor_code``,
    ``invalid_grant``, ``access_denied``, ``rate_limited``,
    ``request_rejected``, ``upstream_error``, ``network_error`` or
    ``invalid_response``.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class RingTwoFactorRequired(RingOAuthError):
    """Ring is asking for a verification code before it will issue tokens."""

    def __init__(self, *, status_code: int = 412, tsv_state: str | None = None) -> None:
        super().__init__(
            "Ring requires two-factor verification",
            kind="two_factor_required",
            status_code=status_code,
        )
        self.tsv_state = tsv_state


@dataclass(frozen=True)
class PkcePair:
    """An RFC 7636 verifier/challenge pair; the verifier is hidden from repr."""

    verifier: str = field(repr=False)
    challenge: str
    method: str = "S256"


@dataclass(frozen=True)
class RingAuthorization:
    """Metadata from the scoped authorize step.

    ``location`` may carry an authorization code, so it is hidden from repr
    along with the PKCE verifier.
    """

    status_code: int
    location: str | None = field(default=None, repr=False)
    verifier: str = field(default="", repr=False)


@dataclass(frozen=True)
class RingSignalingHeaders:
    """The observed signaling header set for one OAuth bearer token."""

    access_token: str = field(repr=False)
    auth_type: str
    client_id: str
    correlation_id: str
    user_agent: str

    @classmethod
    def from_bearer_token(
        cls,
        access_token: str,
        *,
        auth_type: str,
        client_id: str,
        correlation_id: str | None = None,
        user_agent: str | None = None,
    ) -> RingSignalingHeaders:
        """Build the header value object, rejecting empty or injected values."""
        return cls(
            access_token=_header_value("access token", access_token),
            auth_type=_header_value("auth type", auth_type),
            client_id=_header_value("client id", client_id),
            correlation_id=_header_value(
                "correlation id",
                correlation_id,
                default=str(uuid.uuid4()),
            ),
            user_agent=_header_value(
                "user agent",
                user_agent,
                default=DEFAULT_USER_AGENT,
            ),
        )

    def as_dict(self) -> dict[str, str]:
        """Return a fresh mapping of exactly the six observed headers."""
        return {
            "Authorization": f"Bearer {self.access_token}",
            "X-Sig-API-Version": SIGNALING_API_VERSION,
            "X-Sig-Auth-Type": self.auth_type,
            "X-Sig-Client-ID": self.client_id,
            "X-App-Correlation-ID": self.correlation_id,
            "User-Agent": self.user_agent,
        }


def _header_value(name: str, value: str | None, *, default: str | None = None) -> str:
    candidate = default if value is None else value
    if not isinstance(candidate, str) or not candidate.strip():
        raise ValueError(f"Ring {name} must be a non-empty string")
    if "\r" in candidate or "\n" in candidate:
        raise ValueError(f"Ring {name} must not contain CR or LF characters")
    return candidate


def create_pkce_pair(*, verifier: str | None = None) -> PkcePair:
    """Create an RFC 7636 ``S256`` verifier/challenge pair.

    The generated verifier is a 43-character URL-safe string from
    ``secrets.token_urlsafe(32)``.  A caller-supplied verifier is accepted so
    the RFC 7636 test vector can be reproduced.
    """
    selected = verifier or secrets.token_urlsafe(32)
    digest = hashlib.sha256(selected.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return PkcePair(verifier=selected, challenge=challenge, method="S256")


def merge_ring_token(existing_raw: str | None, issued_raw: str) -> str:
    """Merge an issued ``{rt,hid}`` envelope into the existing outer token.

    Every existing field, including ``pnc`` and any unknown keys, is copied
    through unchanged.  ``rt`` is always replaced by the issued value.  ``hid``
    is replaced only when the issued envelope supplies a truthy one; otherwise
    the prior ``hid`` (if any) survives and no empty ``hid`` is written.
    """
    if not issued_raw:
        raise RingAuthError("Ring issuer did not return a token")
    try:
        issued = decode_ring_token(issued_raw)
    except RingAuthError:
        issued = {}
    try:
        existing = decode_ring_token(existing_raw) if existing_raw else {}
    except RingAuthError:
        existing = {}

    merged = dict(existing)
    issued_refresh = issued.get("rt")
    if isinstance(issued_refresh, str) and issued_refresh:
        merged["rt"] = issued_refresh
    else:
        merged["rt"] = issued_raw
    hardware_id = issued.get("hid")
    if isinstance(hardware_id, str) and hardware_id:
        merged["hid"] = hardware_id
    return encode_ring_token(merged)


class RingAuthClient:
    """Single-attempt Ring OAuth client built on ``httpx.AsyncClient``."""

    def __init__(
        self,
        config: RingConfig | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        user_agent: str | None = None,
        timeout: float | None = None,
    ) -> None:
        settings = config or RingConfig()
        self._base_url = settings.oauth_url.rstrip("/")
        self._timeout = float(timeout if timeout is not None else settings.timeout_seconds)
        self._user_agent = user_agent or settings.api_user_agent or DEFAULT_USER_AGENT
        self._client = client
        self._owns_client = False

    # ------------------------------------------------------------------
    # Primary grants
    # ------------------------------------------------------------------
    async def password_grant(
        self,
        email: str,
        password: str,
        *,
        code: str | None = None,
        hardware_id: str | None = None,
        user_agent: str | None = None,
        scope: str = "client",
    ) -> RingOAuthTokens:
        """Exchange email/password (and an optional OTP) for OAuth tokens."""
        payload: dict[str, Any] = {
            "client_id": RING_CLIENT_ID,
            "grant_type": "PASSWORD",
            "username": email,
            "password": password,
            "scope": scope,
        }
        headers: dict[str, str] = {
            "user-agent": user_agent or self._user_agent,
            "2fa-support": "true",
        }
        if hardware_id:
            headers["hardware_id"] = hardware_id
        if code:
            headers["2fa-code"] = code

        response = await self._post_json("/oauth/token", payload, headers)
        self._raise_for_status(response, code_supplied=bool(code))
        return self._parse_tokens(response, requested_scope=scope, require_refresh=True)

    async def refresh(
        self,
        refresh_token: str,
        *,
        scope: str = "client",
        hardware_id: str | None = None,
        user_agent: str | None = None,
    ) -> RingOAuthTokens:
        """Refresh an inner ``rt`` value; one attempt, no automatic retry."""
        payload: dict[str, Any] = {
            "client_id": RING_CLIENT_ID,
            "grant_type": "REFRESH_TOKEN",
            "refresh_token": refresh_token,
            "scope": scope,
        }
        headers: dict[str, str] = {"user-agent": user_agent or self._user_agent}
        if hardware_id:
            headers["hardware_id"] = hardware_id

        response = await self._post_json("/oauth/token", payload, headers)
        self._raise_for_status(response, code_supplied=False)
        return self._parse_tokens(response, requested_scope=scope, require_refresh=False)

    # ------------------------------------------------------------------
    # Scoped PKCE flow
    # ------------------------------------------------------------------
    async def authorize(
        self,
        scope: str,
        *,
        redirect_uri: str | None = None,
        verifier: str | None = None,
        state: str | None = None,
        hardware_id: str | None = None,
        user_agent: str | None = None,
    ) -> RingAuthorization:
        """Request an authorization code without following the redirect."""
        pair = create_pkce_pair(verifier=verifier)
        params: dict[str, str] = {
            "client_id": RING_CLIENT_ID,
            "response_type": "code",
            "scope": scope,
            "code_challenge": pair.challenge,
            "code_challenge_method": pair.method,
        }
        if redirect_uri:
            params["redirect_uri"] = redirect_uri
        if state:
            params["state"] = state
        headers: dict[str, str] = {
            "accept": "application/json",
            "user-agent": user_agent or self._user_agent,
        }
        if hardware_id:
            headers["hardware_id"] = hardware_id

        try:
            response = await self._http().get(
                self._url("/oauth/v2/authorize"),
                params=params,
                headers=headers,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise _network_error() from None

        if response.status_code >= 400:
            raise self._error_for(response, code_supplied=False)
        return RingAuthorization(
            status_code=response.status_code,
            location=response.headers.get("location"),
            verifier=pair.verifier,
        )

    async def exchange_scoped_code(
        self,
        code: str,
        verifier: str,
        *,
        scope: str,
        redirect_uri: str | None = None,
        hardware_id: str | None = None,
        user_agent: str | None = None,
    ) -> RingOAuthTokens:
        """Exchange an authorization code and PKCE verifier for scoped tokens."""
        payload: dict[str, Any] = {
            "client_id": RING_CLIENT_ID,
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "scope": scope,
        }
        if redirect_uri:
            payload["redirect_uri"] = redirect_uri
        headers: dict[str, str] = {"user-agent": user_agent or self._user_agent}
        if hardware_id:
            headers["hardware_id"] = hardware_id

        response = await self._post_json("/oauth/token", payload, headers)
        self._raise_for_status(response, code_supplied=True)
        return self._parse_tokens(response, requested_scope=scope, require_refresh=False)

    # ------------------------------------------------------------------
    # v2 two-factor verification
    # ------------------------------------------------------------------
    async def verify_two_factor(
        self,
        code: str,
        payload: dict[str, Any],
        *,
        endpoint: str = "/oauth/v2/verify",
        mfa_support_version: str,
        totp_version: str,
        hardware_id: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Forward a caller-supplied verification payload and observed headers."""
        if endpoint not in _VERIFY_ENDPOINTS:
            raise ValueError("Unsupported Ring two-factor verification endpoint")
        headers: dict[str, str] = {
            "user-agent": user_agent or self._user_agent,
            "2fa-code": code,
            "2fa-support": "true",
            "mfa-support-version": mfa_support_version,
            "totp-version": totp_version,
        }
        if hardware_id:
            headers["hardware_id"] = hardware_id

        response = await self._post_json(endpoint, payload, headers)
        self._raise_for_status(response, code_supplied=True)
        if response.status_code == 204 or not response.content:
            return {}
        try:
            body = response.json()
        except ValueError:
            raise _invalid_response() from None
        if not isinstance(body, dict):
            raise _invalid_response()
        return body

    # ------------------------------------------------------------------
    # Lifecycle / request plumbing
    # ------------------------------------------------------------------
    async def aclose(self) -> None:
        """Close the HTTP client this instance created (never an injected one)."""
        client, self._client = self._client, None
        owned, self._owns_client = self._owns_client, False
        if client is not None and owned:
            await client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
            self._owns_client = True
        return self._client

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    async def _post_json(
        self, path: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        request_headers = {
            "accept": "application/json",
            "content-type": "application/json",
            **headers,
        }
        try:
            return await self._http().post(
                self._url(path),
                json=payload,
                headers=request_headers,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise _network_error() from None

    def _raise_for_status(self, response: httpx.Response, *, code_supplied: bool) -> None:
        if not 200 <= response.status_code < 300:
            raise self._error_for(response, code_supplied=code_supplied)

    def _parse_tokens(
        self,
        response: httpx.Response,
        *,
        requested_scope: str,
        require_refresh: bool,
    ) -> RingOAuthTokens:
        try:
            body = response.json()
        except ValueError:
            raise _invalid_response() from None
        if not isinstance(body, dict):
            raise _invalid_response()

        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise _invalid_response()

        token_type = body.get("token_type", "Bearer")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise _invalid_response()

        refresh_token = body.get("refresh_token")
        if refresh_token is not None and (not isinstance(refresh_token, str) or not refresh_token):
            raise _invalid_response()
        if require_refresh and not refresh_token:
            raise _invalid_response()

        expires_in = _parse_expiry(body.get("expires_in"))
        created_at = _parse_created_at(body.get("created_at"))
        scope = body.get("scope")
        if scope is not None and not isinstance(scope, str):
            raise _invalid_response()

        return RingOAuthTokens(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="Bearer",
            expires_in=expires_in,
            created_at=created_at,
            scope=scope if scope is not None else requested_scope,
        )

    def _error_for(self, response: httpx.Response, *, code_supplied: bool) -> RingOAuthError:
        status = response.status_code
        body = _json_object(response)
        error_value = body.get("error")
        error_text = error_value.lower() if isinstance(error_value, str) else ""
        tsv_state = _allowed_tsv_state(body)
        verification_error = tsv_state is not None or "verification" in error_text

        if status == 412 or (status == 400 and verification_error):
            if status == 400 and code_supplied:
                return RingOAuthError(
                    "Ring rejected the two-factor code",
                    kind="invalid_two_factor_code",
                    status_code=status,
                )
            return RingTwoFactorRequired(status_code=status, tsv_state=tsv_state)
        if status in (400, 401):
            return RingOAuthError(
                "Ring rejected the credentials",
                kind="invalid_grant",
                status_code=status,
            )
        if status == 403:
            return RingOAuthError(
                "Ring denied access",
                kind="access_denied",
                status_code=status,
            )
        if status == 429:
            return RingOAuthError(
                "Ring rate-limited the request",
                kind="rate_limited",
                status_code=status,
                retry_after_seconds=_retry_after_seconds(response, body),
            )
        if 400 <= status < 500:
            return RingOAuthError(
                "Ring rejected the request",
                kind="request_rejected",
                status_code=status,
            )
        if status >= 500:
            return RingOAuthError(
                "Ring upstream request failed",
                kind="upstream_error",
                status_code=status,
            )
        return RingOAuthError(
            "Ring returned an unexpected response",
            kind="invalid_response",
            status_code=status,
        )


def _invalid_response() -> RingOAuthError:
    return RingOAuthError("Ring returned an invalid token response", kind="invalid_response")


def _network_error() -> RingOAuthError:
    return RingOAuthError("Ring OAuth request failed", kind="network_error")


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _allowed_tsv_state(body: dict[str, Any]) -> str | None:
    value = body.get("tsv_state")
    if isinstance(value, str) and value in _ALLOWED_TSV_STATES:
        return value
    return None


def _retry_after_seconds(response: httpx.Response, body: dict[str, Any]) -> float | None:
    raw: Any = response.headers.get("retry-after")
    if raw is None:
        raw = body.get("retry_after")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return max(float(raw), 0.0)
    if isinstance(raw, str):
        try:
            return max(float(raw.strip()), 0.0)
        except ValueError:
            return None
    return None


def _parse_expiry(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _invalid_response()
    if isinstance(value, int):
        if value < 0:
            raise _invalid_response()
        return value
    if isinstance(value, float):
        if not value.is_integer() or value < 0:
            raise _invalid_response()
        return int(value)
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            raise _invalid_response() from None
        if parsed < 0:
            raise _invalid_response()
        return parsed
    raise _invalid_response()


def _parse_created_at(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str):
        stripped = value.strip()
        try:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            try:
                return datetime.fromtimestamp(float(stripped), tz=UTC)
            except (ValueError, OSError, OverflowError):
                return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None
