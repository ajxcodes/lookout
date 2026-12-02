#!/usr/bin/env python3
"""Operator-only Ring EVM contract probe (development, not packaged).

Issue #126: both EVM endpoints are rejected by Ring live, but the client only
logs the exception *type*, so the failing status code, content type and body
shape cannot be recovered from production logs. This script issues one request
per candidate contract and records a redacted row (status, content type,
content length, redacted ``location``, bounded body *shape*, event count and
verdict) to an owner-only JSONL file outside the repository.

It never records a request or response value: only header/param/body **names**
and the body shape (keys, types, lengths). No token, refresh token, hardware
id, device id or signed URL is printed or written.

Credential sources:

* ``RING_ACCESS_TOKEN`` / ``RING_HARDWARE_ID`` / ``RING_DEVICE_ID`` from the
  environment for a dev account, or
* ``--config <lookout-config.yaml>`` with ``--persist-token <same path>``: the
  configured refresh token is exchanged exactly once and the rotated refresh
  token is written back (atomically, mode ``0600``) **before** any probe
  request runs. ``--config`` refuses to start without ``--persist-token`` so a
  rotation can never be left unhanded-back.

Offline modes (no credentials, no network)::

    uv run python scripts/ring_evm_probe.py --dry-run
    uv run python scripts/ring_evm_probe.py --self-check

Live use (from the repository root)::

    umask 077
    RING_ACCESS_TOKEN=... RING_HARDWARE_ID=... RING_DEVICE_ID=... \
        uv run python scripts/ring_evm_probe.py --group control

Exit codes: ``0`` ok, ``2`` missing environment/arguments, ``3`` a control
request failed (or the run could not start), ``4`` stopped on HTTP 429,
``5`` Ring rejected the credential.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from lookout.adapters.ring_evm import redact_url

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_OUTPUT_DIR = Path.home() / ".local" / "state" / "lookout" / "ring-evm-probe"
DEFAULT_BASE_URL = "https://api.ring.com"
DEFAULT_OAUTH_URL = "https://oauth.ring.com"

_UA_GENERIC = "android:com.ringapp"
_UA_LEGACY = "android:com.ringapp:6.62.0"
_CLIENT_API_VERSION = "11"

_EXIT_OK = 0
_EXIT_MISSING = 2
_EXIT_CONTROL_FAILED = 3
_EXIT_RATE_LIMITED = 4
_EXIT_AUTH_REJECTED = 5

_MAX_DEPTH = 6
_MAX_NODES = 200
_MAX_REQUESTS_CAP = 30

# Response content types are never echoed; only this fixed redaction applies.
_REDACTED = "redacted"

# Body template markers. ``_DEVICE_ID_INT`` distinguishes the integer-id
# candidate from the string-id candidates; the ``{...}`` markers are replaced
# by :func:`_resolve_value` before a request is built.
_DEVICE_ID_INT = object()
_SINCE_ISO = "{since_iso}"
_SINCE_EPOCH_MS = "{since_epoch_ms}"
_DEVICE_ID = "{device_id}"


@dataclass(frozen=True)
class ProbeCandidate:
    """One request contract under measurement."""

    id: str
    group: str
    method: str
    path: str
    body: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    profile: str = "legacy"


@dataclass(frozen=True)
class OAuthTokens:
    """The single OAuth refresh result (never printed or persisted raw)."""

    access_token: str
    refresh_token: str


class ProbeError(RuntimeError):
    """Raised when the probe cannot continue (message is fixed text)."""


class ProbeAuthError(ProbeError):
    """Raised when Ring rejects the credential."""


_REPRO_BODY: dict[str, Any] = {
    "sourceId": _DEVICE_ID,
    "limit": 50,
    "offset": 0,
    "startTime": _SINCE_ISO,
}
_FEED_QUERY: dict[str, Any] = {
    "sourceId": _DEVICE_ID,
    "limit": 50,
    "offset": 0,
    "startTime": _SINCE_ISO,
}

CANDIDATES: tuple[ProbeCandidate, ...] = (
    ProbeCandidate(
        id="control_doorbot_history",
        group="control",
        method="GET",
        path="clients_api/doorbots/{device_id}/history",
        params={"limit": 1},
        profile="legacy_star",
    ),
    ProbeCandidate(
        id="control_ring_devices",
        group="control",
        method="GET",
        path="clients_api/ring_devices",
        profile="legacy_star",
    ),
    ProbeCandidate(
        id="history_repro",
        group="history_headers",
        method="POST",
        path="evm/v3/history/events",
        body=_REPRO_BODY,
        profile="bare",
    ),
    ProbeCandidate(
        id="history_hardware",
        group="history_headers",
        method="POST",
        path="evm/v3/history/events",
        body=_REPRO_BODY,
        profile="hardware",
    ),
    ProbeCandidate(
        id="history_legacy",
        group="history_headers",
        method="POST",
        path="evm/v3/history/events",
        body=_REPRO_BODY,
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_legacy_version",
        group="history_headers",
        method="POST",
        path="evm/v3/history/events",
        body=_REPRO_BODY,
        profile="legacy_version",
    ),
    ProbeCandidate(
        id="history_star_accept",
        group="history_headers",
        method="POST",
        path="evm/v3/history/events",
        body=_REPRO_BODY,
        profile="legacy_star",
    ),
    ProbeCandidate(
        id="history_minimal",
        group="history_shape",
        method="POST",
        path="evm/v3/history/events",
        body={"sourceId": _DEVICE_ID},
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_limit_offset",
        group="history_shape",
        method="POST",
        path="evm/v3/history/events",
        body={"sourceId": _DEVICE_ID, "limit": 50, "offset": 0},
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_epoch_start",
        group="history_shape",
        method="POST",
        path="evm/v3/history/events",
        body={
            "sourceId": _DEVICE_ID,
            "limit": 50,
            "offset": 0,
            "startTime": _SINCE_EPOCH_MS,
        },
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_source_int",
        group="history_shape",
        method="POST",
        path="evm/v3/history/events",
        body={
            "sourceId": _DEVICE_ID_INT,
            "limit": 50,
            "offset": 0,
            "startTime": _SINCE_ISO,
        },
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_doorbot_id",
        group="history_shape",
        method="POST",
        path="evm/v3/history/events",
        body={
            "doorbotId": _DEVICE_ID,
            "limit": 50,
            "offset": 0,
            "startTime": _SINCE_ISO,
        },
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_v2_post",
        group="history_shape",
        method="POST",
        path="evm/v2/history/events",
        body=_REPRO_BODY,
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_v2_events_post",
        group="history_shape",
        method="POST",
        path="evm/v2/events",
        body=_REPRO_BODY,
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_v3_get",
        group="history_shape",
        method="GET",
        path="evm/v3/history/events",
        params=dict(_FEED_QUERY),
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_v3_devices_get",
        group="history_shape",
        method="GET",
        path="evm/v3/history/devices/{device_id}",
        profile="legacy",
    ),
    ProbeCandidate(
        id="history_v2_locations_get",
        group="history_shape",
        method="GET",
        path="evm/v2/history/locations/{device_id}",
        profile="legacy",
    ),
    ProbeCandidate(
        id="feed_repro",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        params=_FEED_QUERY,
        profile="bare",
    ),
    ProbeCandidate(
        id="feed_legacy",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        params=_FEED_QUERY,
        profile="legacy",
    ),
    ProbeCandidate(
        id="feed_legacy_version",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        params=_FEED_QUERY,
        profile="legacy_version",
    ),
    ProbeCandidate(
        id="feed_no_params",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        profile="legacy",
    ),
    ProbeCandidate(
        id="feed_source_only",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        params={"sourceId": _DEVICE_ID},
        profile="legacy",
    ),
    ProbeCandidate(
        id="feed_device_id",
        group="feed",
        method="GET",
        path="evm/v2/activity_feed/events",
        params={"deviceId": _DEVICE_ID},
        profile="legacy",
    ),
    ProbeCandidate(
        id="feed_post",
        group="feed",
        method="POST",
        path="evm/v2/activity_feed/events",
        body=_REPRO_BODY,
        profile="legacy",
    ),
)

_GROUPS = ("control", "history_headers", "history_shape", "feed")
_PROFILES = ("bare", "hardware", "legacy", "legacy_star", "legacy_version")


def _resolve_value(value: Any, *, device_id: str, since: datetime) -> Any:
    """Replace the template markers in a body/param value."""
    if value is _DEVICE_ID_INT:
        try:
            return int(device_id)
        except (TypeError, ValueError):
            return 0
    if isinstance(value, str):
        return (
            value.replace(_SINCE_EPOCH_MS, str(int(since.timestamp() * 1000)))
            .replace(_SINCE_ISO, since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
            .replace(_DEVICE_ID, str(device_id))
        )
    if isinstance(value, dict):
        return {
            key: _resolve_value(item, device_id=device_id, since=since)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve_value(item, device_id=device_id, since=since) for item in value]
    return value


def _headers_for(profile: str, *, access_token: str, hardware_id: str | None) -> dict[str, str]:
    """Build one of the five measured header profiles."""
    if profile not in _PROFILES:
        raise ValueError(f"unknown header profile: {profile}")
    headers = {
        "accept": "application/json",
        "authorization": f"Bearer {access_token}",
        "user-agent": _UA_GENERIC,
    }
    if profile == "bare":
        return headers
    if profile == "hardware":
        if hardware_id:
            headers["hardware_id"] = hardware_id
        return headers
    headers["user-agent"] = _UA_LEGACY
    if hardware_id:
        headers["hardware_id"] = hardware_id
    if profile == "legacy_star":
        headers["accept"] = "*/*"
    if profile == "legacy_version":
        headers["client-api-version"] = _CLIENT_API_VERSION
    return headers


def build_request(
    candidate: ProbeCandidate,
    *,
    access_token: str,
    hardware_id: str | None,
    device_id: str,
    since: datetime,
    base_url: str = DEFAULT_BASE_URL,
) -> httpx.Request:
    """Build (never send) the candidate request."""
    path = candidate.path.replace(_DEVICE_ID, quote(str(device_id), safe=""))
    url = f"{base_url.rstrip('/')}/{path}"
    headers = _headers_for(candidate.profile, access_token=access_token, hardware_id=hardware_id)
    params = (
        _resolve_value(candidate.params, device_id=device_id, since=since)
        if candidate.params is not None
        else None
    )
    body = (
        _resolve_value(candidate.body, device_id=device_id, since=since)
        if candidate.body is not None
        else None
    )
    if candidate.method == "POST":
        if body is not None:
            headers["content-type"] = "application/json"
        return httpx.Request("POST", url, headers=headers, params=params, json=body)
    return httpx.Request(candidate.method, url, headers=headers, params=params)


def redact_body_shape(
    value: Any, *, max_depth: int = _MAX_DEPTH, max_nodes: int = _MAX_NODES
) -> Any:
    """Return keys/types/lengths only, bounded by depth and node count."""
    nodes = 0

    def walk(item: Any, depth: int) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > max_nodes:
            return {"type": "truncated", "node_limit": max_nodes}
        if depth >= max_depth:
            return {"type": type(item).__name__, "depth_limit": max_depth}
        if isinstance(item, dict):
            shape: dict[str, Any] = {"type": "object", "length": len(item), "keys": {}}
            for key, nested in item.items():
                if nodes > max_nodes:
                    shape["truncated"] = True
                    break
                shape["keys"][str(key)] = walk(nested, depth + 1)
            return shape
        if isinstance(item, (list, tuple)):
            items: list[Any] = []
            for nested in item:
                if nodes > max_nodes:
                    break
                items.append(walk(nested, depth + 1))
            return {"type": "array", "length": len(item), "items": items}
        if isinstance(item, str):
            return {"type": "string", "length": len(item)}
        if isinstance(item, bool):
            return {"type": "bool"}
        if isinstance(item, (int, float)):
            return {"type": "number"}
        if item is None:
            return {"type": "null"}
        return {"type": type(item).__name__}

    return walk(value, 0)


def event_count_for(payload: Any) -> int | None:
    """Return the recognised event count, or ``None`` for an unknown shape.

    Ring's measured feed envelope is ``{"events": {"<id>": {...}, ...}}``: an
    ``events`` **mapping keyed by event id**, so the count is the number of dict
    values. A bare list and the ``events``/``items``/``data`` list shapes stay
    supported.
    """
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("events", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
            if isinstance(value, dict):
                return len(value)
    return None


def _verdict_for(
    *,
    status: int | None,
    parsed_ok: bool,
    event_count: int | None,
    error: BaseException | None,
) -> str:
    """Map a measured response to the documented verdict vocabulary."""
    if error is not None:
        return "network_error"
    if status is None:
        return "not_run"
    if 300 <= status < 400:
        return "redirect"
    if status in (401, 403):
        return "auth_rejected"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "upstream_error"
    if status >= 400:
        return "contract_rejected"
    if 200 <= status < 300:
        if not parsed_ok:
            return "non_json"
        if event_count is None:
            return "empty_payload"
        return "accepted" if event_count > 0 else "accepted_empty"
    return "not_run"


def _request_report_row(candidate: ProbeCandidate, request: httpx.Request) -> dict[str, Any]:
    """Names only: never a header, param or body value."""
    body_keys: list[str] = []
    if request.content:
        try:
            body = json.loads(request.content)
        except ValueError:
            body = None
        if isinstance(body, dict):
            body_keys = sorted(str(key) for key in body)
    return {
        "candidate": candidate.id,
        "group": candidate.group,
        "method": candidate.method,
        "path": candidate.path,
        "profile": candidate.profile,
        "header_names": sorted(str(name) for name in request.headers),
        "param_names": sorted(str(name) for name in request.url.params),
        "body_keys": body_keys,
    }


def result_for(
    candidate: ProbeCandidate,
    *,
    request: httpx.Request,
    response: httpx.Response | None = None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    """Build the redacted report row for one candidate attempt."""
    row = _request_report_row(candidate, request)
    status: int | None = None
    content_type: str | None = None
    content_length: int | None = None
    location: str | None = None
    body_shape: Any = None
    parsed_ok = False
    event_count: int | None = None

    if response is not None:
        status = response.status_code
        content_type = response.headers.get("content-type")
        raw_length = response.headers.get("content-length")
        if raw_length is not None and raw_length.isdigit():
            content_length = int(raw_length)
        elif response.content:
            content_length = len(response.content)
        location_header = response.headers.get("location")
        if location_header:
            location = redact_url(location_header)
        if response.content:
            try:
                payload = json.loads(response.content)
            except ValueError:
                body_shape = {"type": "non_json", "length": len(response.content)}
            else:
                parsed_ok = True
                body_shape = redact_body_shape(payload)
                event_count = event_count_for(payload)

    row.update(
        {
            "status": status,
            "content_type": content_type,
            "content_length": content_length,
            "location": location,
            "body_shape": body_shape,
            "event_count": event_count,
            "verdict": _verdict_for(
                status=status,
                parsed_ok=parsed_ok,
                event_count=event_count,
                error=error,
            ),
        }
    )
    return row


def resolve_output_dir(path: Path | str | None = None, *, repo_root: Path | None = None) -> Path:
    """Resolve the report directory and refuse any location inside the repo."""
    root = (repo_root or _REPO_ROOT).resolve()
    target = Path(path).expanduser() if path is not None else _DEFAULT_OUTPUT_DIR
    resolved = target.resolve()
    if resolved == root or root in resolved.parents:
        raise ValueError("probe output directory must stay outside the repository")
    created = not resolved.exists()
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created:
        os.chmod(resolved, 0o700)
    return resolved


def write_report(directory: Path, rows: Sequence[dict[str, Any]]) -> Path:
    """Write one JSON object per line to an owner-only file (0600 / 0700 dir)."""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"probe-{stamp}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(dict(row), sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    os.chmod(path, 0o600)
    return path


def load_config_token(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a lookout config and decode its ``ring.refresh_token`` envelope."""
    from lookout.adapters.ring_native import decode_ring_token

    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise ValueError("config is not a mapping")
    ring = document.get("ring")
    if not isinstance(ring, dict) or not ring.get("refresh_token"):
        raise ValueError("config has no ring.refresh_token")
    inner = decode_ring_token(str(ring["refresh_token"]))
    return document, inner


