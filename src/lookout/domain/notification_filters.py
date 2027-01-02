"""Pure domain vocabulary for per-camera notification category filters.

This module deliberately knows nothing about adapters or configuration models.
It defines the canonical notification category tokens (every ``EventCategory``
value plus coarse aliases such as ``person``/``vehicle``), derives the tokens a
camera event matches, and evaluates the per-camera allow/ignore gates.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from lookout.domain.models import CameraEvent, EventCategory
from lookout.domain.object_labels import coarse_class

#: Categories silently suppressed unless a camera explicitly opts in.
DEFAULT_SUPPRESSED_CATEGORIES: frozenset[EventCategory] = frozenset(
    {EventCategory.ABSTAINED, EventCategory.FALSE_POSITIVE}
)

DEFAULT_SUPPRESSED_TOKENS: frozenset[str] = frozenset(
    category.value for category in DEFAULT_SUPPRESSED_CATEGORIES
)

#: Coarse aliases that expand to one or more ``EventCategory`` values.
CATEGORY_GROUPS: dict[str, frozenset[EventCategory]] = {
    "person": frozenset(
        {
            EventCategory.UNKNOWN_VISITOR,
            EventCategory.VERIFIED_RESIDENT,
            EventCategory.SECURITY_INTRUSION,
            EventCategory.COURIER_DELIVERY,
            EventCategory.FOOD_DELIVERY,
        }
    ),
    "pet": frozenset(
        {
            EventCategory.KNOWN_PET,
            EventCategory.PET_ELIMINATION,
        }
    ),
    "animal": frozenset({EventCategory.ANIMAL_WILDLIFE}),
    "wildlife": frozenset({EventCategory.ANIMAL_WILDLIFE}),
    "package": frozenset(
        {
            EventCategory.PACKAGE_EVENT,
            EventCategory.COURIER_DELIVERY,
            EventCategory.FOOD_DELIVERY,
        }
    ),
    "vehicle": frozenset({EventCategory.VEHICLE}),
    "sound": frozenset({EventCategory.ACOUSTIC_ANOMALY}),
}

#: Every accepted configuration token (exact category values plus aliases).
VALID_NOTIFICATION_CATEGORY_TOKENS: frozenset[str] = frozenset(
    {category.value for category in EventCategory} | set(CATEGORY_GROUPS)
)

_CATEGORY_TO_ALIASES: dict[EventCategory, frozenset[str]] = {
    category: frozenset(alias for alias, members in CATEGORY_GROUPS.items() if category in members)
    for category in EventCategory
}


def normalize_notification_category_token(value: Any) -> str:
    """Normalize and validate one notification category token."""
    token = str(value).strip().lower()
    if not token:
        raise ValueError("notification category token must not be blank")
    if token not in VALID_NOTIFICATION_CATEGORY_TOKENS:
        raise ValueError(
            f"Unknown notification category '{value}'; expected one of "
            f"{', '.join(sorted(VALID_NOTIFICATION_CATEGORY_TOKENS))}"
        )
    return token


def normalize_notification_categories(
    value: Any,
    *,
    allow_none: bool = True,
) -> list[str] | None:
    """Normalize a category token list (lowercase, deduped, validated).

    ``None`` passes through when ``allow_none`` is true; otherwise it is
    treated as an empty list. An explicit empty list stays empty so callers can
    distinguish "inherit/default" from "allow nothing".
    """
    if value is None:
        return None if allow_none else []
    if isinstance(value, str):
        raw_items: Iterable[Any] = [value]
    elif isinstance(value, Iterable):
        raw_items = value
    else:
        raise ValueError("notification categories must be a list of category tokens")
    normalized: list[str] = []
    for item in raw_items:
        token = normalize_notification_category_token(item)
        if token not in normalized:
            normalized.append(token)
    return normalized


def category_tokens_for_label(label: Any) -> set[str]:
    """Return the notification category tokens matching a detection label.

    ``car``/``truck`` map to ``vehicle``; ``dog``/``cat`` to ``pet``;
    ``bird``/``animal`` to ``animal``/``wildlife``; ``person`` to ``person``;
    and exact category tokens also match themselves.
    """
    lowered = str(label or "").strip().lower()
    if not lowered:
        return set()
    tokens: set[str] = set()
    coarse = coarse_class(lowered)
    if coarse and coarse != "object":
        tokens.add(coarse)
    if lowered in VALID_NOTIFICATION_CATEGORY_TOKENS:
        tokens.add(lowered)
    return tokens


def event_category_tokens(event: CameraEvent) -> set[str]:
    """Return every notification category token an event matches."""
    category = event.category
    if isinstance(category, EventCategory):
        tokens: set[str] = {category.value}
        tokens |= set(_CATEGORY_TO_ALIASES.get(category, frozenset()))
    else:  # pragma: no cover - defensive for duck-typed events
        tokens = {str(category).strip().lower()}
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    detection_type = metadata.get("detection_type")
    if detection_type:
        tokens |= category_tokens_for_label(detection_type)
    ai_tags = metadata.get("ai_tags")
    if isinstance(ai_tags, list):
        for tag in ai_tags:
            tokens |= category_tokens_for_label(tag)
    return tokens


def category_allowed_for_event(
    event: CameraEvent,
    allowed: Iterable[str] | None,
    ignored: Iterable[str] | None,
) -> bool:
    """Evaluate the per-camera category allow/ignore gate for one event."""
    tokens = event_category_tokens(event)
    ignored_tokens = {str(token).strip().lower() for token in (ignored or []) if str(token).strip()}
    if ignored_tokens and tokens & ignored_tokens:
        return False
    if allowed is None:
        return not (tokens & DEFAULT_SUPPRESSED_TOKENS)
    allowed_tokens = {str(token).strip().lower() for token in allowed if str(token).strip()}
    return bool(tokens & allowed_tokens)
