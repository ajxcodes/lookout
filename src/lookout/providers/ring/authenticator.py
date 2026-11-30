"""Real Ring token issuance via the bundled, non-interactive Node helper.

``RingAuthCliIssuer`` delegates the OAuth/2FA exchange to a small ESM helper
built on ``ring-client-api``.  It is the programmatic equivalent of
``ring-auth-cli`` (the exact same ``RingRestClient`` auth flow the interactive
CLI wraps internally) but uses no PTY, prints no prompts, and scrapes no output.
Credentials reach the helper only through a tightly scoped environment (the
three Ring values plus a minimal ``PATH``); no email, password, code, or token
is ever logged or written to a file.
"""

from __future__ import annotations

import asyncio
import subprocess
import threading
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from lookout.adapters.ring_auth import DEFAULT_USER_AGENT, RingAuthClient, RingOAuthTokens
from lookout.adapters.ring_native import RingAuthError, decode_ring_token, encode_ring_token

# Kept as a compatibility alias: the runtime image still provisions the CLI and
# external checks pin this path.  Issuance itself now uses the helper below.
DEFAULT_CLI_PATH = "/app/node_modules/.bin/ring-auth-cli"
DEFAULT_HELPER_PATH = "/app/src/lookout/adapters/ring_auth_helper.mjs"
DEFAULT_NODE_PATH = "/usr/local/bin/node"

_DEFAULT_CWD = "/app"
_HELPER_PATH_ENV = "/usr/local/bin:/usr/bin:/bin"
_EMAIL_ENV = "LOOKOUT_RING_EMAIL"
_PASSWORD_ENV = "LOOKOUT_RING_PASSWORD"
_CODE_ENV = "LOOKOUT_RING_2FA_CODE"
_MIN_TOKEN_LENGTH = 16
_MAX_TOKEN_LENGTH = 8192


def _auth_error(message: str) -> RuntimeError:
    """Build a Ring auth error for the issuer boundary."""
    return RingAuthError(message)


@runtime_checkable
class RingTokenIssuer(Protocol):
    """Injectable boundary for issuing a real RINGTOKEN."""

    def begin_login(self, email: str, password: str) -> str: ...
    def complete(self, session_id: str, code: str) -> str: ...
    def dispose(self, session_id: str) -> None: ...


@dataclass
class _HelperSession:
    email: str
    password: str


