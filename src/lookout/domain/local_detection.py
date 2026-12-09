"""Pure local candidate policy: motion pre-filtering and cross-source dedupe."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass
class _GateState:
    streak: int = 0
    last_emit_at: datetime | None = None
    emitted: int = 0
    suppressed_cooldown: int = 0


@dataclass
class MotionGate:
    """Emit one candidate per event window after a consecutive motion streak."""

    threshold: float
    min_frames: int
    cooldown_seconds: float
    _states: dict[str, _GateState] = field(default_factory=dict)

    def _state(self, camera_id: str) -> _GateState:
        return self._states.setdefault(camera_id, _GateState())

    def _in_cooldown(self, state: _GateState, at: datetime) -> bool:
        if state.last_emit_at is None:
            return False
        return (_as_utc(at) - state.last_emit_at).total_seconds() < self.cooldown_seconds

    def observe(self, camera_id: str, score: float, at: datetime) -> bool:
        """Record one frame score and report whether a candidate should be emitted."""
        state = self._state(camera_id)
        moment = _as_utc(at)
        if score >= self.threshold:
            if self._in_cooldown(state, moment):
                state.streak = 0
                state.suppressed_cooldown += 1
                return False
            state.streak += 1
            if state.streak >= max(1, self.min_frames):
                state.streak = 0
                state.last_emit_at = moment
                state.emitted += 1
                return True
            return False
        state.streak = 0
        return False

    def stats(self, camera_id: str) -> dict[str, Any]:
        """Return the per-camera counter snapshot."""
        state = self._state(camera_id)
        return {
            "threshold": self.threshold,
            "min_frames": self.min_frames,
            "cooldown_seconds": self.cooldown_seconds,
            "streak": state.streak,
            "emitted": state.emitted,
            "suppressed_cooldown": state.suppressed_cooldown,
        }

    def reset(self, camera_id: str) -> None:
        """Drop all counters for a camera."""
        self._states.pop(camera_id, None)


def choose_dedupe_target(
    events: Sequence[Any],
    *,
    at: datetime,
    window_seconds: float,
    source: Literal["local", "provider"],
    clock_skew_seconds: float = 0.0,
) -> Any | None:
    """Return the nearest matching event inside the proximity window.

    ``source="local"`` looks for an authoritative provider event; a local
    candidate inside the window is suppressed. ``source="provider"`` looks for
    an already-created local candidate so the provider event can adopt its id.
    """
    anchor = _as_utc(at)
    window = max(0.0, float(window_seconds))
    skew = float(clock_skew_seconds)
    nearest: Any | None = None
    nearest_delta: float | None = None
    for event in events:
        timestamp = getattr(event, "timestamp", None)
        if not isinstance(timestamp, datetime):
            continue
        delta = (_as_utc(timestamp) - anchor).total_seconds() + skew
        if math.isnan(delta) or abs(delta) > window:
            continue
        if not _matches_source(event, source):
            continue
        distance = abs(delta)
        if nearest_delta is None or distance < nearest_delta:
            nearest = event
            nearest_delta = distance
    return nearest


def _matches_source(event: Any, source: Literal["local", "provider"]) -> bool:
    native_event_id = getattr(event, "native_event_id", None)
    metadata = getattr(event, "metadata", None)
    is_local = isinstance(metadata, dict) and metadata.get("local_candidate") is True
    has_provider_id = isinstance(native_event_id, str) and bool(native_event_id.strip())
    if source == "local":
        return has_provider_id
    return is_local and not has_provider_id
