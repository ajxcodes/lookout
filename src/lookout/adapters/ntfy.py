"""ntfy push notification dispatcher adapter."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import logging
import os
import threading
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from lookout.domain.copy import describe_event
from lookout.domain.models import CameraEvent, ThreatLevel
from lookout.ports.egress import NotificationPort

logger = logging.getLogger(__name__)

_DEFAULT_NTFY_SERVER = "https://ntfy.sh"

SUPPORTED_NOTIFICATION_TARGET_TYPES = frozenset({"ntfy"})

NOTIFICATIONS_UNCONFIGURED_REASON = "notifications_unconfigured"
NOTIFICATION_TARGET_UNSUPPORTED_PREFIX = "notification_target_unsupported"
NOTIFICATION_DISPATCH_FAILED_PREFIX = "notification_dispatch_failed"


def redact_destination(destination: Any) -> str:
    """Return ``scheme://host[:port]/<redacted>`` for logs and status payloads."""
    if not isinstance(destination, str):
        return "<redacted>"
    parsed = urlparse(destination.strip())
    if not parsed.scheme or not parsed.hostname:
        return "<redacted>"
    try:
        port = parsed.port
    except ValueError:
        return "<redacted>"
    netloc = f"{parsed.hostname}:{port}" if port else parsed.hostname
    return f"{parsed.scheme}://{netloc}/<redacted>"


_PRIORITY_MAP: dict[ThreatLevel, str] = {
    ThreatLevel.INFO: "2",
    ThreatLevel.LOW: "3",
    ThreatLevel.MEDIUM: "4",
    ThreatLevel.HIGH: "5",
    ThreatLevel.CRITICAL: "5",
}

_THREAT_EMOJIS: dict[ThreatLevel, str] = {
    ThreatLevel.CRITICAL: "🚨",
    ThreatLevel.HIGH: "⚠️",
    ThreatLevel.MEDIUM: "🟡",
    ThreatLevel.LOW: "ℹ️",
    ThreatLevel.INFO: "🟢",
}

_OBJECT_ICONS: dict[str, str] = {
    "person": "👤",
    "resident": "👤",
    "visitor": "👤",
    "unknown_visitor": "👤",
    "verified_resident": "👤",
    "vehicle": "🚗",
    "car": "🚗",
    "truck": "🚗",
    "suv": "🚗",
    "bicycle": "🚲",
    "dog": "🐕",
    "cat": "🐈",
    "pet": "🐾",
    "known_pet": "🐾",
    "pet_elimination": "🐾",
    "package": "📦",
    "box": "📦",
    "package_event": "📦",
    "courier_delivery": "🚚",
    "food_delivery": "🛵",
    "acoustic_anomaly": "🔊",
    "alarm": "🚨",
    "ding": "🔔",
    "doorbell": "🔔",
    "false_positive": "🍃",
}


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def _basename(uri: str | None) -> str | None:
    if not uri:
        return None
    try:
        path = urlparse(uri).path
        name = path.rsplit("/", 1)[-1]
        return name or None
    except Exception:  # pragma: no cover - defensive
        return None


def _rfc2047_encode(text: str) -> str:
    if text.isascii():
        return text
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"=?utf-8?B?{encoded}?="


