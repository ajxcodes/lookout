"""Read-only explanation of a saved-entity identity decision (#294).

The matcher already ranks evidence and applies a confidence floor and ambiguity
margin, but the ranking was discarded. This module keeps a *projection* of that
same decision — the winning score/source/reference plus the ranked candidates —
so the API and player can explain a name instead of only showing it.

Invariants:

* **Additive.** Nothing here changes when a name is applied; the matcher's
  decision code is the single source of truth and this is a projection of it.
* **Allowlisted.** Sources and reasons are normalised to a fixed vocabulary;
  scores are rounded/clamped; names are control-stripped and length-capped; ids
  reject URL delimiters; references survive only when they are relative
  ``/media/`` URIs. Exception text, headers, absolute paths, URL userinfo and
  query strings therefore cannot reach a payload.
* **No photo for a rejected candidate.** ``reference`` is emitted only on a
  matched box. Candidate objects have no photo/reference field at all, so an
  unknown detection can never display a saved resident's image.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from lookout.domain.identity import EntityIdentityEvidence

ExplanationStatus = Literal["matched", "unknown", "not_applicable"]
BoxStatus = Literal["matched", "unknown"]

EXPLANATION_VERSION = 1
MAX_BOXES = 24
MAX_CANDIDATES = 5
MAX_NAME_LENGTH = 120
MAX_ID_LENGTH = 128
MAX_LABEL_LENGTH = 40

ENTITY_TYPES = frozenset({"resident", "pet", "vehicle"})

_SOURCE_ALIASES = {
    "face_embedding": "face_embedding",
    "face": "face_embedding",
    "reference_photo": "reference_photo",
    "photo": "reference_photo",
    "attributes": "attributes",
    "catalog": "catalog",
    "singleton_opt_in": "singleton_opt_in",
    "singleton": "singleton_opt_in",
    "provider": "provider",
}
_SOURCE_LABELS = {
    "face_embedding": "resident face",
    "attributes": "catalog attributes",
    "catalog": "catalog record",
    "singleton_opt_in": "single-enrollment prior",
    "provider": "recognition provider",
}
_REASON_LABELS = {
    "below_threshold": "Below the confidence threshold",
    "ambiguous": "Too close to call — another entity scored within the ambiguity margin",
    "no_catalog": "No enrolled catalog entity for this detection",
    "no_evidence": "No recognition evidence for this detection",
    "unscoped_evidence": "Evidence did not identify a single detection box",
    "photo_unavailable": "Reference-photo recognition is unavailable",
}
_REASONS = frozenset(_REASON_LABELS)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_BAD_ID_CHARS = frozenset({"/", "\\", "?", "#"})


def _clean_float(
    value: Any,
    *,
    default: float = 0.0,
    minimum: float = 0.0,
    maximum: float = 1.0,
) -> float:
    """Clamp a finite numeric value into ``[minimum, maximum]`` and round it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = float(value)
    if not math.isfinite(number):
        return default
    return round(min(maximum, max(minimum, number)), 4)


def _clean_optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return round(min(1.0, max(0.0, number)), 4)


def _clean_text(value: Any, *, limit: int = MAX_NAME_LENGTH) -> str | None:
    """Strip control characters, trim, and cap a display string."""
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub("", value).strip()
    if not text:
        return None
    return text[:limit]


def _clean_id(value: Any) -> str | None:
    """Return a safe catalog id, or ``None`` if it could become a URL path."""
    text = _clean_text(value, limit=MAX_ID_LENGTH)
    if text is None:
        return None
    if any(char in text for char in _BAD_ID_CHARS):
        return None
    return text


def _clean_entity_type(value: Any) -> str | None:
    if isinstance(value, str) and value.strip().lower() in ENTITY_TYPES:
        return value.strip().lower()
    return None


def _clean_reference(value: Any) -> str | None:
    """Return a relative ``/media/`` URI, rejecting traversal and query strings."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw.startswith("/media/"):
        return None
    if ".." in raw or "?" in raw or "#" in raw or "//" in raw:
        return None
    return raw


def normalize_source(value: Any) -> str:
    """Map an arbitrary source string to the allowlisted vocabulary."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _SOURCE_ALIASES:
            return _SOURCE_ALIASES[key]
    return "provider"


