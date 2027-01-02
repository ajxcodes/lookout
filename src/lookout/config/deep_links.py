"""Shared deep-link base resolution for ntfy notifications and HA sync entities.

Both consumers (the ntfy dispatcher in the web app and the Home Assistant sync
manager) must agree on a single viewer base so that existing notification links
keep working when entities are published to Home Assistant. Only the base lives
here; each caller appends the viewer query parameters it needs via
:func:`urllib.parse.urlencode`.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

# Relative fallback so generated links are never empty when nothing is configured.
FALLBACK_DEEP_LINK_BASE = "/lookout/viewer"

DEEP_LINK_SOURCE_INGRESS = "ha_ingress"
DEEP_LINK_SOURCE_HOME_ASSISTANT = "home_assistant"
DEEP_LINK_SOURCE_PUBLIC_URL = "public_url"


def normalize_public_url(value: str | None) -> str | None:
    """Return *value* as a trailing-slash-free absolute http(s) base.

    ``None`` and whitespace-only input resolve to ``None``.  Anything else must
    be an absolute ``http://`` or ``https://`` URL with no query string or
    fragment (either would corrupt appended viewer query parameters).
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("public_url must be an absolute http:// or https:// URL")
    if parsed.query or parsed.fragment:
        raise ValueError("public_url must not contain a query string or fragment")
    return text.rstrip("/")


def resolve_deep_link(
    config: Any | None, *, public_url_override: str | None = None
) -> tuple[str | None, str | None]:
    """Resolve the shared viewer deep-link base and its source for *config*.

    Resolution order:

    1. ``config.home_assistant.ingress_url`` when set;
    2. ``<config.home_assistant_url>/lookout/viewer`` when ``home_assistant_url``
       is set (Home Assistant installs);
    3. ``public_url_override`` when supplied, else ``config.public_url`` (plain
       Lookout browser link);
    4. ``(None, None)`` when none of the above are configured.

    Trailing slashes are stripped from the resolved value.  No base resolves to
    ``None`` (never a localhost default).
    """
    ha_cfg = getattr(config, "home_assistant", None) if config is not None else None
    ingress_url = getattr(ha_cfg, "ingress_url", None) if ha_cfg is not None else None
    if ingress_url:
        return str(ingress_url).rstrip("/"), DEEP_LINK_SOURCE_INGRESS

    ha_url = getattr(config, "home_assistant_url", None) if config is not None else None
    if ha_url:
        return (
            f"{str(ha_url).rstrip('/')}/lookout/viewer",
            DEEP_LINK_SOURCE_HOME_ASSISTANT,
        )

    candidate: Any
    if public_url_override is not None:
        candidate = public_url_override
    else:
        candidate = getattr(config, "public_url", None) if config is not None else None
    if candidate:
        return str(candidate).rstrip("/"), DEEP_LINK_SOURCE_PUBLIC_URL

    return None, None


def get_deep_link_base(config: Any | None, *, public_url_override: str | None = None) -> str | None:
    """Resolve the shared viewer deep-link base for *config*.

    See :func:`resolve_deep_link` for the resolution order.
    """
    return resolve_deep_link(config, public_url_override=public_url_override)[0]


def home_assistant_link_base(config: Any | None) -> str | None:
    """Return the Home Assistant Companion App / panel link base, if configured.

    Precedence: ``home_assistant.ingress_url`` then
    ``<home_assistant_url>/lookout/viewer``. A public URL never resolves here.
    """
    ha_cfg = getattr(config, "home_assistant", None) if config is not None else None
    ingress_url = getattr(ha_cfg, "ingress_url", None) if ha_cfg is not None else None
    if ingress_url:
        return str(ingress_url).rstrip("/")
    ha_url = getattr(config, "home_assistant_url", None) if config is not None else None
    if ha_url:
        return f"{str(ha_url).rstrip('/')}/lookout/viewer"
    return None


def public_link_base(config: Any | None, *, public_url_override: str | None = None) -> str | None:
    """Return the public web link base, never a Home Assistant base."""
    if public_url_override is not None:
        candidate: Any = public_url_override
    else:
        candidate = getattr(config, "public_url", None) if config is not None else None
    if candidate:
        text = str(candidate).strip().rstrip("/")
        return text or None
    return None


__all__ = [
    "DEEP_LINK_SOURCE_HOME_ASSISTANT",
    "DEEP_LINK_SOURCE_INGRESS",
    "DEEP_LINK_SOURCE_PUBLIC_URL",
    "FALLBACK_DEEP_LINK_BASE",
    "get_deep_link_base",
    "home_assistant_link_base",
    "normalize_public_url",
    "public_link_base",
    "resolve_deep_link",
]
