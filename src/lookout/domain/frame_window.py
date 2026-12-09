"""Pure frame-window policy and sampling math for the rolling frame buffer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeVar

T = TypeVar("T")

_DEFAULT_PRE_SECONDS = 5.0
_DEFAULT_POST_SECONDS = 5.0
_DEFAULT_MAX_SIDE_SECONDS = 30.0
_DEFAULT_STEP_SECONDS = 5.0
_DEFAULT_QUIET_SECONDS = 5.0
_PRESSURE_INTERVAL_CAP_SECONDS = 5.0


@dataclass(frozen=True)
class WindowPolicy:
    """Relative pre/post window policy around one event anchor."""

    pre_seconds: float = _DEFAULT_PRE_SECONDS
    post_seconds: float = _DEFAULT_POST_SECONDS
    max_side_seconds: float = _DEFAULT_MAX_SIDE_SECONDS
    step_seconds: float = _DEFAULT_STEP_SECONDS
    quiet_seconds: float = _DEFAULT_QUIET_SECONDS


@dataclass(frozen=True)
class TimeWindow:
    """Resolved absolute window with the extension applied on each side."""

    start: datetime
    end: datetime
    extended_before: float = 0.0
    extended_after: float = 0.0

    @property
    def duration_seconds(self) -> float:
        """Total window length in seconds."""
        return (self.end - self.start).total_seconds()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _extend_side(
    base_seconds: float,
    *,
    max_side_seconds: float,
    step_seconds: float,
    quiet_seconds: float,
    distances: Sequence[float],
) -> float:
    """Extend one side while activity continues near its current edge."""
    current = max(0.0, base_seconds)
    if step_seconds <= 0 or max_side_seconds <= current or not distances:
        return current
    lookahead = max(step_seconds, quiet_seconds)
    remaining = sorted(distance for distance in distances if distance > current)
    while current < max_side_seconds:
        edge = min(current + lookahead, max_side_seconds)
        if not any(current < distance <= edge for distance in remaining):
            break
        current = min(current + step_seconds, max_side_seconds)
    return current


def resolve_window(
    anchor: datetime,
    activity: Sequence[datetime],
    policy: WindowPolicy,
) -> TimeWindow:
    """Resolve the relative policy into an absolute pre/post window.

    Each side starts at its base length and extends in ``step_seconds``
    increments while activity exists within ``quiet_seconds`` of the current
    edge. It never extends beyond ``max_side_seconds`` from the anchor and stops
    once the edge has gone quiet.
    """
    anchor_utc = _as_utc(anchor)
    before: list[float] = []
    after: list[float] = []
    for moment in activity:
        if not isinstance(moment, datetime):
            continue
        delta = (_as_utc(moment) - anchor_utc).total_seconds()
        if delta < 0:
            before.append(-delta)
        elif delta > 0:
            after.append(delta)

    pre_extent = _extend_side(
        policy.pre_seconds,
        max_side_seconds=policy.max_side_seconds,
        step_seconds=policy.step_seconds,
        quiet_seconds=policy.quiet_seconds,
        distances=before,
    )
    post_extent = _extend_side(
        policy.post_seconds,
        max_side_seconds=policy.max_side_seconds,
        step_seconds=policy.step_seconds,
        quiet_seconds=policy.quiet_seconds,
        distances=after,
    )
    return TimeWindow(
        start=anchor_utc - timedelta(seconds=pre_extent),
        end=anchor_utc + timedelta(seconds=post_extent),
        extended_before=max(0.0, pre_extent - policy.pre_seconds),
        extended_after=max(0.0, post_extent - policy.post_seconds),
    )


def evenly_spaced(items: Sequence[T], count: int) -> list[T]:  # noqa: UP047 - mypy targets 3.11
    """Pick ``count`` items, always including the first and last, in order."""
    values = list(items)
    if count <= 1 or len(values) <= count:
        return values
    step = (len(values) - 1) / (count - 1)
    picked: list[T] = []
    for index in range(count):
        item = values[round(index * step)]
        if item not in picked:
            picked.append(item)
    return picked


def sampling_interval(base_interval: float, *, pressure: bool) -> float:
    """Back the sampler off (capped at five seconds) while under pressure."""
    if pressure:
        return min(base_interval * 2.0, _PRESSURE_INTERVAL_CAP_SECONDS)
    return base_interval