def source_label(source: str | None, entity_type: str | None = None) -> str | None:
    """Return the human-readable label for a normalised source."""
    if source is None:
        return None
    if source == "reference_photo":
        if entity_type == "pet":
            return "pet photo"
        if entity_type == "vehicle":
            return "vehicle photo"
        return "reference photo"
    return _SOURCE_LABELS.get(source, _SOURCE_LABELS["provider"])


def normalize_reason(value: Any) -> str | None:
    """Map an arbitrary reason string to the allowlisted vocabulary."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _REASONS:
            return key
    return None


def reason_label(reason: str | None) -> str | None:
    """Return the full-sentence label for a normalised reason."""
    if reason is None:
        return None
    return _REASON_LABELS.get(reason)


def catalog_url(entity_id: str | None) -> str | None:
    """Return the relative catalog route for an entity id."""
    if not entity_id:
        return None
    return f"api/entities/{quote(entity_id, safe='')}"


@dataclass(frozen=True)
class CandidateMatch:
    """One ranked candidate behind a box's identity decision."""

    entity_id: str | None
    name: str
    score: float
    source: str
    threshold: float
    gate_met: bool
    accepted: bool

    def to_dict(self, entity_type: str | None = None) -> dict[str, Any]:
        """Serialize with allowlisted keys only (never a photo/reference)."""
        return {
            "entity_id": self.entity_id,
            "name": self.name,
            "score": _clean_float(self.score),
            "source": normalize_source(self.source),
            "source_label": source_label(normalize_source(self.source), entity_type),
            "threshold": _clean_float(self.threshold),
            "gate_met": bool(self.gate_met),
            "accepted": bool(self.accepted),
        }


