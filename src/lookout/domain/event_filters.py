"""Viewer event-filter vocabulary and predicates (issue #195).

One server-side resolver maps every viewer chip to a structured
:class:`EventFilterSpec`. The list route, the counts route and the SSE stream
consume the same predicate, so the event list, the per-chip counts and the
real-time additions can never disagree.

Canonical chips (17 rows) are defined in :data:`CHIP_FILTERS`. Every exact
``EventCategory`` value and the two legacy aliases (``false_positive`` and
``manual``) are still accepted at the resolver boundary, so a cached pre-fix
viewer keeps filtering instead of failing.

Count contract: :func:`counts_by_chip` turns one :class:`EventCountSummary`
scope aggregate into the exact chip -> int map. Counts are membership counts
(``doorbell`` and ``threat`` overlap other rows, and ``pet`` is the sum of two
categories), so ``all`` is not the sum of the remaining rows. ``all`` excludes
false positives; ``all_events`` includes them; ``ignored`` is the audit path.

The ``ignored`` chip and every egress gate resolve through
:func:`is_ignored_event`, the one canonical definition of an ignored event, so
the viewer, the notification path and the Home Assistant adapter can never
disagree about what is hidden.

This module imports only :mod:`lookout.domain.models` and the standard
library, keeping the domain free of adapter and web-framework dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


class EventFilterError(ValueError):
    """Base class for filter errors that the route maps to HTTP 400."""


class UnknownEventFilterError(EventFilterError):
    """A supplied filter or category token is not part of the vocabulary."""

    def __init__(self, token: str) -> None:
        self.token = token
        super().__init__(f"Unknown event filter: {token!r}")


class ConflictingEventFilterError(EventFilterError):
    """``filter`` and ``category`` were supplied together."""

    def __init__(self, filter_key: str, category: str) -> None:
        self.filter_key = filter_key
        self.category = category
        super().__init__(
            f"Conflicting event filters: 'filter={filter_key}' and 'category={category}'"
        )


def _normalize_token(token: str) -> str:
    return token.strip().lower()


@dataclass(frozen=True)
class EventFilterSpec:
    """Structured predicate backing one viewer filter chip.

    ``categories`` of ``None`` means "any category"; ``exclude_categories`` is
    always applied. ``metadata_kinds`` matches either ``metadata.kind`` or
    ``metadata.trigger`` case-insensitively.
    """

    key: str
    label: str
    categories: frozenset[EventCategory] | None = None
    exclude_categories: frozenset[EventCategory] = field(default_factory=frozenset)
    min_threat: ThreatLevel | None = None
    metadata_kinds: frozenset[str] = field(default_factory=frozenset)

    def matches_event(self, event: CameraEvent) -> bool:
        """Return True when a domain event satisfies this predicate."""
        if self.categories is not None and event.category not in self.categories:
            return False
        if event.category in self.exclude_categories:
            return False
        if self.min_threat is not None and event.threat_level < self.min_threat:
            return False
        if self.metadata_kinds:
            metadata = event.metadata if isinstance(event.metadata, dict) else {}
            kind = str(metadata.get("kind", "")).lower()
            trigger = str(metadata.get("trigger", "")).lower()
            if kind not in self.metadata_kinds and trigger not in self.metadata_kinds:
                return False
        return True

    def matches_payload(self, payload: dict[str, Any]) -> bool:
        """Return True when a serialized event payload satisfies this predicate.

        A malformed payload or an unknown category is treated as non-matching
        rather than raising inside the broadcast loop.
        """
        raw_category = payload.get("category")
        if not isinstance(raw_category, str):
            return False
        try:
            category = EventCategory(raw_category.lower())
        except ValueError:
            return False

        if self.categories is not None and category not in self.categories:
            return False
        if category in self.exclude_categories:
            return False

        if self.min_threat is not None:
            try:
                threat_level = int(payload.get("threat_level", 0))
            except (TypeError, ValueError):
                return False
            if threat_level < int(self.min_threat):
                return False

        if self.metadata_kinds:
            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            kind = str(metadata.get("kind", "")).lower()
            trigger = str(metadata.get("trigger", "")).lower()
            if kind not in self.metadata_kinds and trigger not in self.metadata_kinds:
                return False
        return True


#: The complete rendered chip set, in display order.
CHIP_FILTERS: tuple[EventFilterSpec, ...] = (
    EventFilterSpec(
        key="all",
        label="All",
        exclude_categories=frozenset({EventCategory.FALSE_POSITIVE}),
    ),
    EventFilterSpec(key="all_events", label="All events"),
    EventFilterSpec(
        key="doorbell",
        label="Doorbell",
        exclude_categories=frozenset({EventCategory.FALSE_POSITIVE}),
        metadata_kinds=frozenset({"ding"}),
    ),
    EventFilterSpec(
        key="person",
        label="Person",
        categories=frozenset({EventCategory.UNKNOWN_VISITOR}),
    ),
    EventFilterSpec(
        key="resident",
        label="Residents",
        categories=frozenset({EventCategory.VERIFIED_RESIDENT}),
    ),
    EventFilterSpec(
        key="vehicle",
        label="Vehicles",
        categories=frozenset({EventCategory.VEHICLE}),
    ),
    EventFilterSpec(
        key="courier",
        label="Couriers",
        categories=frozenset({EventCategory.COURIER_DELIVERY}),
    ),
    EventFilterSpec(
        key="food",
        label="Food",
        categories=frozenset({EventCategory.FOOD_DELIVERY}),
    ),
    EventFilterSpec(
        key="package",
        label="Packages",
        categories=frozenset({EventCategory.PACKAGE_EVENT}),
    ),
    EventFilterSpec(
        key="pet",
        label="Pets",
        categories=frozenset({EventCategory.KNOWN_PET, EventCategory.PET_ELIMINATION}),
    ),
    EventFilterSpec(
        key="known_pet",
        label="Known Pet",
        categories=frozenset({EventCategory.KNOWN_PET}),
    ),
    EventFilterSpec(
        key="pet_elimination",
        label="Pet Elimination",
        categories=frozenset({EventCategory.PET_ELIMINATION}),
    ),
    EventFilterSpec(
        key="wildlife",
        label="Wildlife",
        categories=frozenset({EventCategory.ANIMAL_WILDLIFE}),
    ),
    EventFilterSpec(
        key="threat",
        label="Threats",
        exclude_categories=frozenset({EventCategory.FALSE_POSITIVE}),
        min_threat=ThreatLevel.MEDIUM,
    ),
    EventFilterSpec(
        key="audio",
        label="Audio",
        categories=frozenset({EventCategory.ACOUSTIC_ANOMALY}),
    ),
    EventFilterSpec(
        key="manual_capture",
        label="Manual",
        categories=frozenset({EventCategory.MANUAL_CAPTURE}),
    ),
    EventFilterSpec(
        key="ignored",
        label="Ignored",
        categories=frozenset({EventCategory.FALSE_POSITIVE}),
    ),
)

FILTERS_BY_KEY: dict[str, EventFilterSpec] = {spec.key: spec for spec in CHIP_FILTERS}

#: Legacy / convenience tokens accepted at the resolver boundary.
ALIASES: dict[str, str] = {
    "false_positive": "ignored",
    "manual": "manual_capture",
}

#: Default chip when no filter token is supplied: false positives are hidden.
DEFAULT_FILTER_KEY = "all"


def is_ignored_event(event: CameraEvent) -> bool:
    """Return True exactly for an event the ``ignored`` chip exposes.

    ``false_positive`` is the only ignored category: the ``all``/``doorbell``/
    ``threat`` chips exclude it, the ``ignored`` chip selects it, and the
    notification and Home Assistant egress gates refuse it. A ``None`` or
    non-dict ``metadata`` is tolerated because the decision only reads the
    category.
    """
    return event.category is EventCategory.FALSE_POSITIVE


def _category_spec(category: EventCategory) -> EventFilterSpec:
    """Build an ad-hoc spec for an exact ``EventCategory`` token."""
    label = category.value.replace("_", " ").title()
    return EventFilterSpec(
        key=category.value,
        label=label,
        categories=frozenset({category}),
    )


def resolve_filter_token(token: str) -> EventFilterSpec:
    """Resolve one token through the registry, aliases, then exact categories."""
    normalized = _normalize_token(token)
    spec = FILTERS_BY_KEY.get(normalized)
    if spec is not None:
        return spec
    alias = ALIASES.get(normalized)
    if alias is not None:
        return FILTERS_BY_KEY[alias]
    try:
        category = EventCategory(normalized)
    except ValueError as exc:
        raise UnknownEventFilterError(token) from exc
    return _category_spec(category)


def resolve_event_filter(
    filter_key: str | None = None,
    category: str | None = None,
    min_threat: int | None = None,
) -> EventFilterSpec:
    """Resolve the request vocabulary into one structured filter spec.

    Blank tokens are treated as absent. ``filter`` and ``category`` together
    are a typed conflict. ``min_threat`` is validated against ``ThreatLevel``
    and merged with a spec-level minimum by taking the stricter threshold.
    """
    token = (filter_key or "").strip()
    category_token = (category or "").strip()
    if token and category_token:
        raise ConflictingEventFilterError(token, category_token)

    if token:
        spec = resolve_filter_token(token)
    elif category_token:
        spec = resolve_filter_token(category_token)
    else:
        spec = FILTERS_BY_KEY[DEFAULT_FILTER_KEY]

    if min_threat is not None:
        try:
            threshold = ThreatLevel(min_threat)
        except ValueError as exc:
            raise UnknownEventFilterError(str(min_threat)) from exc
        if spec.min_threat is None or threshold > spec.min_threat:
            spec = replace(spec, min_threat=threshold)
    return spec


@dataclass(frozen=True)
class EventCountSummary:
    """Scope aggregate that backs the per-chip counts endpoint."""

    total: int
    by_category: dict[EventCategory, int]
    doorbell: int
    threat_medium_or_higher: int


def counts_by_chip(summary: EventCountSummary) -> dict[str, int]:
    """Map one scope summary onto the exact 17-chip count contract."""
    by_category = summary.by_category
    known_pet = by_category.get(EventCategory.KNOWN_PET, 0)
    pet_elimination = by_category.get(EventCategory.PET_ELIMINATION, 0)
    return {
        "all": summary.total - by_category.get(EventCategory.FALSE_POSITIVE, 0),
        "all_events": summary.total,
        "doorbell": summary.doorbell,
        "person": by_category.get(EventCategory.UNKNOWN_VISITOR, 0),
        "resident": by_category.get(EventCategory.VERIFIED_RESIDENT, 0),
        "vehicle": by_category.get(EventCategory.VEHICLE, 0),
        "courier": by_category.get(EventCategory.COURIER_DELIVERY, 0),
        "food": by_category.get(EventCategory.FOOD_DELIVERY, 0),
        "package": by_category.get(EventCategory.PACKAGE_EVENT, 0),
        "pet": known_pet + pet_elimination,
        "known_pet": known_pet,
        "pet_elimination": pet_elimination,
        "wildlife": by_category.get(EventCategory.ANIMAL_WILDLIFE, 0),
        "threat": summary.threat_medium_or_higher,
        "audio": by_category.get(EventCategory.ACOUSTIC_ANOMALY, 0),
        "manual_capture": by_category.get(EventCategory.MANUAL_CAPTURE, 0),
        "ignored": by_category.get(EventCategory.FALSE_POSITIVE, 0),
    }