class NtfyDispatcher(NotificationPort):
    """Dispatcher publishing camera event alerts to an ntfy topic."""

    def __init__(
        self,
        topic: str | None = None,
        *,
        topic_url: str | None = None,
        url: str | None = None,
        destination: str | None = None,
        server: str | None = None,
        ntfy_url: str | None = None,
        ntfy_server: str | None = None,
        endpoint: str | None = None,
        target: str | None = None,
        channel: str | None = None,
        name: str | None = None,
        base_url: str | None = None,
        camera_base_url: str | None = None,
        deep_link_base_url: str | None = None,
        companion_link_base_url: str | None = None,
        web_link_base_url: str | None = None,
        event_base_url: str | None = None,
        app_base_url: str | None = None,
        media_base_url: str | None = None,
        use_companion_app: bool = False,
        client: httpx.AsyncClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        async_client: httpx.AsyncClient | None = None,
        **kwargs: Any,
    ) -> None:
        if topic is None:
            topic = kwargs.pop("topic", None) or kwargs.pop("topic_name", None)
        if topic_url is None:
            topic_url = kwargs.pop("topic_url", None)
        if url is None:
            url = kwargs.pop("url", None)
        if destination is None:
            destination = kwargs.pop("destination", None)
        if server is None:
            server = kwargs.pop("server", None)
        if ntfy_url is None:
            ntfy_url = kwargs.pop("ntfy_url", None)
        if ntfy_server is None:
            ntfy_server = kwargs.pop("ntfy_server", None)
        if endpoint is None:
            endpoint = kwargs.pop("endpoint", None)
        if target is None:
            target = kwargs.pop("target", None)
        if channel is None:
            channel = kwargs.pop("channel", None)
        if name is None:
            name = kwargs.pop("name", None)
        if base_url is None:
            base_url = kwargs.pop("base_url", None)
        if camera_base_url is None:
            camera_base_url = kwargs.pop("camera_base_url", None)
        if deep_link_base_url is None:
            deep_link_base_url = kwargs.pop("deep_link_base_url", None)
        if companion_link_base_url is None:
            companion_link_base_url = kwargs.pop("companion_link_base_url", None)
        if web_link_base_url is None:
            web_link_base_url = kwargs.pop("web_link_base_url", None)
        if event_base_url is None:
            event_base_url = kwargs.pop("event_base_url", None)
        if app_base_url is None:
            app_base_url = kwargs.pop("app_base_url", None)
        if client is None:
            client = (
                kwargs.pop("client", None)
                or kwargs.pop("http_client", None)
                or kwargs.pop("async_client", None)
            )
        if http_client is not None:
            client = http_client
        if async_client is not None:
            client = async_client

        server_candidate = (
            server
            or ntfy_url
            or ntfy_server
            or endpoint
            or (url if (url and not topic and not topic_url and not destination) else None)
            or _DEFAULT_NTFY_SERVER
        )

        resolved_topic_url: str | None = None
        if topic_url and _is_url(topic_url):
            resolved_topic_url = topic_url
        elif destination and _is_url(destination):
            resolved_topic_url = destination
        elif url and _is_url(url) and not (topic or channel or name or target or destination):
            resolved_topic_url = url
        elif topic or channel or name or target or destination:
            chosen = topic or channel or name or destination or target
            if _is_url(chosen):
                resolved_topic_url = chosen
            else:
                resolved_topic_url = f"{str(server_candidate).rstrip('/')}/{chosen}"
        if resolved_topic_url is None:
            resolved_topic_url = str(server_candidate)
        if not _is_url(resolved_topic_url):
            resolved_topic_url = f"{_DEFAULT_NTFY_SERVER}/{resolved_topic_url}"

        self.topic_url = resolved_topic_url
        self.server_url = str(server_candidate).rstrip("/")
        self._client = client
        self._owned_client: httpx.AsyncClient | None = None

        deep_base = (
            camera_base_url
            or deep_link_base_url
            or event_base_url
            or app_base_url
            or os.environ.get("LOOKOUT_BASE_URL")
            or base_url
        )
        # Avoid using ntfy server as deep link base if base_url was ntfy server.
        if deep_base is not None:
            candidate = str(deep_base).rstrip("/")
            if candidate.endswith(_DEFAULT_NTFY_SERVER.rstrip("/")) or "ntfy.sh" in candidate:
                deep_base = None
        self.deep_link_base_url: str | None = str(deep_base).rstrip("/") if deep_base else None
        self.companion_link_base_url: str | None = (
            str(companion_link_base_url).rstrip("/") if companion_link_base_url else None
        )
        self.web_link_base_url: str | None = (
            str(web_link_base_url).rstrip("/") if web_link_base_url else None
        )
        media_base = media_base_url or os.environ.get("LOOKOUT_BASE_URL")
        self.media_base_url: str | None = str(media_base).rstrip("/") if media_base else None
        requested_companion = bool(use_companion_app or kwargs.pop("use_companion_app", False))
        if requested_companion and self.companion_link_base_url is None:
            # Direct callers from before the dual-link split only supplied the
            # shared deep-link base; treat it as the companion app base.
            self.companion_link_base_url = self.deep_link_base_url
        self.use_companion_app = bool(requested_companion and self.companion_link_base_url)
        self.url = self.topic_url
        self.topic = topic if topic is not None else (channel or name or target or destination)
        self.server = self.server_url
        self.client = self._client
        self.last_status_code: int | None = None
        self.last_error: str | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient()
        return self._owned_client

    async def aclose(self) -> None:
        """Close the owned HTTP client, if any.

        Injected clients (``self._client``) are left untouched.
        """
        client = self._owned_client
        self._owned_client = None
        if client is None:
            return
        aclose_method = getattr(client, "aclose", None)
        if callable(aclose_method):
            result = aclose_method()
            if inspect.isawaitable(result):
                await result
            return
        close_method = getattr(client, "close", None)
        if callable(close_method):
            result = close_method()
            if inspect.isawaitable(result):
                await result

    def close(self) -> None:
        """Synchronously close the owned HTTP client when possible."""
        client = self._owned_client
        self._owned_client = None
        if client is None:
            return
        close_method = getattr(client, "close", None)
        if callable(close_method):
            try:
                result = close_method()
                if inspect.isawaitable(result):
                    self._schedule_close(result)
            except Exception:  # pragma: no cover - defensive
                pass
            return
        aclose_method = getattr(client, "aclose", None)
        if callable(aclose_method):
            try:
                result = aclose_method()
                if inspect.isawaitable(result):
                    self._schedule_close(result)
            except Exception:  # pragma: no cover - defensive
                pass

    def _schedule_close(self, awaitable: Any) -> None:
        try:
            asyncio.run(awaitable)
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                return
            if loop.is_running():
                loop.create_task(awaitable)

    async def __aenter__(self) -> NtfyDispatcher:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()

    def __enter__(self) -> NtfyDispatcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def _build_body(self, event: CameraEvent, message: str | None = None) -> str:
        """Build the notification body, normalizing pet-elimination copy."""
        if event.is_pet_elimination() or str(event.category) in (
            "pet_elimination",
            "EventCategory.PET_ELIMINATION",
        ):
            # Pet elimination always renders neutral copy, even when the caller
            # derived a message from a legacy stored summary.
            return describe_event(event)
        if message is not None:
            return message

        body_parts = [event.summary]
        if event.matched_entities:
            body_parts.append(f"• **Identified**: {', '.join(event.matched_entities)}")
        if event.zone_id:
            body_parts.append(f"• **Zone**: {event.zone_id}")
        if event.metrics and event.metrics.confidence > 0:
            body_parts.append(f"• **Confidence**: {int(event.metrics.confidence * 100)}%")
        return "\n".join(body_parts)

    @staticmethod
    def _viewer_links(base: str, event: CameraEvent) -> tuple[str, str]:
        """Return ``(event_url, live_url)`` for one web/HA viewer base."""
        base_clean = base.rstrip("/")
        if "?" in base:
            sep = "&" if "?" in base else "?"
            event_url = f"{base}{sep}camera_id={event.camera_id}&event_id={event.id}&review=1"
            stream_url = f"{base}{sep}camera_id={event.camera_id}&live=true"
        elif base_clean.endswith(("/lookout", "/lookout/viewer", "/cameras/events")):
            # Home Assistant panel_iframe / Lovelace view path
            event_url = f"{base}?camera_id={event.camera_id}&event_id={event.id}&review=1"
            stream_url = f"{base}?camera_id={event.camera_id}&live=true"
        else:
            event_url = f"{base}/events/{event.id}"
            stream_url = f"{base}/cameras/{event.camera_id}/live"
        return event_url, stream_url

    def _link_headers(self, event: CameraEvent) -> dict[str, str]:
        """Build additive Companion App and Web link headers for *event*."""
        headers: dict[str, str] = {}
        companion_active = bool(self.use_companion_app and self.companion_link_base_url)
        web_base = self.web_link_base_url or self.deep_link_base_url
        if companion_active:
            companion_base = self.companion_link_base_url or ""
            ha_path = "cameras/events" if "/cameras/events" in companion_base else "lookout/viewer"
            ha_app_event = (
                f"homeassistant://navigate/{ha_path}?camera_id={event.camera_id}"
                f"&event_id={event.id}&review=1"
            )
            ha_app_live = (
                f"homeassistant://navigate/{ha_path}?camera_id={event.camera_id}&live=true"
            )
            actions = [
                f"view, View in App, {ha_app_event}",
                f"view, Live in App, {ha_app_live}",
            ]
            if web_base:
                web_event, _web_live = self._viewer_links(web_base, event)
                actions.append(f"view, Open in Browser, {web_event}")
            headers["Actions"] = "; ".join(actions)
            # Preserve the historical ingress click target for Home Assistant
            # ingress deployments (the web ingress URL), while normal HA installs
            # open directly in the Companion App.
            deep_base = self.deep_link_base_url or ""
            if "/api/hassio_ingress/" in deep_base:
                headers["Click"] = self._viewer_links(deep_base, event)[0]
            else:
                headers["Click"] = ha_app_event
        elif web_base:
            event_url, stream_url = self._viewer_links(web_base, event)
            headers["Actions"] = f"view, View Event, {event_url}; view, Live Stream, {stream_url}"
            headers["Click"] = event_url
        return headers

    async def send_notification(
        self, event: CameraEvent, target: str | None = None, message: str | None = None
    ) -> bool:
        url = self.topic_url
        if target is not None:
            if _is_url(target):
                url = target
            elif target in ("", "default"):
                url = self.topic_url
            else:
                configured = (
                    bool(self.topic_url)
                    and not self.topic_url.rstrip("/").endswith(_DEFAULT_NTFY_SERVER)
                    and not self.topic_url.rstrip("/").endswith("/lookout")
                )
                url = self.topic_url if configured else f"{_DEFAULT_NTFY_SERVER}/{target}"

        priority = _PRIORITY_MAP.get(event.threat_level, "3")
        threat_emoji = _THREAT_EMOJIS.get(event.threat_level, "ℹ️")
        cam_name = event.camera_id.replace("_", " ").title()

        found_labels: list[str] = []
        if event.metrics and event.metrics.bounding_boxes:
            for b in event.metrics.bounding_boxes:
                lbl = b.label.lower()
                if lbl not in found_labels:
                    found_labels.append(lbl)
        if event.matched_entities:
            for ent in event.matched_entities:
                if ent.lower() not in [x.lower() for x in found_labels]:
                    found_labels.append(ent)

        if found_labels:
            rendered: list[str] = []
            for lbl in found_labels[:3]:
                icon = _OBJECT_ICONS.get(lbl.lower(), "")
                prefix = f"{icon} " if icon else ""
                rendered.append(f"{prefix}{lbl.title()}")
            objects_str = " & ".join(rendered)
        else:
            cat_key = (
                event.category.value if hasattr(event.category, "value") else str(event.category)
            )
            icon = _OBJECT_ICONS.get(cat_key.lower(), "")
            prefix = f"{icon} " if icon else ""
            objects_str = f"{prefix}{cat_key.replace('_', ' ').title()}"

        title = f"{threat_emoji} [{event.threat_level.name}] {objects_str} on {cam_name}"

        tags_list = [event.category.value, event.camera_id]
        if event.zone_id:
            tags_list.append(event.zone_id)
        tags = ",".join(tags_list)

        body = self._build_body(event, message)

        headers: dict[str, str] = {
            "Title": _rfc2047_encode(title),
            "Priority": priority,
            "Tags": tags,
            "Markdown": "yes",
            "X-Sequence-ID": event.id,
            "Sequence-ID": event.id,
        }

        gif_uri = getattr(event, "gif_url", None) or (
            event.metadata.get("gif_uri") if event.metadata else None
        )
        candidates = (gif_uri, event.snapshot_uri, event.media_uri)
        media_uri = next(
            (value for value in candidates if isinstance(value, str) and value.strip()),
            None,
        )
        if (
            media_uri
            and not _is_url(media_uri)
            and media_uri.startswith("/")
            and self.media_base_url
        ):
            media_uri = f"{self.media_base_url}{media_uri}"
        if media_uri and _is_url(media_uri):
            headers["Attach"] = media_uri
            filename = _basename(media_uri)
            if filename:
                headers["Filename"] = filename

        headers.update(self._link_headers(event))

        redacted = redact_destination(url)
        try:
            client = self._get_client()
            resp = await client.post(url, content=body, headers=headers)
            status = int(resp.status_code)
            self.last_status_code = status
            if status >= 400:
                self.last_error = f"http_{status}"
                logger.warning("ntfy dispatch failed with HTTP %s to %s", status, redacted)
                return False
            self.last_error = None
            return True
        except Exception as exc:  # pragma: no cover - network failures
            self.last_status_code = None
            self.last_error = type(exc).__name__
            logger.warning("ntfy dispatch failed (%s) to %s", type(exc).__name__, redacted)
            return False

    async def ping(self, destination: str | None = None) -> dict[str, Any]:
        """Perform one real POST and report the HTTP outcome without raising."""
        url = self.topic_url
        if destination:
            candidate = destination.strip()
            if _is_url(candidate):
                url = candidate
            elif candidate not in ("", "default"):
                url = f"{self.server_url.rstrip('/')}/{candidate}"
        redacted = redact_destination(url)
        headers: dict[str, str] = {"Title": "Lookout Setup Test", "Markdown": "yes"}
        web_base = self.web_link_base_url or self.deep_link_base_url
        if web_base:
            headers["Click"] = web_base
            actions = [f"view, Open Lookout, {web_base}"]
            if self.use_companion_app and self.companion_link_base_url:
                ha_path = (
                    "cameras/events"
                    if "/cameras/events" in self.companion_link_base_url
                    else "lookout/viewer"
                )
                actions.append(f"view, Open in App, homeassistant://navigate/{ha_path}")
            headers["Actions"] = "; ".join(actions)
        elif self.use_companion_app and self.companion_link_base_url:
            ha_path = (
                "cameras/events"
                if "/cameras/events" in self.companion_link_base_url
                else "lookout/viewer"
            )
            app_url = f"homeassistant://navigate/{ha_path}"
            headers["Click"] = app_url
            headers["Actions"] = f"view, Open in App, {app_url}"
        try:
            client = self._get_client()
            resp = await client.post(url, content="Lookout Setup Test Ping", headers=headers)
            status = int(resp.status_code)
            self.last_status_code = status
            if status >= 400:
                self.last_error = f"http_{status}"
                logger.warning("ntfy test ping failed with HTTP %s to %s", status, redacted)
                return {
                    "sent": False,
                    "status_code": status,
                    "destination": redacted,
                    "message": f"ntfy returned HTTP {status}",
                }
            self.last_error = None
            return {
                "sent": True,
                "status_code": status,
                "destination": redacted,
                "message": "Notification ping sent successfully",
            }
        except Exception as exc:
            self.last_status_code = None
            self.last_error = type(exc).__name__
            logger.warning("ntfy test ping failed (%s) to %s", type(exc).__name__, redacted)
            return {
                "sent": False,
                "status_code": None,
                "destination": redacted,
                "message": f"Notification delivery failed: {type(exc).__name__}",
            }