def _atomic_write(path: Path, text: str) -> None:
    """Replace ``path`` atomically with an owner-only regular file."""
    directory = path.parent if str(path.parent) else Path(".")
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=".ring-token-", text=True)
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.chmod(path, 0o600)


def persist_rotated_token(
    path: Path,
    inner: dict[str, Any],
    refresh_token: str,
    *,
    document: dict[str, Any] | None = None,
) -> None:
    """Atomically hand the rotated refresh token back to ``path``.

    Only ``ring.refresh_token`` changes. A one-line textual replacement keeps
    the operator's comments and layout; a multi-match config falls back to a
    validated YAML rewrite.
    """
    from lookout.adapters.ring_native import encode_ring_token

    if not refresh_token:
        raise ValueError("rotated refresh token is empty")
    updated = dict(inner)
    updated["rt"] = refresh_token
    encoded = encode_ring_token(updated)
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(r"(?m)^(\s*refresh_token\s*:\s*)(.*)$")
    if len(pattern.findall(text)) == 1:
        text = pattern.sub(lambda match: f"{match.group(1)}{encoded}", text, count=1)
    else:
        if document is None:
            document = yaml.safe_load(text) or {}
        ring = document.get("ring") if isinstance(document, dict) else None
        if not isinstance(ring, dict):
            raise ValueError("config has no ring section")
        ring["refresh_token"] = encoded
        text = yaml.safe_dump(document, sort_keys=False)
    parsed = yaml.safe_load(text) or {}
    ring = parsed.get("ring") if isinstance(parsed, dict) else None
    if not isinstance(ring, dict) or ring.get("refresh_token") != encoded:
        raise ValueError("rotated token hand-back did not validate")
    _atomic_write(path, text)


