"""Pure helpers for the setup wizard prefill and merge behaviour.

The setup wizard reads a sanitised view of the persisted configuration and
posts an edited payload back.  Secrets never cross the boundary as values, and
a blank secret means "keep whatever is already on disk".  These helpers are
deliberately free of FastAPI and filesystem concerns so they can be unit
tested in isolation.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from lookout.config.schema import SENSITIVE_KEYS, LookoutConfig

# ``SENSITIVE_KEYS`` covers provider/AI/HA/MQTT credentials.  The wizard also
# treats Ring's 2FA challenge session id and any legacy TOTP key as secret.
WIZARD_SECRET_KEYS: frozenset[str] = frozenset(SENSITIVE_KEYS | {"session_id", "totp_key"})


def is_secret_key(key: str) -> bool:
    """Return whether ``key`` names a credential that must not be echoed."""
    return key.lower() in WIZARD_SECRET_KEYS


def is_blank_secret_value(value: Any) -> bool:
    """Return whether ``value`` means "leave the stored secret unchanged".

    ``None``, empty/whitespace strings, masked values (``ab***yz``) and the
    literal ``"masked"`` are all treated as "not supplied".  This mirrors the
    provider credential preservation rule and protects against stale browser
    payloads that round-trip a mask.
    """
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return True
        if "***" in stripped:
            return True
        return stripped.lower() == "masked"
    return False


def _sanitize_node(node: Any, path: str, secrets: dict[str, bool]) -> Any:
    if isinstance(node, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, value in node.items():
            key = str(raw_key)
            child_path = f"{path}.{key}" if path else key
            if is_secret_key(key):
                secrets[child_path] = bool(value)
                sanitized[key] = None
            else:
                sanitized[key] = _sanitize_node(value, child_path, secrets)
        return sanitized
    if isinstance(node, list):
        return [
            _sanitize_node(item, f"{path}.{index}" if path else str(index), secrets)
            for index, item in enumerate(node)
        ]
    return node


def sanitize_config_payload(config: LookoutConfig) -> tuple[dict[str, Any], dict[str, bool]]:
    """Return a secret-free config document plus ``{dotted_path: configured}``."""
    document = config.model_dump(mode="json")
    secrets: dict[str, bool] = {}
    sanitized = _sanitize_node(document, "", secrets)
    return sanitized, secrets


def provider_status(config: LookoutConfig) -> dict[str, dict[str, Any]]:
    """Return non-secret provider account status booleans."""
    return {
        "wyze": {
            "configured": bool(
                config.wyze.auth_token or config.wyze.refresh_token or config.wyze.email
            ),
            "logged_out": bool(config.wyze.logged_out),
        },
        "ring": {
            "configured": bool(config.ring.auth_token or config.ring.refresh_token),
            "logged_out": bool(config.ring.logged_out),
        },
    }


def merge_wizard_payload(
    existing: Mapping[str, Any], submitted: Mapping[str, Any]
) -> dict[str, Any]:
    """Merge a wizard payload into the existing document without dropping data.

    Untouched keys survive because the merge starts from a deep copy of the
    existing document.  Blank secret values are ignored, so posting ``null`` or
    ``""`` never erases a stored credential.  Lists are replaced wholesale, as
    the wizard's camera/catalog forms submit the complete list they own.
    """
    merged: dict[str, Any] = copy.deepcopy(dict(existing))

    for raw_key, value in submitted.items():
        key = str(raw_key)
        if is_secret_key(key):
            if is_blank_secret_value(value):
                continue
            merged[key] = copy.deepcopy(value)
            continue
        if isinstance(value, Mapping):
            base = merged.get(key)
            if not isinstance(base, Mapping):
                base = {}
            merged[key] = merge_wizard_payload(base, value)
            continue
        merged[key] = copy.deepcopy(value)

    return merged
