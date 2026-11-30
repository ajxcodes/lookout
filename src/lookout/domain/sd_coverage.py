"""Pure SD-card coverage bitmap decoding for Wyze cameras (§4.3).

The device reports one Base64 bit mask per 60-minute window. Bits are read
LSB-first inside each byte, so slot ``i`` lives in byte ``i // 8`` at bit
``i % 8`` and denotes a recording at ``start_time + i * 60`` seconds. Only the
first 60 slots are consumed even when the mask carries more bytes.

This module is deliberately stdlib-only: it performs no I/O and imports
nothing from adapters, config, or third-party packages.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

SD_SLOT_SECONDS = 60
MAX_EPOCH_SECONDS = 0xFFFFFFFF
DEFAULT_SLOTS = 60

__all__ = [
    "DEFAULT_SLOTS",
    "MAX_EPOCH_SECONDS",
    "SD_SLOT_SECONDS",
    "SdCoverageDecodeError",
    "decode_sd_bit_mask",
    "ensure_utc",
    "merge_sd_intervals",
]


class SdCoverageDecodeError(ValueError):
    """Raised when a device bit mask is not valid Base64."""


def ensure_utc(value: datetime) -> datetime:
    """Return ``value`` in UTC; naive datetimes are interpreted as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _decode_base64(bit_mask: str | bytes) -> bytes:
    if isinstance(bit_mask, str):
        try:
            payload = bit_mask.strip().encode("ascii")
        except UnicodeEncodeError as exc:
            raise SdCoverageDecodeError("SD coverage bit mask is not ASCII") from exc
    else:
        payload = bit_mask.strip()
    if not payload:
        return b""
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        try:
            return base64.b64decode(payload, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as url_exc:
            raise SdCoverageDecodeError("invalid SD coverage bit mask") from url_exc


def decode_sd_bit_mask(
    bit_mask: str | bytes | None,
    start_time: datetime,
    *,
    slots: int = DEFAULT_SLOTS,
) -> list[tuple[datetime, datetime]]:
    """Decode ``bit_mask`` into half-open UTC intervals.

    ``None`` and an empty mask yield no intervals. The mask is decoded with
    strict Base64 first, then retried as URL-safe Base64. Slot ``i`` is truthy
    when bit ``i % 8`` of byte ``i // 8`` is set, and materializes
    ``[start + i*60s, start + (i+1)*60s)``.
    """
    if bit_mask is None:
        return []
    raw = _decode_base64(bit_mask)
    if not raw:
        return []

    start = ensure_utc(start_time)
    available = max(slots, len(raw) * 8)
    consumed = min(slots, available)
    intervals: list[tuple[datetime, datetime]] = []
    for index in range(consumed):
        byte_index = index // 8
        if byte_index >= len(raw):
            continue
        if (raw[byte_index] >> (index % 8)) & 1 != 1:
            continue
        slot_start = start + timedelta(seconds=index * SD_SLOT_SECONDS)
        intervals.append((slot_start, slot_start + timedelta(seconds=SD_SLOT_SECONDS)))
    return intervals


def merge_sd_intervals(
    intervals: Iterable[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Sort and coalesce touching or overlapping intervals into ordered runs.

    Two intervals merge when ``next.start <= current.end``, so consecutive
    recorded minutes become one run and window seams disappear.
    """
    ordered = sorted(
        ((ensure_utc(start), ensure_utc(end)) for start, end in intervals),
        key=lambda interval: interval[0],
    )
    merged: list[tuple[datetime, datetime]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            current_start, current_end = merged[-1]
            if end > current_end:
                merged[-1] = (current_start, end)
            continue
        merged.append((start, end))
    return merged