async def _exchange_refresh_token(
    inner: dict[str, Any], *, oauth_url: str, timeout: float
) -> OAuthTokens:
    """Perform exactly one Ring OAuth refresh (never prints the response)."""
    refresh_token = inner.get("rt")
    if not refresh_token:
        raise ProbeAuthError("configured refresh token is empty")
    headers = {
        "accept": "application/json",
        "client-api-version": _CLIENT_API_VERSION,
        "user-agent": _UA_LEGACY,
    }
    hardware_id = inner.get("hid")
    if hardware_id:
        headers["hardware_id"] = str(hardware_id)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        response = await client.post(
            f"{oauth_url.rstrip('/')}/oauth/token",
            data={
                "client_id": "ring_official_android",
                "grant_type": "refresh_token",
                "refresh_token": str(refresh_token),
                "scope": "client",
            },
            headers=headers,
        )
    if response.status_code in (401, 403):
        raise ProbeAuthError("Ring OAuth rejected the refresh token")
    if response.status_code >= 400:
        raise ProbeError(f"Ring OAuth exchange failed (HTTP {response.status_code})")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProbeError("Ring OAuth response was not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ProbeError("Ring OAuth response had an unexpected shape")
    access_token = payload.get("access_token")
    rotated = payload.get("refresh_token")
    if not access_token or not rotated:
        raise ProbeError("Ring OAuth response did not carry both tokens")
    return OAuthTokens(access_token=str(access_token), refresh_token=str(rotated))


async def _send(
    client: httpx.AsyncClient, request: httpx.Request, timeout: float
) -> httpx.Response:
    """Send one request with a per-request timeout; separated so tests can mock it."""
    # httpx 0.28 dropped the ``timeout=`` kwarg on ``AsyncClient.send``; the
    # request-scoped timeout now travels on the request extensions.
    request.extensions["timeout"] = httpx.Timeout(timeout).as_dict()
    return await client.send(request)


def _select_candidates(group: str | None, only: str | None) -> list[ProbeCandidate]:
    """Apply ``--only``/``--group`` while always running controls first."""
    if only:
        wanted = {item.strip() for item in only.split(",") if item.strip()}
        known = {candidate.id for candidate in CANDIDATES}
        unknown = wanted - known
        if unknown:
            raise ValueError(f"unknown candidate id(s): {', '.join(sorted(unknown))}")
        return [candidate for candidate in CANDIDATES if candidate.id in wanted]
    controls = [candidate for candidate in CANDIDATES if candidate.group == "control"]
    rest = [candidate for candidate in CANDIDATES if candidate.group != "control"]
    if group is not None:
        rest = [candidate for candidate in rest if candidate.group == group]
    return controls + rest


def _print_matrix() -> int:
    print("id\tgroup\tmethod\tpath\tprofile")
    for candidate in CANDIDATES:
        print(
            f"{candidate.id}\t{candidate.group}\t{candidate.method}\t"
            f"{candidate.path}\t{candidate.profile}"
        )
    return _EXIT_OK


def _self_check() -> int:
    """Build every request with synthetic secrets and prove none leak."""
    access_token = "synthetic-not-a-real-token"
    hardware_id = "synthetic-hardware-id"
    device_id = "100000001"
    since = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    for candidate in CANDIDATES:
        request = build_request(
            candidate,
            access_token=access_token,
            hardware_id=hardware_id,
            device_id=device_id,
            since=since,
        )
        rows.append(_request_report_row(candidate, request))
    synthetic_body = {
        "events": [
            {
                "eventId": "SYNTHETIC-RESPONSE-SECRET",
                "sourceId": device_id,
                "media": [
                    {
                        "url": (
                            "https://media.example.invalid/clip.mp4"
                            "?sig=SYNTHETIC-NOT-A-REAL-SIGNATURE"
                        )
                    }
                ],
            }
        ]
    }
    rows.append({"body_shape": redact_body_shape(synthetic_body)})
    serialized = json.dumps(rows, sort_keys=True)
    secrets = (
        access_token,
        hardware_id,
        device_id,
        "SYNTHETIC-RESPONSE-SECRET",
        "sig=",
    )
    leaked = [secret for secret in secrets if secret in serialized]
    if leaked:
        print("self-check failed: report leaked a synthetic secret", file=sys.stderr)
        return 1
    print(f"self-check ok: {len(CANDIDATES)} candidates, no synthetic secret in report")
    return _EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure the Ring EVM request contract with redacted output."
    )
    parser.add_argument("--dry-run", action="store_true", help="list the matrix, no network")
    parser.add_argument(
        "--self-check", action="store_true", help="prove redaction with synthetic secrets"
    )
    parser.add_argument("--config", default=None, help="lookout config with ring.refresh_token")
    parser.add_argument(
        "--persist-token",
        dest="persist_token",
        default=None,
        help="write the rotated refresh token back to this path (required with --config)",
    )
    parser.add_argument("--group", choices=_GROUPS, default=None)
    parser.add_argument("--only", default=None, help="comma-separated candidate ids")
    parser.add_argument("--device-id", dest="device_id", default=None)
    parser.add_argument("--base-url", dest="base_url", default=DEFAULT_BASE_URL)
    parser.add_argument("--out", default=None)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--since-hours", dest="since_hours", type=float, default=24.0)
    parser.add_argument("--max-requests", dest="max_requests", type=int, default=30)
    return parser