class RingAuthCliIssuer:
    """Issue a real RINGTOKEN by running the bundled Node auth helper."""

    def __init__(
        self,
        helper_path: str = DEFAULT_HELPER_PATH,
        *,
        node_path: str = DEFAULT_NODE_PATH,
        timeout: float = 120.0,
        cwd: str = _DEFAULT_CWD,
    ) -> None:
        self.helper_path = helper_path
        self.node_path = node_path
        self.timeout = float(timeout)
        self.cwd = cwd
        self._sessions: dict[str, _HelperSession] = {}

    def begin_login(self, email: str, password: str) -> str:
        """Validate the helper runtime, then hold credentials only in memory."""
        if not Path(self.helper_path).exists():
            raise _auth_error(
                "Ring auth helper is not available; real Ring login requires the "
                "bundled Node helper in the runtime image."
            )
        if not Path(self.node_path).exists():
            raise _auth_error(
                "Node runtime is not available; real Ring login requires Node 20 "
                "in the runtime image."
            )
        session_id = f"ring_issuer_{uuid.uuid4().hex[:12]}"
        self._sessions[session_id] = _HelperSession(email=email, password=password)
        return session_id

    def complete(self, session_id: str, code: str) -> str:
        """Run the helper for this 2FA code and return the raw RINGTOKEN."""
        session = self._sessions.get(session_id)
        if session is None:
            raise _auth_error("Invalid or expired Ring issuer session")

        try:
            env = {
                _EMAIL_ENV: session.email,
                _PASSWORD_ENV: session.password,
                _CODE_ENV: code,
                "PATH": _HELPER_PATH_ENV,
            }
            result = subprocess.run(  # noqa: S603 - fixed helper/node paths from config
                [self.node_path, self.helper_path],
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=self.cwd,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _auth_error("Ring authentication timed out") from exc
        except OSError as exc:
            raise _auth_error("Unable to start the Ring auth helper") from exc
        finally:
            self.dispose(session_id)

        if result.returncode != 0:
            raise _auth_error("Ring authentication failed")
        token = (result.stdout or "").strip()
        if not self._is_plausible_token(token):
            raise _auth_error("Ring auth helper returned an invalid token")
        return token

    @staticmethod
    def _is_plausible_token(token: str) -> bool:
        """A real wrapped token is a long, single-line, whitespace-free string."""
        return _MIN_TOKEN_LENGTH <= len(token) <= _MAX_TOKEN_LENGTH and not any(
            character.isspace() for character in token
        )

    def dispose(self, session_id: str) -> None:
        """Drop session state (and any held email/password) immediately."""
        self._sessions.pop(session_id, None)


# ring_doorbell derives a stable per-device id from this namespace UUID plus the
# machine node and user agent.  Reusing the same shape keeps one auth entry.
_RING_NAMESPACE_UUID = uuid.UUID("379378b0-f747-4b67-a10f-3b13327e8879")


@dataclass
class _OAuthSession:
    email: str
    password: str = field(repr=False)
    hardware_id: str


def _run_sync(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run an async coroutine from a synchronous issuer boundary.

    ``asyncio.run`` is used when no loop is running.  Inside a running loop
    (an async route or test) the coroutine runs in a short-lived worker thread
    and its result or exception is propagated, so the synchronous driver
    contract never triggers ``asyncio.run() cannot be called from a running
    event loop``.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller thread
            box["error"] = exc

    worker = threading.Thread(target=_runner, daemon=True)
    worker.start()
    worker.join()
    error = box.get("error")
    if error is not None:
        raise error
    return box["result"]


def _derive_hardware_id(user_agent: str) -> str:
    return str(uuid.uuid5(_RING_NAMESPACE_UUID, str(uuid.getnode()) + user_agent))


def _existing_hardware_id(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        inner = decode_ring_token(raw)
    except RingAuthError:
        return None
    value = inner.get("hid")
    if isinstance(value, str) and value:
        return value
    return None


class RingOAuthIssuer:
    """Issue a Ring token envelope through the native async OAuth client.

    This is a Python alternative to ``RingAuthCliIssuer``.  It is not the
    driver default during the spike: callers must inject it explicitly.
    Sessions hold credentials in memory only and are always dropped.
    """

    def __init__(
        self,
        client_factory: Callable[[], RingAuthClient] | None = None,
        *,
        scope: str = "client",
        user_agent: str | None = None,
        hardware_id: str | None = None,
        existing_token: str | None = None,
    ) -> None:
        self._client_factory = client_factory or (lambda: RingAuthClient())
        self._scope = scope
        self._user_agent = user_agent
        self._hardware_id = hardware_id or _existing_hardware_id(existing_token)
        self._sessions: dict[str, _OAuthSession] = {}

    def begin_login(self, email: str, password: str) -> str:
        """Validate input and retain credentials only in an opaque session."""
        if not isinstance(email, str) or not email.strip():
            raise _auth_error("Ring email is required")
        if not isinstance(password, str) or not password:
            raise _auth_error("Ring password is required")
        session_id = f"ring_oauth_issuer_{uuid.uuid4().hex[:12]}"
        hardware_id = self._hardware_id or _derive_hardware_id(
            self._user_agent or DEFAULT_USER_AGENT
        )
        self._sessions[session_id] = _OAuthSession(
            email=email,
            password=password,
            hardware_id=hardware_id,
        )
        return session_id

    def complete(self, session_id: str, code: str) -> str:
        """Run the password grant and return an updated ``{rt,hid}`` envelope."""
        session = self._sessions.get(session_id)
        if session is None:
            raise _auth_error("Invalid or expired Ring issuer session")
        try:
            tokens = _run_sync(self._complete_async(session, code))
        finally:
            self.dispose(session_id)
        if not tokens.refresh_token:
            raise _auth_error("Ring token response did not include a refresh token")
        return encode_ring_token({"rt": tokens.refresh_token, "hid": session.hardware_id})

    async def _complete_async(self, session: _OAuthSession, code: str) -> RingOAuthTokens:
        client = self._client_factory()
        try:
            return await client.password_grant(
                session.email,
                session.password,
                code=code or None,
                hardware_id=session.hardware_id,
                user_agent=self._user_agent,
                scope=self._scope,
            )
        finally:
            await client.aclose()

    def dispose(self, session_id: str) -> None:
        """Drop session state (and any held email/password) immediately."""
        self._sessions.pop(session_id, None)
