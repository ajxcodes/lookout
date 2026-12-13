"""Pure domain overlay for operator corrections of rule-derived story actions.

An operator can mark one generated story action **false** or report an action
that was **missed**. Corrections are audit data: they are stored beside the
event, never written into ``event.metadata["story"]``, and applied only when a
story is serialized for read. The overlay therefore never rewrites the stored
story, its timeline order (for a false-only set), or its tracks.

This module deliberately depends only on the standard library and
:mod:`lookout.domain.story`, so the hexagonal boundary guards stay green.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from lookout.domain.story import STORY_ACTION_KEYS

#: A false record may be matched to a generated action within this tolerance.
_MATCH_TOLERANCE_SECONDS = 2.0
#: Sort placeholder for timeline entries without a parseable ``at`` value.
#: It must be timezone-aware so it can be compared with parsed UTC moments.
_SORT_MAX = datetime.max.replace(tzinfo=UTC)
#: Operator-supplied text is trimmed and capped before it is persisted.
REVIEWER_MAX_LENGTH = 80
NOTE_MAX_LENGTH = 500


class StoryCorrectionKind(StrEnum):
    """The two dispositions an operator can record."""

    FALSE = "false"
    MISSED = "missed"


class StoryCorrectionError(ValueError):
    """A correction references an unknown action, event, or out-of-span time."""


class StoryCorrectionConflict(StoryCorrectionError):
    """A duplicate false correction for the same action was refused."""


def _utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC instant."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_moment(value: Any) -> datetime | None:
    """Parse an ISO-8601 string or datetime into an aware UTC instant."""
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str):
        try:
            return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def bounded_text(value: Any, *, limit: int) -> str:
    """Trim operator text and cap it at ``limit`` characters."""
    return str(value or "").strip()[:limit]


def normalize_reviewer(value: Any) -> str:
    """Return the trimmed reviewer label, defaulting to ``local``."""
    return bounded_text(value, limit=REVIEWER_MAX_LENGTH) or "local"


def normalize_note(value: Any) -> str:
    """Return the trimmed operator note."""
    return bounded_text(value, limit=NOTE_MAX_LENGTH)


def validate_expected_action(value: Any) -> str:
    """Return a known story action name, or raise :class:`StoryCorrectionError`."""
    action = str(value or "").strip().lower()
    if action not in STORY_ACTION_KEYS:
        raise StoryCorrectionError(
            f"Unknown story action: {value!r}; expected one of {', '.join(STORY_ACTION_KEYS)}"
        )
    return action


@dataclass(frozen=True)
class StoryCorrectionRecord:
    """One persisted operator disposition over a story action."""

    event_id: str
    camera_id: str
    kind: str
    action: str
    at: datetime
    track_id: str = ""
    entity: str = ""
    action_index: int | None = None
    expected_action: str | None = None
    note: str = ""
    reviewer: str = "local"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: str = field(default_factory=lambda: uuid4().hex)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation of the audit record."""
        return {
            "id": self.id,
            "event_id": self.event_id,
            "camera_id": self.camera_id,
            "kind": str(self.kind),
            "action": self.action,
            "at": _utc(self.at).isoformat(),
            "track_id": self.track_id,
            "entity": self.entity,
            "action_index": self.action_index,
            "expected_action": self.expected_action,
            "note": self.note,
            "reviewer": self.reviewer,
            "created_at": _utc(self.created_at).isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> StoryCorrectionRecord:
        """Rebuild a record from a stored mapping."""
        at = parse_moment(payload.get("at"))
        created_at = parse_moment(payload.get("created_at")) or datetime.now(UTC)
        if at is None:
            raise StoryCorrectionError("A correction record needs a valid timestamp")
        raw_index = payload.get("action_index")
        action_index = int(raw_index) if raw_index is not None else None
        return cls(
            event_id=str(payload.get("event_id") or ""),
            camera_id=str(payload.get("camera_id") or ""),
            kind=str(payload.get("kind") or ""),
            action=str(payload.get("action") or ""),
            at=at,
            track_id=str(payload.get("track_id") or ""),
            entity=str(payload.get("entity") or ""),
            action_index=action_index,
            expected_action=(
                str(payload["expected_action"])
                if payload.get("expected_action") is not None
                else None
            ),
            note=str(payload.get("note") or ""),
            reviewer=str(payload.get("reviewer") or "local"),
            created_at=created_at,
            id=str(payload.get("id") or uuid4().hex),
        )


@dataclass(frozen=True)
class StoryCorrectionCount:
    """Read-only aggregate for one camera/action pair."""

    camera_id: str
    action: str
    false_count: int
    missed_count: int

    @property
    def total(self) -> int:
        """Return the total number of corrections in the group."""
        return self.false_count + self.missed_count

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-safe aggregate row."""
        return {
            "camera_id": self.camera_id,
            "action": self.action,
            "false_count": self.false_count,
            "missed_count": self.missed_count,
            "total": self.total,
        }


def story_window(story: Mapping[str, Any] | None) -> tuple[datetime, datetime] | None:
    """Return the stored story window as an ordered UTC pair, if valid."""
    if not isinstance(story, Mapping):
        return None
    window = story.get("window")
    if not isinstance(window, Mapping):
        return None
    start = parse_moment(window.get("start"))
    end = parse_moment(window.get("end"))
    if start is None or end is None or end < start:
        return None
    return start, end


def assert_within_story_span(
    story: Mapping[str, Any] | None,
    at: datetime,
    *,
    bounds: tuple[datetime, datetime] | None = None,
) -> datetime:
    """Return ``at`` when it lies in the effective story span.

    ``bounds`` lets the web adapter pass the media-bounds projection; the stored
    story window is the fallback. A story with no window accepts any timestamp
    (there is no authoritative span to validate against).
    """
    moment = _utc(at)
    span = bounds or story_window(story)
    if span is None:
        return moment
    start, end = _utc(span[0]), _utc(span[1])
    if moment < start or moment > end:
        raise StoryCorrectionError(
            f"Timestamp {moment.isoformat()} is outside the story window "
            f"({start.isoformat()} – {end.isoformat()})"
        )
    return moment


def _entry_matches(
    entry: Mapping[str, Any],
    *,
    action: str,
    at: Any = None,
    track_id: str = "",
    entity: str = "",
) -> bool:
    """Return whether a stored timeline entry matches the given reference."""
    if str(entry.get("action") or "") != action:
        return False
    if track_id and str(entry.get("track_id") or "") != track_id:
        return False
    if entity and str(entry.get("entity") or "") != entity:
        return False
    moment = parse_moment(at)
    if moment is not None:
        entry_at = parse_moment(entry.get("at"))
        if (
            entry_at is not None
            and abs((entry_at - moment).total_seconds()) > _MATCH_TOLERANCE_SECONDS
        ):
            return False
    return True


def resolve_action_ref(
    story: Mapping[str, Any] | None,
    *,
    action: str,
    at: Any = None,
    track_id: str = "",
    entity: str = "",
    action_index: int | None = None,
) -> tuple[int, Mapping[str, Any]]:
    """Resolve one stored timeline entry, preferring the explicit index.

    The client derives ``action_index`` from the *projected* read payload, which
    can differ from the stored timeline after a missed correction re-sorts rows
    or :func:`clamp_story_to_media` drops one. The index is therefore only a
    hint: it is used when the stored entry at that position still matches the
    supplied action/track/timestamp, and otherwise the first matching stored
    entry wins. Unknown references raise :class:`StoryCorrectionError`.
    """
    timeline = story.get("timeline") if isinstance(story, Mapping) else None
    if not isinstance(timeline, list) or not timeline:
        raise StoryCorrectionError("Event has no stored story timeline")

    expected = str(action or "").strip().lower()
    if action_index is not None:
        index = int(action_index)
        if 0 <= index < len(timeline):
            entry = timeline[index]
            if isinstance(entry, Mapping) and _entry_matches(
                entry, action=expected, at=at, track_id=track_id, entity=entity
            ):
                return index, entry
        # A projected index can be stale after the overlay re-sorts or clamps
        # the timeline, so fall through to an attribute match.

    for index, entry in enumerate(timeline):
        if not isinstance(entry, Mapping):
            continue
        if _entry_matches(entry, action=expected, at=at, track_id=track_id, entity=entity):
            return index, entry
    raise StoryCorrectionError(f"No stored story action matches {expected!r}")


def _correction_payload(record: StoryCorrectionRecord) -> dict[str, Any]:
    """Return the small overlay object attached to one rendered timeline row."""
    payload: dict[str, Any] = {
        "id": record.id,
        "kind": str(record.kind),
        "note": record.note,
        "reviewer": record.reviewer,
        "created_at": _utc(record.created_at).isoformat(),
    }
    if record.expected_action:
        payload["expected_action"] = record.expected_action
    return payload


def _match_false(
    timeline: Sequence[Any],
    record: StoryCorrectionRecord,
    used: set[int],
) -> int | None:
    """Return the timeline index a false record marks, consuming it at most once."""
    if record.action_index is not None:
        index = int(record.action_index)
        if 0 <= index < len(timeline) and index not in used:
            entry = timeline[index]
            if isinstance(entry, Mapping) and _entry_matches(
                entry,
                action=record.action,
                at=record.at,
                track_id=record.track_id,
            ):
                return index
    for index, entry in enumerate(timeline):
        if index in used or not isinstance(entry, Mapping):
            continue
        if _entry_matches(
            entry,
            action=record.action,
            at=record.at,
            track_id=record.track_id,
        ):
            return index
    return None


def _timeline_sort_key(entry: Any) -> datetime:
    """Sort projected timeline entries, tolerating malformed ``at`` values."""
    moment = parse_moment(entry.get("at")) if isinstance(entry, Mapping) else None
    return moment or _SORT_MAX


def apply_story_corrections(
    story: Mapping[str, Any] | None,
    corrections: Sequence[StoryCorrectionRecord],
) -> dict[str, Any]:
    """Return a corrected deep copy of ``story`` without mutating the input.

    False records mark their matching row with a ``correction`` object (AC1
    permits "marks it corrected", which keeps Undo reachable from that row).
    Missed records append exactly one synthetic entry each, with an empty
    ``track_id`` and no track object. Only a synthetic append re-sorts the
    timeline, so a false-only overlay preserves the stored order.

    Every stored row also carries its ``stored_index`` so a client that marks a
    projected row false can send the position in the *stored* timeline even
    after a missed entry re-sorts the projection or the clamp drops a row.
    """
    if not isinstance(story, Mapping):
        return {}
    projected: dict[str, Any] = copy.deepcopy(dict(story))
    if not corrections:
        return projected
    timeline = projected.get("timeline")
    if not isinstance(timeline, list):
        timeline = []
        projected["timeline"] = timeline

    for position, entry in enumerate(timeline):
        if isinstance(entry, dict):
            entry["stored_index"] = position

    used: set[int] = set()
    synthetic: list[Mapping[str, Any]] = []
    for record in corrections:
        if record.kind == StoryCorrectionKind.FALSE:
            index = _match_false(timeline, record, used)
            if index is None:
                continue
            entry = timeline[index]
            if isinstance(entry, dict):
                used.add(index)
                entry["correction"] = _correction_payload(record)
            continue
        if record.kind == StoryCorrectionKind.MISSED:
            action = record.expected_action or record.action
            synthetic.append(
                {
                    "at": _utc(record.at).isoformat(),
                    "action": action,
                    "entity": record.entity,
                    "zone_id": None,
                    "confidence": 0.0,
                    "track_id": "",
                    "related_track_id": None,
                    "correction": _correction_payload(record),
                }
            )

    if synthetic:
        timeline.extend(synthetic)
        timeline.sort(key=_timeline_sort_key)
    projected["timeline"] = timeline
    return projected


def summarize_correction_counts(
    records: Sequence[StoryCorrectionRecord],
) -> list[StoryCorrectionCount]:
    """Group records by ``(camera_id, action)`` in stable order."""
    grouped: dict[tuple[str, str], list[int]] = {}
    for record in records:
        key = (record.camera_id, record.action)
        counts = grouped.setdefault(key, [0, 0])
        if record.kind == StoryCorrectionKind.FALSE:
            counts[0] += 1
        elif record.kind == StoryCorrectionKind.MISSED:
            counts[1] += 1
    return [
        StoryCorrectionCount(
            camera_id=camera_id,
            action=action,
            false_count=counts[0],
            missed_count=counts[1],
        )
        for (camera_id, action), counts in sorted(grouped.items())
    ]


def false_corrections_for(
    records: Sequence[StoryCorrectionRecord],
    *,
    event_id: str,
    at: datetime,
    action: str,
) -> list[StoryCorrectionRecord]:
    """Return false records already stored for one event action instant."""
    moment = _utc(at)
    return [
        record
        for record in records
        if record.kind == StoryCorrectionKind.FALSE
        and record.event_id == event_id
        and record.action == action
        and abs((_utc(record.at) - moment).total_seconds()) <= _MATCH_TOLERANCE_SECONDS
    ]


def ensure_unique_false(
    records: Sequence[StoryCorrectionRecord], candidate: StoryCorrectionRecord
) -> None:
    """Raise :class:`StoryCorrectionConflict` when a false mark already exists."""
    if candidate.kind != StoryCorrectionKind.FALSE:
        return
    if false_corrections_for(
        records,
        event_id=candidate.event_id,
        at=candidate.at,
        action=candidate.action,
    ):
        raise StoryCorrectionConflict("That action is already marked false")


def build_false_record(
    *,
    event_id: str,
    camera_id: str,
    story: Mapping[str, Any] | None,
    action: str,
    at: Any = None,
    track_id: str = "",
    entity: str = "",
    action_index: int | None = None,
    note: Any = "",
    reviewer: Any = "local",
) -> StoryCorrectionRecord:
    """Validate an action reference and build a frozen false record."""
    index, entry = resolve_action_ref(
        story,
        action=action,
        at=at,
        track_id=track_id,
        entity=entity,
        action_index=action_index,
    )
    entry_at = parse_moment(entry.get("at"))
    if entry_at is None:
        raise StoryCorrectionError("The referenced story action has no valid timestamp")
    return StoryCorrectionRecord(
        event_id=event_id,
        camera_id=camera_id,
        kind=StoryCorrectionKind.FALSE,
        action=str(entry.get("action") or action),
        at=entry_at,
        track_id=str(entry.get("track_id") or ""),
        entity=str(entry.get("entity") or ""),
        action_index=index,
        note=normalize_note(note),
        reviewer=normalize_reviewer(reviewer),
    )


def build_missed_record(
    *,
    event_id: str,
    camera_id: str,
    story: Mapping[str, Any] | None,
    expected_action: Any,
    at: Any,
    entity: Any = "",
    note: Any = "",
    reviewer: Any = "local",
    bounds: tuple[datetime, datetime] | None = None,
) -> StoryCorrectionRecord:
    """Validate a missed-action report and build a frozen record.

    The record never carries a track ID: a missed action is an operator
    observation, not an invented track.
    """
    action = validate_expected_action(expected_action)
    moment = parse_moment(at)
    if moment is None:
        raise StoryCorrectionError("A missed action needs a valid timestamp")
    moment = assert_within_story_span(story, moment, bounds=bounds)
    return StoryCorrectionRecord(
        event_id=event_id,
        camera_id=camera_id,
        kind=StoryCorrectionKind.MISSED,
        action=action,
        at=moment,
        track_id="",
        entity=bounded_text(entity, limit=REVIEWER_MAX_LENGTH),
        action_index=None,
        expected_action=action,
        note=normalize_note(note),
        reviewer=normalize_reviewer(reviewer),
    )