@dataclass(frozen=True)
class BoxMatchExplanation:
    """The read-only explanation for one detection box.

    ``box_index=None`` is a whole-frame identity match (for example a face match)
    with no detection box behind it.
    """

    box_index: int | None
    label: str
    entity_type: str | None
    status: BoxStatus
    reason: str | None
    entity_id: str | None
    entity_name: str | None
    score: float | None
    source: str | None
    threshold: float | None
    threshold_met: bool
    margin_met: bool
    reference: str | None
    candidates: tuple[CandidateMatch, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        matched = self.status == "matched"
        reason = normalize_reason(self.reason) if not matched else None
        return {
            "box_index": self.box_index if isinstance(self.box_index, int) else None,
            "label": self.label,
            "entity_type": self.entity_type,
            "status": self.status,
            "reason": reason,
            "reason_label": reason_label(reason),
            "entity_id": self.entity_id,
            "entity_name": self.entity_name,
            "score": _clean_optional_float(self.score),
            "source": normalize_source(self.source) if self.source else None,
            "source_label": source_label(self.source, self.entity_type),
            "threshold": _clean_optional_float(self.threshold),
            "threshold_met": bool(self.threshold_met),
            "margin_met": bool(self.margin_met),
            # A rejected candidate never carries a photo, even if it is a saved
            # resident/pet/vehicle with a valid reference.
            "reference": _clean_reference(self.reference) if matched else None,
            "catalog_url": catalog_url(self.entity_id) if matched else None,
            "candidates": [
                candidate.to_dict(self.entity_type)
                for candidate in self.candidates[:MAX_CANDIDATES]
            ],
        }

    @classmethod
    def from_dict(cls, value: Any) -> BoxMatchExplanation | None:
        if not isinstance(value, Mapping):
            return None
        entity_id = _clean_id(value.get("entity_id"))
        entity_name = _clean_text(value.get("entity_name"))
        source = normalize_source(value.get("source")) if value.get("source") else None
        candidates: list[CandidateMatch] = []
        raw_candidates = value.get("candidates")
        if isinstance(raw_candidates, list):
            for raw in raw_candidates[:MAX_CANDIDATES]:
                candidate = _candidate_from_dict(raw)
                if candidate is not None:
                    candidates.append(candidate)
        status_value = value.get("status")
        if status_value in ("matched", "unknown"):
            status: BoxStatus = status_value
        else:
            status = "matched" if entity_id else "unknown"
        if status == "matched" and entity_id is None:
            status = "unknown"
        reason = None if status == "matched" else normalize_reason(value.get("reason"))
        box_index = value.get("box_index")
        if isinstance(box_index, bool) or not isinstance(box_index, int):
            box_index = None
        return cls(
            box_index=box_index,
            label=_clean_text(value.get("label"), limit=MAX_LABEL_LENGTH) or "object",
            entity_type=_clean_entity_type(value.get("entity_type")),
            status=status,
            reason=reason,
            entity_id=entity_id if status == "matched" else None,
            entity_name=entity_name if status == "matched" else None,
            score=_clean_optional_float(value.get("score")),
            source=source,
            threshold=_clean_optional_float(value.get("threshold")),
            threshold_met=bool(value.get("threshold_met", status == "matched")),
            margin_met=bool(value.get("margin_met", True)),
            reference=_clean_reference(value.get("reference")) if status == "matched" else None,
            candidates=tuple(candidates),
        )


def _candidate_from_dict(value: Any) -> CandidateMatch | None:
    if not isinstance(value, Mapping):
        return None
    entity_id = _clean_id(value.get("entity_id"))
    name = _clean_text(value.get("name")) or entity_id
    if name is None:
        return None
    return CandidateMatch(
        entity_id=entity_id,
        name=name,
        score=_clean_float(value.get("score")),
        source=normalize_source(value.get("source")),
        threshold=_clean_float(value.get("threshold")),
        gate_met=bool(value.get("gate_met")),
        accepted=bool(value.get("accepted")),
    )


def _status_for_boxes(boxes: Sequence[BoxMatchExplanation]) -> ExplanationStatus:
    if any(box.status == "matched" for box in boxes):
        return "matched"
    if boxes:
        return "unknown"
    return "not_applicable"


@dataclass(frozen=True)
class MatchExplanation:
    """The whole-event explanation: policy values plus per-box decisions."""

    status: ExplanationStatus
    min_confidence: float
    ambiguity_margin: float
    photo_threshold: float | None
    boxes: tuple[BoxMatchExplanation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize the allowlist-only public payload."""
        return {
            "version": EXPLANATION_VERSION,
            "status": self.status,
            "min_confidence": _clean_float(self.min_confidence),
            "ambiguity_margin": _clean_float(self.ambiguity_margin),
            "photo_threshold": _clean_optional_float(self.photo_threshold),
            "boxes": [box.to_dict() for box in self.boxes[:MAX_BOXES]],
        }

    @classmethod
    def from_dict(cls, value: Any) -> MatchExplanation | None:
        """Defang a stored/foreign explanation, dropping every disallowed value."""
        if not isinstance(value, Mapping):
            return None
        boxes: list[BoxMatchExplanation] = []
        raw_boxes = value.get("boxes")
        if isinstance(raw_boxes, list):
            for raw in raw_boxes[:MAX_BOXES]:
                box = BoxMatchExplanation.from_dict(raw)
                if box is not None:
                    boxes.append(box)
        status_value = value.get("status")
        if status_value in ("matched", "unknown", "not_applicable"):
            status: ExplanationStatus = status_value
            if status == "matched" and not any(box.status == "matched" for box in boxes):
                status = _status_for_boxes(boxes)
        else:
            status = _status_for_boxes(boxes)
        return cls(
            status=status,
            min_confidence=_clean_float(value.get("min_confidence"), default=0.0),
            ambiguity_margin=_clean_float(value.get("ambiguity_margin"), default=0.0),
            photo_threshold=_clean_optional_float(value.get("photo_threshold")),
            boxes=tuple(boxes),
        )


def _choose_box(current: BoxMatchExplanation, incoming: BoxMatchExplanation) -> BoxMatchExplanation:
    """Pick the box that must not be downgraded by an idempotent second pass."""
    if current.status == "matched" and incoming.status != "matched":
        return current
    if incoming.status == "matched" and current.status != "matched":
        return incoming
    if current.status == "matched" and incoming.status == "matched":
        if current.score is None and incoming.score is not None:
            return incoming
        return current
    if not current.candidates and incoming.candidates:
        return incoming
    return current


def record_explanation(
    metadata: dict[str, Any], incoming: MatchExplanation | None
) -> MatchExplanation | None:
    """Merge ``incoming`` into ``metadata['identity_match']`` idempotently.

    Boxes merge by ``(box_index, label)``; an existing matched box is never
    replaced by a later unknown/unscored one, and a second pass with a new box
    appends rather than duplicating. A ``not_applicable`` result with no existing
    explanation is not persisted — there is nothing to explain.
    """
    if not isinstance(metadata, dict) or incoming is None:
        return None
    existing = MatchExplanation.from_dict(metadata.get("identity_match"))
    if existing is None:
        if incoming.status == "not_applicable" and not incoming.boxes:
            return None
        merged = incoming
    else:
        boxes = list(existing.boxes)
        positions = {(box.box_index, box.label): index for index, box in enumerate(boxes)}
        for box in incoming.boxes:
            key = (box.box_index, box.label)
            position = positions.get(key)
            if position is None:
                positions[key] = len(boxes)
                boxes.append(box)
            else:
                boxes[position] = _choose_box(boxes[position], box)
        merged = MatchExplanation(
            status=_status_for_boxes(boxes),
            min_confidence=incoming.min_confidence,
            ambiguity_margin=incoming.ambiguity_margin,
            photo_threshold=incoming.photo_threshold,
            boxes=tuple(boxes[:MAX_BOXES]),
        )
    metadata["identity_match"] = merged.to_dict()
    return merged


def public_payload(value: Any) -> dict[str, Any] | None:
    """Return the sanitised public explanation for a stored metadata value."""
    parsed = MatchExplanation.from_dict(value)
    if parsed is None:
        return None
    return parsed.to_dict()


def frame_match_explanation(
    evidence: Sequence[EntityIdentityEvidence],
    *,
    entity_type: str = "resident",
    entity_id: str | None,
    entity_name: str | None,
    label: str = "person",
    min_confidence: float = 0.6,
    ambiguity_margin: float = 0.1,
    photo_threshold: float | None = None,
) -> MatchExplanation:
    """Build a boxless entry for an event-level identity match.

    The face-only fallback applies a resident name without a detection box, so
    this records the face score/source and the real policy values instead of
    fabricating a box. ``box_index`` is ``None``.
    """
    clean_type = _clean_entity_type(entity_type) or "resident"
    min_value = _clean_float(min_confidence)
    margin_value = _clean_float(ambiguity_margin)
    cleaned_id = _clean_id(entity_id)
    cleaned_name = _clean_text(entity_name)

    scores: list[tuple[float, str, str]] = []
    for item in evidence or ():
        if getattr(item, "entity_type", None) != clean_type:
            continue
        candidate_id = _clean_id(getattr(item, "entity_id", None))
        confidence = getattr(item, "confidence", None)
        if candidate_id is None or isinstance(confidence, bool):
            continue
        if not isinstance(confidence, (int, float)):
            continue
        entry_value = float(confidence)
        if not math.isfinite(entry_value):
            continue
        scores.append(
            (_clean_float(entry_value), candidate_id, normalize_source(getattr(item, "source", "")))
        )
    scores.sort(key=lambda entry: (-entry[0], entry[1]))

    candidates = tuple(
        CandidateMatch(
            entity_id=candidate_id,
            name=candidate_id,
            score=entry_score,
            source=entry_source,
            threshold=min_value,
            gate_met=entry_score >= min_value,
            accepted=cleaned_id is not None and candidate_id == cleaned_id,
        )
        for entry_score, candidate_id, entry_source in scores[:MAX_CANDIDATES]
    )

    winning = next((entry for entry in scores if cleaned_id and entry[1] == cleaned_id), None)
    top = scores[0] if scores else None
    winning_score: float | None = winning[0] if winning is not None else None
    winning_source: str | None = (
        winning[2] if winning is not None else ("face_embedding" if cleaned_id else None)
    )
    margin_met = True
    if winning_score is not None:
        others = [entry[0] for entry in scores if entry[1] != cleaned_id]
        if others:
            margin_met = (winning_score - max(others)) >= margin_value
    threshold_met = True if winning_score is None else winning_score >= min_value

    if cleaned_id is not None:
        status: BoxStatus = "matched"
        reason = None
        score: float | None = winning_score
        source: str | None = winning_source
    elif top is not None:
        status = "unknown"
        reason = "below_threshold" if top[0] < min_value else "no_evidence"
        score = top[0]
        source = top[2]
    else:
        status = "unknown"
        reason = "no_evidence"

    box = BoxMatchExplanation(
        box_index=None,
        label=_clean_text(label, limit=MAX_LABEL_LENGTH) or "person",
        entity_type=clean_type,
        status=status,
        reason=reason,
        entity_id=cleaned_id if status == "matched" else None,
        entity_name=cleaned_name if status == "matched" else None,
        score=score,
        source=source,
        threshold=min_value,
        threshold_met=threshold_met,
        margin_met=margin_met,
        reference=None,
        candidates=candidates,
    )
    boxes = (box,)
    return MatchExplanation(
        status=_status_for_boxes(boxes),
        min_confidence=min_value,
        ambiguity_margin=margin_value,
        photo_threshold=_clean_optional_float(photo_threshold),
        boxes=boxes,
    )