def _as_aware(value: datetime) -> datetime:
    """Return a timezone-aware datetime, treating naive values as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _parse_window_minute(value: Any) -> int | None:
    """Parse ``HH:MM`` into a minute-of-day, or ``None`` when malformed."""
    if not isinstance(value, str):
        return None
    try:
        hours, minutes = value.strip().split(":", 1)
        hour = int(hours)
        minute = int(minutes)
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _resolve_timezone(value: Any) -> Any:
    """Resolve an IANA name to a tzinfo; ``None`` means host-local time."""
    if value is None:
        return None
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            return None
    return value


def _in_quiet_hours(window: Any, now: datetime, tz: Any) -> bool:
    """Return True when ``now`` falls inside one quiet-hours window."""
    start = _parse_window_minute(getattr(window, "start", None))
    end = _parse_window_minute(getattr(window, "end", None))
    if start is None or end is None or start == end:
        return False
    local = _as_aware(now)
    local = local.astimezone(tz) if tz is not None else local.astimezone()
    minute = local.hour * 60 + local.minute
    days = [day for day in (getattr(window, "days", None) or []) if isinstance(day, int)]

    def day_allowed(weekday: int) -> bool:
        return not days or weekday in days

    if start < end:
        return start <= minute < end and day_allowed(local.weekday())
    # Cross-midnight: the post-midnight portion belongs to the previous day.
    if minute >= start:
        return day_allowed(local.weekday())
    return minute < end and day_allowed((local.weekday() - 1) % 7)


class NotificationTargetRuntime:
    """One notification destination plus its delivery and suppression state."""

    def __init__(
        self,
        *,
        name: str,
        target_type: str | None,
        destination: str | None,
        threshold: ThreatLevel = ThreatLevel.LOW,
        enabled: bool = True,
        dispatcher: NtfyDispatcher | None = None,
        max_per_hour: int | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        self.name = name
        self.target_type = target_type
        self.destination = destination
        self.threshold = threshold
        self.enabled = enabled
        self.dispatcher = dispatcher
        self.max_per_hour = max_per_hour
        self.cooldown_seconds = cooldown_seconds
        self.last_attempt_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.last_failure_at: datetime | None = None
        self.last_status_code: int | None = None
        self.last_error: str | None = None
        self.dispatch_times: deque[datetime] = deque()
        self.suppressed_total = 0
        self.suppressed_by_reason: dict[str, int] = {}

    def record_suppression(self, reason: str) -> None:
        """Count one suppressed attempt without consuming the rate budget."""
        self.suppressed_total += 1
        self.suppressed_by_reason[reason] = self.suppressed_by_reason.get(reason, 0) + 1

    def record_attempt(
        self,
        *,
        at: datetime,
        delivered: bool,
        status_code: int | None,
        error: str | None,
    ) -> None:
        """Record one real POST attempt and its outcome."""
        self.last_attempt_at = at
        self.last_status_code = status_code
        self.dispatch_times.append(at)
        if delivered:
            self.last_success_at = at
            self.last_error = None
            return
        self.last_failure_at = at
        self.last_error = error

    def record_test_result(self, result: dict[str, Any], now: datetime) -> None:
        """Fold a Settings test-ping outcome into the delivery state."""
        status_code = result.get("status_code")
        self.last_attempt_at = now
        self.last_status_code = int(status_code) if status_code is not None else None
        if result.get("sent"):
            self.last_success_at = now
            self.last_error = None
            return
        self.last_failure_at = now
        self.last_error = f"http_{status_code}" if status_code is not None else "dispatch_failed"

    def status(
        self,
        *,
        max_per_hour: int | None = None,
        cooldown_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Return a secret-free snapshot of this target's delivery state."""
        resolved_max = self.max_per_hour if max_per_hour is None else max_per_hour
        resolved_cooldown = self.cooldown_seconds if cooldown_seconds is None else cooldown_seconds
        return {
            "name": self.name,
            "target_type": self.target_type,
            "enabled": self.enabled,
            "destination": redact_destination(self.destination)
            if self.destination is not None
            else None,
            "threshold": int(self.threshold),
            "max_per_hour": int(resolved_max or 0),
            "cooldown_seconds": float(resolved_cooldown or 0.0),
            "last_attempt_at": self.last_attempt_at.isoformat()
            if self.last_attempt_at is not None
            else None,
            "last_success_at": self.last_success_at.isoformat()
            if self.last_success_at is not None
            else None,
            "last_failure_at": self.last_failure_at.isoformat()
            if self.last_failure_at is not None
            else None,
            "last_status_code": self.last_status_code,
            "last_error": self.last_error,
            "suppressed_total": self.suppressed_total,
            "suppressed_by_reason": dict(self.suppressed_by_reason),
        }


