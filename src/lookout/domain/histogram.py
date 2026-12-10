"""Shared event-histogram bucketing used by both repository adapters.

The scrubber needs density for the whole filtered window, not for the rows the
viewer happens to have loaded. One helper builds the buckets so the SQLite and
in-memory adapters cannot drift: buckets are half-open ``[start, end)`` except
the last, which includes ``end``, and ``total`` always equals the sum of the
bucket counts.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class EventBucket:
    """One histogram bucket over ``[start, end)`` (the last includes ``end``)."""

    start: datetime
    end: datetime
    count: int


@dataclass(frozen=True)
class EventHistogram:
    """Bucketed event density for one filtered window."""

    start: datetime
    end: datetime
    bucket_seconds: float
    buckets: list[EventBucket]
    total: int


def _as_utc(value: datetime) -> datetime:
    """Normalise a naive datetime as UTC so naive and aware values can be compared."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def bucket_edges(
    start: datetime, end: datetime, bucket_count: int
) -> list[tuple[datetime, datetime]]:
    """Return ``bucket_count`` contiguous edges spanning ``[start, end]``."""
    if bucket_count < 1:
        raise ValueError("bucket_count must be at least 1")
    start_utc = _as_utc(start)
    end_utc = _as_utc(end)
    if end_utc <= start_utc:
        raise ValueError("histogram window must be non-empty")
    span = (end_utc - start_utc) / bucket_count
    edges: list[tuple[datetime, datetime]] = []
    for index in range(bucket_count):
        bucket_start = start_utc + span * index
        bucket_end = end_utc if index == bucket_count - 1 else start_utc + span * (index + 1)
        edges.append((bucket_start, bucket_end))
    return edges


def build_histogram(
    timestamps: Iterable[datetime],
    start: datetime,
    end: datetime,
    bucket_count: int,
) -> EventHistogram:
    """Bucket ``timestamps`` into the window; out-of-range values are ignored."""
    edges = bucket_edges(start, end, bucket_count)
    start_utc = edges[0][0]
    end_utc = edges[-1][1]
    bucket_seconds = (end_utc - start_utc).total_seconds() / bucket_count
    counts = [0] * bucket_count

    for raw_timestamp in timestamps:
        timestamp = _as_utc(raw_timestamp)
        if timestamp < start_utc or timestamp > end_utc:
            continue
        if timestamp == end_utc:
            index = bucket_count - 1
        else:
            index = int((timestamp - start_utc).total_seconds() / bucket_seconds)
            if index >= bucket_count:
                index = bucket_count - 1
        counts[index] += 1

    buckets = [
        EventBucket(start=bucket_start, end=bucket_end, count=count)
        for (bucket_start, bucket_end), count in zip(edges, counts, strict=True)
    ]
    return EventHistogram(
        start=start_utc,
        end=end_utc,
        bucket_seconds=bucket_seconds,
        buckets=buckets,
        total=sum(counts),
    )
