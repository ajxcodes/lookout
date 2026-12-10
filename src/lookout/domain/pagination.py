"""Opaque keyset cursors for event pagination.

A cursor names a position in the total ``(timestamp DESC, id DESC)`` order
rather than an index, so an insert at the head or a retention delete below the
cursor cannot shift the next page. The token is URL-safe base64 of compact
JSON and carries no page or offset arithmetic.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime


class CursorError(ValueError):
    """A supplied cursor token is not a decodable event cursor."""


@dataclass(frozen=True)
class EventCursor:
    """Position of the last row on a page: strictly older rows follow."""

    timestamp: datetime
    event_id: str


def encode_cursor(cursor: EventCursor) -> str:
    """Encode a cursor position as an opaque, URL-safe token."""
    payload = json.dumps(
        {"t": cursor.timestamp.isoformat(), "i": cursor.event_id},
        separators=(",", ":"),
    )
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    return encoded.rstrip("=")


def decode_cursor(token: str) -> EventCursor:
    """Decode an opaque cursor token, raising :class:`CursorError` when malformed."""
    if not token:
        raise CursorError("Cursor token is empty")
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise CursorError(f"Cursor is not valid base64: {token!r}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CursorError(f"Cursor is not valid JSON: {token!r}") from exc
    if not isinstance(data, dict):
        raise CursorError("Cursor payload must be a JSON object")
    raw_timestamp = data.get("t")
    raw_event_id = data.get("i")
    if not isinstance(raw_timestamp, str) or not isinstance(raw_event_id, str) or not raw_event_id:
        raise CursorError("Cursor payload is missing keys 't' and 'i'")
    try:
        timestamp = datetime.fromisoformat(raw_timestamp)
    except ValueError as exc:
        raise CursorError(f"Cursor timestamp is not ISO-8601: {raw_timestamp!r}") from exc
    return EventCursor(timestamp=timestamp, event_id=raw_event_id)