def _log_line(row: dict[str, Any]) -> None:
    print(json.dumps(row, sort_keys=True))


async def _run_live(args: argparse.Namespace) -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    access_token = os.environ.get("RING_ACCESS_TOKEN", "").strip()
    hardware_id = os.environ.get("RING_HARDWARE_ID", "").strip() or None
    device_id = (args.device_id or os.environ.get("RING_DEVICE_ID", "")).strip()
    config_path = Path(args.config).expanduser() if args.config else None
    persist_path = Path(args.persist_token).expanduser() if args.persist_token else None
    oauth_url = DEFAULT_OAUTH_URL

    if config_path is not None:
        if persist_path is None:
            print(
                "--config requires --persist-token <path> so the rotated refresh "
                "token is handed back before any probe request",
                file=sys.stderr,
            )
            return _EXIT_MISSING
        if not config_path.is_file():
            print("--config path does not exist", file=sys.stderr)
            return _EXIT_MISSING
        try:
            document, inner = load_config_token(config_path)
        except Exception as exc:  # noqa: BLE001 - fixed typed text only
            print(
                f"Cannot read Ring credentials from config: {type(exc).__name__}",
                file=sys.stderr,
            )
            return _EXIT_MISSING
        oauth_url = str((document.get("ring") or {}).get("oauth_url") or DEFAULT_OAUTH_URL)
        try:
            tokens = await _exchange_refresh_token(inner, oauth_url=oauth_url, timeout=args.timeout)
        except ProbeAuthError:
            print("Ring OAuth rejected the configured refresh token", file=sys.stderr)
            return _EXIT_AUTH_REJECTED
        except Exception as exc:  # noqa: BLE001 - fixed typed text only
            print(f"Ring OAuth exchange failed: {type(exc).__name__}", file=sys.stderr)
            return _EXIT_CONTROL_FAILED
        try:
            persist_rotated_token(
                persist_path,
                inner,
                tokens.refresh_token,
                document=document if persist_path == config_path else None,
            )
        except Exception as exc:  # noqa: BLE001 - fixed typed text only
            print(
                f"Cannot hand the rotated token back: {type(exc).__name__}",
                file=sys.stderr,
            )
            return _EXIT_CONTROL_FAILED
        access_token = tokens.access_token
        if hardware_id is None:
            hid = inner.get("hid")
            hardware_id = str(hid) if hid else None

    if not access_token:
        print(
            "Missing credentials: set RING_ACCESS_TOKEN or pass --config with --persist-token",
            file=sys.stderr,
        )
        return _EXIT_MISSING
    if not device_id:
        print("Missing device id: set RING_DEVICE_ID or pass --device-id", file=sys.stderr)
        return _EXIT_MISSING

    try:
        selected = _select_candidates(args.group, args.only)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return _EXIT_MISSING
    max_requests = max(1, min(int(args.max_requests), _MAX_REQUESTS_CAP))
    selected = selected[:max_requests]
    try:
        out_dir = resolve_output_dir(args.out)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return _EXIT_MISSING

    since = datetime.now(UTC) - timedelta(hours=float(args.since_hours))
    rows: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=args.timeout, follow_redirects=False) as client:
        for index, candidate in enumerate(selected):
            if index:
                await asyncio.sleep(max(0.0, float(args.delay)))
            request = build_request(
                candidate,
                access_token=access_token,
                hardware_id=hardware_id,
                device_id=device_id,
                since=since,
                base_url=args.base_url,
            )
            try:
                response = await _send(client, request, float(args.timeout))
            except httpx.HTTPError as exc:
                row = result_for(candidate, request=request, error=exc)
            else:
                row = result_for(candidate, request=request, response=response)
            rows.append(row)
            _log_line(row)
            if candidate.group == "control" and not (200 <= (row["status"] or 0) < 300):
                print("A control request failed; stopping before the probe matrix", file=sys.stderr)
                write_report(out_dir, rows)
                return _EXIT_CONTROL_FAILED
            if row["verdict"] == "auth_rejected":
                write_report(out_dir, rows)
                return _EXIT_AUTH_REJECTED
            if row["verdict"] == "rate_limited":
                write_report(out_dir, rows)
                return _EXIT_RATE_LIMITED

    path = write_report(out_dir, rows)
    print(f"report: {path}")
    return _EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: offline modes are synchronous; a live run is one event loop."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.dry_run and args.self_check:
        print("choose one of --dry-run or --self-check", file=sys.stderr)
        return _EXIT_MISSING
    if args.dry_run:
        return _print_matrix()
    if args.self_check:
        return _self_check()
    return asyncio.run(_run_live(args))


if __name__ == "__main__":
    sys.exit(main())
