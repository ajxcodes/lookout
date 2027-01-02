"""Pure spatial zone geometry and category-ignore predicates.

Shared by the light-ML zone evaluator (inference-side box filtering) and the
notification pipeline (event-side suppression) so both apply identical
include/exclude geometry and category rules without importing adapters.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from lookout.domain.models import BoundingBox, CameraEvent, EventCategory
from lookout.domain.notification_filters import category_tokens_for_label


def point_in_polygon(x: float, y: float, polygon: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test over normalized coordinates."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    p1x, p1y = polygon[0]
    for i in range(1, n + 1):
        p2x, p2y = polygon[i % n]
        if min(p1y, p2y) < y <= max(p1y, p2y) and x <= max(p1x, p2x):
            if p1y != p2y:
                xinters = (y - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
            if p1x == p2x or x <= xinters:
                inside = not inside
        p1x, p1y = p2x, p2y
    return inside


def box_matches_zone(box: BoundingBox, zone: Any) -> bool:
    """Return True when the box ground point or centroid lies in the zone polygon."""
    polygon = list(getattr(zone, "polygon", None) or [])
    if len(polygon) < 3:
        return False
    px = (float(box.x_min) + float(box.x_max)) / 2.0
    py = float(box.y_max)
    if point_in_polygon(px, py, polygon):
        return True
    cx = (float(box.x_min) + float(box.x_max)) / 2.0
    cy = (float(box.y_min) + float(box.y_max)) / 2.0
    return point_in_polygon(cx, cy, polygon)


def _category_token_set(
    category: str | EventCategory | Iterable[str] | None,
) -> set[str]:
    if category is None:
        return set()
    if isinstance(category, (str, EventCategory)):
        return category_tokens_for_label(str(category))
    tokens: set[str] = set()
    for item in category:
        tokens |= category_tokens_for_label(str(item))
        tokens.add(str(item).strip().lower())
    return tokens


def zone_ignores_category(
    zone: Any,
    category: str | EventCategory | Iterable[str] | None,
) -> bool:
    """Return True when the zone ignores a category token set.

    * ``mode == "exclude"`` ignores every category when ``ignore_categories`` is
      empty, otherwise only the listed categories.
    * ``mode == "include"`` ignores only the categories listed in
      ``ignore_categories`` inside that include zone.
    """
    tokens = _category_token_set(category)
    ignore_tokens = {
        str(token).strip().lower()
        for token in (getattr(zone, "ignore_categories", None) or [])
        if str(token).strip()
    }
    mode = str(getattr(zone, "mode", "include") or "include").lower()
    if mode == "exclude":
        if not ignore_tokens:
            return True
        return bool(tokens & ignore_tokens)
    if not ignore_tokens:
        return False
    return bool(tokens & ignore_tokens)


def event_in_zone(event: CameraEvent, zone: Any) -> bool:
    """Return True when the event references the zone or has a box inside it."""
    zone_id = getattr(zone, "id", None)
    if zone_id is not None and (
        getattr(event, "zone_id", None) == zone_id
        or getattr(getattr(event, "metrics", None), "zone_id", None) == zone_id
    ):
        return True
    metrics = getattr(event, "metrics", None)
    boxes = getattr(metrics, "bounding_boxes", None) or []
    return any(box_matches_zone(box, zone) for box in boxes)


def is_event_suppressed_by_zones(event: CameraEvent, zones: Iterable[Any]) -> bool:
    """Return True when an event matches a zone whose configuration ignores it."""
    from lookout.domain.notification_filters import event_category_tokens

    tokens = event_category_tokens(event)
    camera_id = getattr(event, "camera_id", None)
    for zone in zones or []:
        zone_camera = getattr(zone, "camera_id", None)
        if zone_camera is not None and zone_camera != camera_id:
            continue
        if not event_in_zone(event, zone):
            continue
        if zone_ignores_category(zone, tokens):
            return True
    return False
