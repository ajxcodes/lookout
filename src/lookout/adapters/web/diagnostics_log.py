"""Bounded in-process log ring for the camera diagnostics surface.

The buffer is attached to the ``lookout`` logger for the lifetime of the app.
It stores ``(at, level, logger, message)`` dicts in memory only, never touches
disk, and redacts on read so a buffer cannot leak a value the redactor later
learns to scrub.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

__all__ = ["DiagnosticsLogBuffer"]

_MAX_LIMIT = 200


class DiagnosticsLogBuffer(logging.Handler):
    """Capture bounded log records for camera-scoped diagnostics reads."""

    def __init__(self, capacity: int = 250) -> None:
        super().__init__()
        self.capacity = max(1, int(capacity))
        self._entries: deque[dict[str, Any]] = deque(maxlen=self.capacity)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        """Store one immutable record; never raise into the logging call."""
        try:
            message = record.getMessage()
            entry = {
                "at": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            }
            with self._lock:
                self._entries.append(entry)
        except Exception:  # noqa: BLE001 - logging must never break the caller
            pass

    def entries(
        self,
        *,
        camera_id: str | None = None,
        limit: int = 50,
        redact: Callable[[str], str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the newest ``limit`` entries, optionally scoped and redacted."""
        try:
            capped = max(1, min(int(limit), _MAX_LIMIT))
        except (TypeError, ValueError):
            capped = 50
        with self._lock:
            snapshot = list(self._entries)
        if camera_id:
            pattern = re.compile(
                rf"(?<![A-Za-z0-9_-]){re.escape(camera_id)}(?![A-Za-z0-9_-])",
                re.IGNORECASE,
            )
            snapshot = [
                entry for entry in snapshot if pattern.search(str(entry.get("message") or ""))
            ]
        snapshot = snapshot[-capped:]
        if redact is not None:
            snapshot = [
                {**entry, "message": redact(str(entry.get("message") or ""))} for entry in snapshot
            ]
        return snapshot

    def clear(self) -> None:
        """Drop every buffered entry (used by tests to isolate their window)."""
        with self._lock:
            self._entries.clear()

    @property
    def count(self) -> int:
        """Number of currently buffered records."""
        with self._lock:
            return len(self._entries)
