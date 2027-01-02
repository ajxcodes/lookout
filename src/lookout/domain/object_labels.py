"""Shared COCO object-label taxonomy and canonical category mapping.

This module is pure domain: it imports only :mod:`lookout.domain.models` and
the standard library so adapters, story logic, evidence, and copy all agree on
one label-to-category mapping.
"""

from __future__ import annotations

from lookout.domain.models import EventCategory

#: Standard 80-class COCO labels in YOLO class-id order.
COCO_LABELS: tuple[str, ...] = (
    "person",
    "bicycle",
    "car",
    "motorcycle",
    "airplane",
    "bus",
    "train",
    "truck",
    "boat",
    "traffic light",
    "fire hydrant",
    "stop sign",
    "parking meter",
    "bench",
    "bird",
    "cat",
    "dog",
    "horse",
    "sheep",
    "cow",
    "elephant",
    "bear",
    "zebra",
    "giraffe",
    "backpack",
    "umbrella",
    "handbag",
    "tie",
    "suitcase",
    "frisbee",
    "skis",
    "snowboard",
    "sports ball",
    "kite",
    "baseball bat",
    "baseball glove",
    "skateboard",
    "surfboard",
    "tennis racket",
    "bottle",
    "wine glass",
    "cup",
    "fork",
    "knife",
    "spoon",
    "bowl",
    "banana",
    "apple",
    "sandwich",
    "orange",
    "broccoli",
    "carrot",
    "hot dog",
    "pizza",
    "donut",
    "cake",
    "chair",
    "couch",
    "potted plant",
    "bed",
    "dining table",
    "toilet",
    "tv",
    "laptop",
    "mouse",
    "remote",
    "keyboard",
    "cell phone",
    "microwave",
    "oven",
    "toaster",
    "sink",
    "refrigerator",
    "book",
    "clock",
    "vase",
    "scissors",
    "teddy bear",
    "hair drier",
    "toothbrush",
)

YOLO_LABEL_BY_CLASS_ID: dict[int, str] = {index: label for index, label in enumerate(COCO_LABELS)}

PERSON_LABELS: frozenset[str] = frozenset({"person", "human"})
VEHICLE_LABELS: frozenset[str] = frozenset(
    {"vehicle", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat"}
)
PET_LABELS: frozenset[str] = frozenset({"pet", "dog", "cat"})
ANIMAL_LABELS: frozenset[str] = frozenset(
    {"bird", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe"}
)
PACKAGE_LABELS: frozenset[str] = frozenset(
    {"package", "box", "parcel", "backpack", "handbag", "suitcase"}
)
ENTITY_LABELS: frozenset[str] = (
    PERSON_LABELS
    | PET_LABELS
    | VEHICLE_LABELS
    | ANIMAL_LABELS
    | PACKAGE_LABELS
    | {"object", "visitor"}
)

#: Generic canonical labels that do not carry a specific sub-label.
_GENERIC_LABELS = frozenset(
    {
        "person",
        "human",
        "vehicle",
        "pet",
        "animal",
        "package",
        "box",
        "parcel",
        "delivery",
        "object",
        "visitor",
        "resident",
        "face",
        "courier",
    }
)


def _normalize(label: object) -> str:
    return str(label).strip().lower()


def label_category(label: str) -> EventCategory | None:
    """Map one detection label to its canonical event category."""
    lowered = _normalize(label)
    if lowered in PERSON_LABELS:
        return EventCategory.UNKNOWN_VISITOR
    if lowered in VEHICLE_LABELS:
        return EventCategory.VEHICLE
    if lowered in PET_LABELS:
        return EventCategory.KNOWN_PET
    if lowered in ANIMAL_LABELS or lowered == "animal":
        return EventCategory.ANIMAL_WILDLIFE
    if lowered in PACKAGE_LABELS:
        return EventCategory.PACKAGE_EVENT
    return None


def coarse_class(label: str) -> str:
    """Map one label to its coarse association class."""
    lowered = _normalize(label)
    if lowered in PERSON_LABELS:
        return "person"
    if lowered in VEHICLE_LABELS:
        return "vehicle"
    if lowered in PET_LABELS:
        return "pet"
    if lowered in ANIMAL_LABELS or lowered == "animal":
        return "animal"
    if lowered in PACKAGE_LABELS:
        return "package"
    return lowered or "object"


def is_vehicle_label(label: str) -> bool:
    return _normalize(label) in VEHICLE_LABELS


def is_pet_label(label: str) -> bool:
    return _normalize(label) in PET_LABELS


def is_animal_label(label: str) -> bool:
    return _normalize(label) in ANIMAL_LABELS or _normalize(label) == "animal"


def is_package_label(label: str) -> bool:
    return _normalize(label) in PACKAGE_LABELS


def specific_sublabel(label: str) -> str | None:
    """Return the normalized specific sub-label, or ``None`` for generic labels."""
    lowered = _normalize(label)
    if not lowered or lowered in _GENERIC_LABELS:
        return None
    return lowered