class NotificationRuntime:
    """Own every notification target and record each dispatch attempt.

    Health reads and dispatches share one object (assigned to
    ``EventProcessingService.notification``) so a failed send is visible in
    ``/health`` instead of being swallowed by the caller.
    """

    def __init__(
        self,
        *,
        dispatcher: NtfyDispatcher | None = None,
        threshold: ThreatLevel | None = None,
        target: str = "default",
        target_name: str | None = None,
        target_type: str | None = None,
        destination: str | None = None,
        deep_link_base: str | None = None,
        unsupported: list[dict[str, Any]] | None = None,
        clock: Any = None,
        targets: list[NotificationTargetRuntime] | None = None,
        controls: Any = None,
        timezone: str | None = None,
        cameras: list[Any] | None = None,
    ) -> None:
        if targets is not None:
            self._targets = list(targets)
        elif dispatcher is not None or target_name is not None or destination is not None:
            self._targets = [
                NotificationTargetRuntime(
                    name=target_name or "default",
                    target_type=target_type,
                    destination=destination,
                    threshold=threshold or ThreatLevel.LOW,
                    enabled=True,
                    dispatcher=dispatcher,
                )
            ]
        else:
            self._targets = []

        self.target = target
        self.deep_link_base = deep_link_base
        self.unsupported_targets = [dict(item) for item in (unsupported or [])]
        self.controls = controls
        self._cameras = list(cameras or [])
        if timezone is None and controls is not None:
            timezone = getattr(controls, "timezone", None)
        self._timezone_name = timezone
        self._tz = _resolve_timezone(timezone)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._dispatch_failed_names: set[str] = set()
        for item in self._targets:
            if item.last_failure_at is not None and (
                item.last_success_at is None or item.last_failure_at > item.last_success_at
            ):
                self._dispatch_failed_names.add(item.name)
        self._unconfigured_attempted = False

        enabled_thresholds = [t.threshold for t in self._targets if t.enabled]
        if threshold is None:
            threshold = min(enabled_thresholds) if enabled_thresholds else ThreatLevel.LOW
        self.threshold = threshold

        first = self._targets[0] if self._targets else None
        self.target_name = (
            target_name if target_name is not None else (first.name if first is not None else None)
        )
        self.target_type = (
            target_type
            if target_type is not None
            else (first.target_type if first is not None else None)
        )
        self.destination = (
            destination
            if destination is not None
            else (first.destination if first is not None else None)
        )

    @property
    def targets(self) -> list[NotificationTargetRuntime]:
        """Return the configured target states in configuration order."""
        return list(self._targets)

    @property
    def dispatcher(self) -> NtfyDispatcher | None:
        """Return the first enabled target's dispatcher for legacy callers."""
        for item in self._targets:
            if item.enabled and item.dispatcher is not None:
                return item.dispatcher
        return None

    def _control_value(self, name: str, default: Any) -> Any:
        if self.controls is None:
            return default
        value = getattr(self.controls, name, default)
        return default if value is None else value

    def _resolved_max_per_hour(self, target: NotificationTargetRuntime) -> int:
        if target.max_per_hour is not None:
            return int(target.max_per_hour)
        try:
            return int(self._control_value("max_per_hour", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _resolved_cooldown(self, target: NotificationTargetRuntime) -> float:
        if target.cooldown_seconds is not None:
            return float(target.cooldown_seconds)
        try:
            return float(self._control_value("cooldown_seconds", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _now(self) -> datetime:
        try:
            return _as_aware(self._clock())
        except Exception:  # pragma: no cover - defensive
            return datetime.now(UTC)

    def _failure_reason(self) -> str | None:
        if self._dispatch_failed_names:
            name = sorted(self._dispatch_failed_names)[0]
            return f"{NOTIFICATION_DISPATCH_FAILED_PREFIX}:{name}"
        if self.unsupported_targets:
            name = self.unsupported_targets[0].get("name") or "default"
            return f"{NOTIFICATION_TARGET_UNSUPPORTED_PREFIX}:{name}"
        if self._unconfigured_attempted:
            return NOTIFICATIONS_UNCONFIGURED_REASON
        return None

    def reasons(self) -> list[str]:
        """Return every current degraded reason without duplicates."""
        with self._lock:
            reasons: list[str] = []
            failure = self._failure_reason()
            if failure is not None:
                reasons.append(failure)
            for item in self.unsupported_targets:
                reason = f"{NOTIFICATION_TARGET_UNSUPPORTED_PREFIX}:{item.get('name') or 'default'}"
                if reason not in reasons:
                    reasons.append(reason)
            return reasons

    def target_for(self, name: str) -> NotificationTargetRuntime | None:
        """Return the target state with ``name``, including disabled targets."""
        for item in self._targets:
            if item.name == name:
                return item
        return None

    def record_test_result(self, name: str, result: dict[str, Any]) -> bool:
        """Fold a Settings test-ping result into the named target."""
        target = self.target_for(name)
        if target is None:
            return False
        with self._lock:
            target.record_test_result(result, self._now())
        return True

    def _selected_targets(self, target: str | None) -> list[NotificationTargetRuntime]:
        if target in (None, "", "default"):
            return [item for item in self._targets if item.enabled]
        match = self.target_for(str(target))
        return [match] if match is not None and match.enabled else []

    def _record_delivery(
        self,
        event: CameraEvent,
        target: NotificationTargetRuntime,
        *,
        status: str,
        reason: str | None,
        at: datetime,
        status_code: int | None = None,
        error: str | None = None,
    ) -> None:
        metadata = event.metadata if isinstance(event.metadata, dict) else {}
        event.metadata = metadata
        entries = metadata.get("notification_delivery")
        entries = list(entries) if isinstance(entries, list) else []
        entry = {
            "target": target.name,
            "status": status,
            "reason": reason,
            "at": at.isoformat(),
            "status_code": status_code,
            "error": error,
        }
        replaced = False
        updated: list[Any] = []
        for item in entries:
            if isinstance(item, dict) and item.get("target") == target.name:
                if not replaced:
                    updated.append(entry)
                    replaced = True
                continue
            updated.append(item)
        if not replaced:
            updated.append(entry)
        metadata["notification_delivery"] = updated

    def _camera_for(self, camera_id: str | None) -> Any:
        if not camera_id:
            return None
        for camera in self._cameras:
            if str(getattr(camera, "id", "")) == str(camera_id):
                return camera
        return None

    def _in_quiet_hours(self, now: datetime, event: CameraEvent | None = None) -> bool:
        camera = self._camera_for(getattr(event, "camera_id", None) if event is not None else None)
        camera_windows = getattr(camera, "quiet_hours", None) if camera is not None else None
        if camera_windows is not None:
            windows = list(camera_windows)
        else:
            windows = list(self._control_value("quiet_hours", []) or [])
        tz = self._tz
        camera_tz = getattr(camera, "quiet_hours_timezone", None) if camera is not None else None
        if camera_tz:
            tz = _resolve_timezone(camera_tz) or self._tz
        return any(_in_quiet_hours(window, now, tz) for window in windows)

    async def _dispatch_target(
        self,
        target: NotificationTargetRuntime,
        event: CameraEvent,
        *,
        target_arg: str | None,
        message: str | None,
    ) -> bool:
        now = self._now()
        if event.threat_level < target.threshold:
            with self._lock:
                self._record_delivery(
                    event,
                    target,
                    status="skipped",
                    reason="below_min_threat",
                    at=now,
                )
            return False

        if target.dispatcher is None:
            target_type = str(target.target_type or "").strip().lower()
            reason = (
                "unsupported_target_type"
                if target_type and target_type not in SUPPORTED_NOTIFICATION_TARGET_TYPES
                else "unconfigured"
            )
            with self._lock:
                self._record_delivery(event, target, status="skipped", reason=reason, at=now)
            logger.warning(
                "Notification dispatch skipped for %s (%s destination %s)",
                target.name,
                reason,
                redact_destination(target.destination),
            )
            return False

        if self._in_quiet_hours(now, event):
            with self._lock:
                target.record_suppression("quiet_hours")
                self._record_delivery(
                    event,
                    target,
                    status="suppressed",
                    reason="quiet_hours",
                    at=now,
                )
            return False

        cooldown = self._resolved_cooldown(target)
        max_per_hour = self._resolved_max_per_hour(target)
        with self._lock:
            cutoff = now - timedelta(seconds=3600)
            while target.dispatch_times and target.dispatch_times[0] <= cutoff:
                target.dispatch_times.popleft()
            if cooldown > 0 and target.dispatch_times:
                elapsed = (now - target.dispatch_times[-1]).total_seconds()
                if elapsed < cooldown:
                    target.record_suppression("cooldown")
                    self._record_delivery(
                        event,
                        target,
                        status="suppressed",
                        reason="cooldown",
                        at=now,
                    )
                    return False
            if max_per_hour > 0 and len(target.dispatch_times) >= max_per_hour:
                target.record_suppression("rate_limit")
                self._record_delivery(
                    event,
                    target,
                    status="suppressed",
                    reason="rate_limit",
                    at=now,
                )
                return False

        dispatch_target = target_arg if _is_url(target_arg) else "default"
        error: str | None = None
        status_code: int | None = None
        try:
            delivered = await target.dispatcher.send_notification(
                event=event, target=dispatch_target, message=message
            )
            status_code = target.dispatcher.last_status_code
            if delivered is False:
                error = target.dispatcher.last_error or (
                    f"http_{status_code}" if status_code is not None else "dispatch_failed"
                )
        except Exception as exc:
            delivered = False
            error = type(exc).__name__
            logger.warning(
                "Notification dispatch failed (%s) for %s destination %s",
                error,
                target.name,
                redact_destination(target.destination),
            )

        with self._lock:
            target.record_attempt(
                at=now,
                delivered=delivered is not False,
                status_code=status_code,
                error=error,
            )
            if delivered is False:
                self._dispatch_failed_names.add(target.name)
                self._record_delivery(
                    event,
                    target,
                    status="failed",
                    reason=None,
                    at=now,
                    status_code=status_code,
                    error=error,
                )
            else:
                self._dispatch_failed_names.discard(target.name)
                self._record_delivery(
                    event,
                    target,
                    status="delivered",
                    reason=None,
                    at=now,
                    status_code=status_code,
                )
        return delivered is not False

    async def send_notification(
        self, event: CameraEvent, target: str | None = None, message: str | None = None
    ) -> bool:
        """Fan out one disposition per selected target and record each outcome."""
        with self._lock:
            selected = self._selected_targets(target)
            if not selected:
                self._unconfigured_attempted = True
        if not selected:
            logger.warning(
                "Notification dispatch skipped (%s destination %s)",
                NOTIFICATIONS_UNCONFIGURED_REASON,
                redact_destination(self.destination),
            )
            return False

        delivered_any = False
        for item in selected:
            if await self._dispatch_target(item, event, target_arg=target, message=message):
                delivered_any = True
        return delivered_any

    def _aggregate_target(self) -> NotificationTargetRuntime | None:
        latest: NotificationTargetRuntime | None = None
        latest_at: datetime | None = None
        for item in self._targets:
            if item.last_attempt_at is None:
                continue
            if latest_at is None or item.last_attempt_at > latest_at:
                latest = item
                latest_at = item.last_attempt_at
        return latest

    def _controls_snapshot(self) -> dict[str, Any]:
        windows = self._control_value("quiet_hours", []) or []
        event_types = self._control_value("event_types", []) or []
        return {
            "quiet_hours": [
                {
                    "start": getattr(window, "start", None),
                    "end": getattr(window, "end", None),
                    "days": list(getattr(window, "days", None) or []),
                }
                for window in windows
            ],
            "timezone": self._timezone_name,
            "max_per_hour": int(self._control_value("max_per_hour", 0) or 0),
            "cooldown_seconds": float(self._control_value("cooldown_seconds", 0.0) or 0.0),
            "event_types": list(event_types),
            "min_confidence": float(self._control_value("min_confidence", 0.0) or 0.0),
        }

    def status(self) -> dict[str, Any]:
        """Return an immutable, secret-free snapshot for ``/health``."""
        with self._lock:
            reasons = self.reasons()
            latest = self._aggregate_target()
            targets = [
                item.status(
                    max_per_hour=self._resolved_max_per_hour(item),
                    cooldown_seconds=self._resolved_cooldown(item),
                )
                for item in self._targets
            ]
            by_reason: dict[str, int] = {}
            for item in self._targets:
                for reason, count in item.suppressed_by_reason.items():
                    by_reason[reason] = by_reason.get(reason, 0) + count
            return {
                "configured": self.dispatcher is not None,
                "ok": not reasons,
                "target": self.target,
                "target_name": self.target_name,
                "target_type": self.target_type,
                "destination": redact_destination(self.destination)
                if self.destination is not None
                else None,
                "threshold": int(self.threshold),
                "deep_link_base": self.deep_link_base,
                "links_configured": self.deep_link_base is not None,
                "unsupported_targets": [dict(item) for item in self.unsupported_targets],
                "last_attempt_at": latest.last_attempt_at.isoformat()
                if latest is not None and latest.last_attempt_at is not None
                else None,
                "last_success_at": latest.last_success_at.isoformat()
                if latest is not None and latest.last_success_at is not None
                else None,
                "last_status_code": latest.last_status_code if latest is not None else None,
                "last_error": latest.last_error if latest is not None else None,
                "reasons": reasons,
                "targets": targets,
                "controls": self._controls_snapshot(),
                "suppressed": {
                    "total": sum(item.suppressed_total for item in self._targets),
                    "by_reason": by_reason,
                },
            }

    def close(self) -> None:
        """Close every target dispatcher's owned HTTP client, if any."""
        for item in self._targets:
            dispatcher = item.dispatcher
            if dispatcher is None:
                continue
            with contextlib.suppress(Exception):
                dispatcher.close()


NtfyAdapter = NtfyDispatcher
NtfyNotificationAdapter = NtfyDispatcher
