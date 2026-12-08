"""Single source of truth for Ring/Wyze authentication flows.

All three route families delegate here.  The service owns:

* skip-when-configured detection (config / env / sidecar) via ``credential_probe``;
* issuance through the provider driver's injected token issuer;
* Ring ``pnc``-preserving token rotation and atomic config writes;
* pre-success health verification with rollback on failure;
* logout (local credential clearing) with camera invariance;
* response sanitisation so no token value ever reaches an API response.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lookout.config.schema import RingConfig, WyzeConfig
from lookout.providers.base import AuthResult
from lookout.providers.config_io import (
    ConfigWriteError,
    atomic_write_config,
    merge_missing_provider_credentials,
    rollback_config,
)
from lookout.providers.credential_probe import DEFAULT_SIDECAR_DIR, credentials_present
from lookout.providers.credential_store import clear_provider_credentials

logger = logging.getLogger(__name__)

_SENSITIVE_KEYS = {
    "auth_token",
    "refresh_token",
    "password",
    "api_key",
    "api_id",
    "key_id",
    "client_secret",
    "access_token",
    "user_id",
}
_SENSITIVE_HINTS = ("token", "secret", "password")


def sanitize_auth_result(result: Any) -> dict[str, Any]:
    """Return a token-free, JSON-serializable auth result."""
    if hasattr(result, "model_dump"):
        data = result.model_dump()
    elif isinstance(result, dict):
        data = dict(result)
    else:
        return {}
    clean: dict[str, Any] = {}
    for key, value in data.items():
        lower = str(key).lower()
        if lower in _SENSITIVE_KEYS or any(hint in lower for hint in _SENSITIVE_HINTS):
            continue
        clean[key] = value
    return clean


def _resolve_driver(provider_id: str, registry: Any | None) -> Any:
    if registry is None:
        raise RuntimeError("No provider registry available for authentication")
    getter = getattr(registry, "get_driver", None) or getattr(registry, "get_provider", None)
    if getter is None:
        raise RuntimeError("Provider registry cannot resolve drivers")
    return getter(provider_id)


def _provider_email(config: Any | None, provider_id: str) -> str | None:
    section = getattr(config, provider_id.lower(), None) if config is not None else None
    return getattr(section, "email", None) if section is not None else None


def _with_stored_developer_keys(
    credentials: Mapping[str, Any], config: Any | None
) -> dict[str, Any]:
    """Return a copy of ``credentials`` with missing Wyze developer keys filled.

    A rotate request may omit the pair that is already stored in ``config.yaml``;
    the driver needs both to build the ``keyid``/``apikey`` login headers.
    """
    enriched = dict(credentials)
    section = getattr(config, "wyze", None) if config is not None else None
    if section is None:
        return enriched
    if not enriched.get("key_id") and not enriched.get("api_id"):
        stored_key_id = getattr(section, "key_id", None)
        if stored_key_id:
            enriched["key_id"] = stored_key_id
    if not enriched.get("api_key"):
        stored_api_key = getattr(section, "api_key", None)
        if stored_api_key:
            enriched["api_key"] = stored_api_key
    return enriched


async def login(
    provider_id: str,
    credentials: dict[str, Any],
    config: Any | None,
    *,
    driver: Any | None = None,
    registry: Any | None = None,
    force: bool = False,
    sidecar_dir: str | Path = DEFAULT_SIDECAR_DIR,
    environ: Mapping[str, str] | None = None,
    request_state: Any | None = None,
    config_path: str | Path | None = None,
    sync_env: bool = True,
) -> AuthResult:
    """Start a login, or skip when valid credentials already exist.

    ``force=True`` (the Rotate action) always invokes the issuer.  A no-2FA
    account returns ``authenticated`` directly, so the tokens are applied and
    health-verified here instead of waiting for ``verify``.
    """
    pid = str(provider_id).lower()
    if not force:
        probe = credentials_present(pid, config, environ, sidecar_dir)
        if probe["present"] and probe["valid"]:
            return AuthResult(
                status="pre_authenticated",
                provider=pid,
                email=_provider_email(config, pid),
                source=probe["source"],
                message="Provider is already authenticated; use Rotate to re-authenticate",
            )

    if pid == "wyze":
        submitted = dict(credentials)
        missing_pair = not (
            submitted.get("key_id") or submitted.get("api_id")
        ) or not submitted.get("api_key")
        if missing_pair and config_path is not None and config is not None:
            try:
                merge_missing_provider_credentials(config, config_path)
            except ConfigWriteError as exc:
                logger.warning("Could not read stored Wyze developer keys: %s", exc)
        credentials = _with_stored_developer_keys(credentials, config)

    active_driver = driver or _resolve_driver(pid, registry)
    result = await asyncio.to_thread(active_driver.authenticate, credentials)
    if not isinstance(result, AuthResult):
        result = AuthResult.model_validate(result)
    if result.status == "authenticated":
        return await _finalize_authenticated(
            pid,
            result,
            config,
            request_state=request_state,
            sidecar_dir=sidecar_dir,
            config_path=config_path,
            environ=environ,
            sync_env=sync_env,
            credential_fields=credentials,
        )
    return result


def _sync_live_config(request_state: Any | None, provider_id: str, section: Any) -> None:
    """Point live native adapters at the same (mutated) config object."""
    if request_state is None:
        return
    adapter = getattr(request_state, f"{provider_id}_native", None)
    if adapter is not None and hasattr(adapter, "config"):
        with contextlib.suppress(Exception):
            adapter.config = section


def _resync_sidecar_env(config: Any, provider_id: str, sidecar_dir: str | Path) -> None:
    """Rewrite a provider sidecar ``.env`` from the current config (best effort).

    Called after a successful apply *and* after a rollback so a failed rotation
    can never leave fresh tokens in the sidecar while ``config.yaml`` holds the
    old ones (AC6/AC5).  Sync failures never block the auth flow.
    """
    try:
        if provider_id == "ring":
            from lookout.providers.ring.sync import sync_ring_environment

            sync_ring_environment(config, Path(sidecar_dir))
        else:
            from lookout.providers.wyze.sync import sync_wyze_environment

            sync_wyze_environment(config, Path(sidecar_dir))
    except Exception as exc:  # noqa: BLE001 - sidecar sync must not block a login
        logger.warning("Sidecar environment sync failed for %s: %s", provider_id, exc)


def apply_credentials(
    provider_id: str,
    config: Any,
    *,
    auth_token: str | None = None,
    refresh_token: str | None = None,
    email: str | None = None,
    request_state: Any | None = None,
    sidecar_dir: str | Path = DEFAULT_SIDECAR_DIR,
    config_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    sync_env: bool = True,
    credential_fields: Mapping[str, Any] | None = None,
) -> Path | None:
    """Apply issued credentials to ``config`` and persist atomically.

    For Ring, the existing token envelope is decoded and its ``pnc`` block is
    preserved while only ``rt``/``hid`` are replaced.  Returns the backup path
    so callers can roll back if post-success verification fails.
    """
    pid = str(provider_id).lower()
    if config_path is not None:
        # Carry on-disk credentials (and Ring ``pnc``) onto the live object
        # before computing the rotation patch.
        merge_missing_provider_credentials(config, config_path)

    patch: dict[str, Any] = {}
    if pid == "ring":
        from lookout.adapters.ring_auth import merge_ring_token
        from lookout.adapters.ring_native import RingAuthError, decode_ring_token

    if pid == "ring":
        section = getattr(config, "ring", None)
        if section is None:
            section = RingConfig()
            config.ring = section
        raw = refresh_token or auth_token
        if not raw:
            raise ValueError("Ring issuer did not return a token")
        existing_raw = str(section.refresh_token or section.auth_token or "")
        if existing_raw:
            try:
                decode_ring_token(existing_raw)
            except RingAuthError as exc:
                logger.warning(
                    "Could not decode existing Ring token envelope; "
                    "starting from empty push-credential state: %s",
                    exc,
                )
        # ``pnc`` (and any other existing fields) are intentionally untouched;
        # the merge helper is shared with the native Python issuer.
        new_raw = merge_ring_token(existing_raw, str(raw))
        patch = {
            "auth_token": new_raw,
            "refresh_token": new_raw,
            "logged_out": False,
            "session_id": None,
            "two_factor_auth_required": False,
        }
        if email:
            patch["email"] = email
    elif pid == "wyze":
        section = getattr(config, "wyze", None)
        if section is None:
            section = WyzeConfig()
            config.wyze = section
        patch = {"logged_out": False}
        if auth_token is not None:
            patch["auth_token"] = auth_token
        if refresh_token is not None:
            patch["refresh_token"] = refresh_token
        if email is not None:
            patch["email"] = email
        submitted = credential_fields or {}
        developer_key_id = submitted.get("key_id") or submitted.get("api_id")
        if developer_key_id:
            patch["key_id"] = developer_key_id
        if submitted.get("api_key"):
            patch["api_key"] = submitted["api_key"]
    else:
        raise ValueError(f"Unsupported authentication provider '{provider_id}'")

    for field, value in patch.items():
        setattr(section, field, value)

    _sync_live_config(request_state, pid, section)

    if sync_env:
        _resync_sidecar_env(config, pid, sidecar_dir)

    if config_path is not None:
        return atomic_write_config(config, config_path, provider_patch={pid: patch})
    return None


async def _verify_healthy(provider_id: str, request_state: Any | None) -> bool:
    """Confirm the native adapter is reachable and the poller is not failing."""
    if request_state is None:
        return True
    adapter = getattr(request_state, f"{provider_id}_native", None)
    if adapter is not None:
        check = getattr(adapter, "test_connection", None)
        if callable(check):
            try:
                result = check()
                if inspect.isawaitable(result):
                    result = await result
                if (
                    isinstance(result, dict)
                    and "reachable" in result
                    and not bool(result.get("reachable"))
                ):
                    return False
            except Exception:  # noqa: BLE001 - a failed probe is an unhealthy state
                return False
    poller = getattr(request_state, "native_event_poller", None)
    if poller is not None:
        health = getattr(poller, "health", None)
        if isinstance(health, dict) and int(health.get("consecutive_failures", 0)) != 0:
            return False
    return True


async def _reset_native_client(adapter: Any | None) -> None:
    """Drop a cached native client so the next probe uses the fresh token."""
    if adapter is None:
        return
    reset = getattr(adapter, "reset_client", None)
    if callable(reset):
        try:
            result = reset()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - reset must not block the login
            logger.warning("Native client reset failed: %s", exc)
        return
    if hasattr(adapter, "_client_instance"):
        with contextlib.suppress(Exception):
            adapter._client_instance = None


def _resolve_native_adapter(request_state: Any | None, provider_id: str) -> Any | None:
    if request_state is None:
        return None
    return getattr(request_state, f"{provider_id}_native", None)


async def _finalize_authenticated(
    provider_id: str,
    result: AuthResult,
    config: Any | None,
    *,
    request_state: Any | None,
    sidecar_dir: str | Path,
    config_path: str | Path | None,
    environ: Mapping[str, str] | None,
    sync_env: bool,
    credential_fields: Mapping[str, Any] | None = None,
) -> AuthResult:
    """Apply a fresh token, reset the native client, and health-verify it.

    The reset happens *after* ``apply_credentials`` so ``test_connection`` never
    exercises the cached client that still holds the previous token.  Any
    failure restores the config snapshot and rolls the on-disk config back.
    """
    pid = str(provider_id).lower()
    if config is None:
        if request_state is None:
            return AuthResult(
                status="error",
                provider=pid,
                message="Authentication succeeded but no configuration is available",
            )
        if config_path is not None and Path(config_path).exists():
            try:
                from lookout.config.loader import load_config

                config = load_config(config_path)
            except Exception as exc:  # noqa: BLE001 - fall back to a bare model
                logger.warning("Could not load existing configuration at %s: %s", config_path, exc)
                config = None
        if config is None:
            from lookout.config.schema import LookoutConfig

            config = LookoutConfig()
        with contextlib.suppress(Exception):
            request_state.config = config

    if config_path is not None:
        try:
            merge_missing_provider_credentials(config, config_path)
        except ConfigWriteError as exc:
            logger.warning("Could not read existing credentials for %s: %s", pid, exc)
            return AuthResult(
                status="error",
                provider=pid,
                message="Existing configuration could not be read; no changes were written",
            )

    section = getattr(config, pid, None)
    snapshot = section.model_dump() if section is not None else None
    backup: Path | None = None
    try:
        backup = apply_credentials(
            pid,
            config,
            auth_token=result.auth_token,
            refresh_token=result.refresh_token,
            email=result.email,
            request_state=request_state,
            sidecar_dir=sidecar_dir,
            config_path=config_path,
            environ=environ,
            sync_env=sync_env,
            credential_fields=credential_fields,
        )
        await _reset_native_client(_resolve_native_adapter(request_state, pid))
        if not await _verify_healthy(pid, request_state):
            raise RuntimeError("post-authentication health verification failed")
    except Exception as exc:  # noqa: BLE001 - always roll back cleanly
        logger.warning("Post-authentication verification failed for %s: %s", pid, exc)
        if section is not None and snapshot is not None:
            for field, value in snapshot.items():
                if hasattr(section, field):
                    setattr(section, field, value)
        if config_path is not None:
            rollback_config(backup, config_path)
        if sync_env:
            # Re-sync the sidecar from the restored config so a failed rotation
            # cannot strand new tokens there while config.yaml holds the old ones.
            _resync_sidecar_env(config, pid, sidecar_dir)
        await _reset_native_client(_resolve_native_adapter(request_state, pid))
        return AuthResult(
            status="error",
            provider=pid,
            message="Authentication could not be verified; changes were rolled back",
        )

    poller = getattr(request_state, "native_event_poller", None)
    if poller is not None and hasattr(poller, "resume"):
        poller.resume(pid)
    return result


async def verify(
    provider_id: str,
    session_id: str,
    code: str,
    config: Any,
    *,
    driver: Any | None = None,
    registry: Any | None = None,
    request_state: Any | None = None,
    sidecar_dir: str | Path = DEFAULT_SIDECAR_DIR,
    config_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    sync_env: bool = True,
) -> AuthResult:
    """Complete issuance, apply credentials and verify before reporting success."""
    pid = str(provider_id).lower()
    active_driver = driver or _resolve_driver(pid, registry)
    credential_fields: dict[str, Any] = {}
    get_session = getattr(active_driver, "get_session", None)
    if callable(get_session):
        with contextlib.suppress(Exception):
            session = get_session(session_id)
            if isinstance(session, dict):
                for field in ("key_id", "api_key"):
                    if session.get(field):
                        credential_fields[field] = session[field]
    result = await asyncio.to_thread(active_driver.verify_2fa, session_id, code)
    if not isinstance(result, AuthResult):
        result = AuthResult.model_validate(result)
    if result.status != "authenticated":
        return result
    return await _finalize_authenticated(
        pid,
        result,
        config,
        request_state=request_state,
        sidecar_dir=sidecar_dir,
        config_path=config_path,
        environ=environ,
        sync_env=sync_env,
        credential_fields=credential_fields or None,
    )


def logout(
    provider_id: str,
    config: Any,
    *,
    driver: Any | None = None,
    registry: Any | None = None,
    request_state: Any | None = None,
    sidecar_dir: str | Path = DEFAULT_SIDECAR_DIR,
    config_path: str | Path | None = None,
) -> AuthResult:
    """Clear a provider's credentials locally (idempotent, camera-safe)."""
    pid = str(provider_id).lower()
    active_driver = driver or _resolve_driver(pid, registry)
    for session_id in list(getattr(active_driver, "_sessions", {})):
        disposer = getattr(active_driver, "dispose_session", None)
        if callable(disposer):
            disposer(session_id)
        else:
            active_driver._sessions.pop(session_id, None)

    try:
        clear_provider_credentials(config, pid, sidecar_dir, config_path)
    except ConfigWriteError as exc:
        logger.warning("Could not persist local credential clear for %s: %s", pid, exc)
        return AuthResult(
            status="error",
            provider=pid,
            message=("Local credentials could not be persisted; configuration was left unchanged"),
        )

    poller = getattr(request_state, "native_event_poller", None)
    if poller is not None and hasattr(poller, "pause"):
        poller.pause(pid)

    return AuthResult(status="logged_out", provider=pid)
