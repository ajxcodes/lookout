"""Unified Entity Reference Catalog matcher across People, Pets, and Vehicles."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from lookout.config.schema import PetConfig, ResidentConfig, VehicleConfig
from lookout.domain.copy import entity_type_for_label
from lookout.domain.identity import EntityIdentityEvidence
from lookout.domain.match_explanation import (
    MAX_BOXES,
    MAX_CANDIDATES,
    BoxMatchExplanation,
    CandidateMatch,
    ExplanationStatus,
    MatchExplanation,
    frame_match_explanation,
    normalize_source,
    record_explanation,
)
from lookout.domain.models import BoundingBox, CameraEvent

logger = logging.getLogger(__name__)

_CLASS_TYPES = ("resident", "pet", "vehicle")
_PHOTO_TYPES = ("pet", "vehicle")


@dataclass(frozen=True)
class _Candidate:
    """One ranked identity candidate, keeping the source and reference hint."""

    score: float
    source: str
    reference: str | None = None


@dataclass(frozen=True)
class EntityMatchResult:
    """The legacy five-tuple plus the read-only explanation of the same decision."""

    annotated_boxes: list[BoundingBox]
    matched_names: list[str]
    resident_id: str | None
    pet_id: str | None
    vehicle_id: str | None
    explanation: MatchExplanation


class EntityCatalogMatcher:
    """Matches detected bounding boxes against enrolled people, pets, and vehicles.

    Identity is evidence-only. A single enrolled entity is never treated as a
    match, and catalog names are never recovered from image bytes. Recognition
    providers supply :class:`EntityIdentityEvidence`; a box is named only when
    catalog-backed evidence clears the confidence floor and beats the runner-up
    by the ambiguity margin.

    An optional ``photo_matcher`` (a
    :class:`~lookout.adapters.photo_recognition.PhotoRecognitionAdapter` or any
    duck-typed equivalent) contributes reference-photo scores as ordinary
    evidence. Those scores pass through the same ``min_confidence`` and
    ``ambiguity_margin`` gate, the singleton opt-in is never consulted for photo
    matching, and ``frame_bytes`` is used only to crop detection boxes for photo
    scoring — it is never searched for catalog text.
    """

    def __init__(
        self,
        residents: list[ResidentConfig] | None = None,
        pets: list[PetConfig] | None = None,
        vehicles: list[VehicleConfig] | None = None,
        allow_singleton_match: bool = False,
        min_confidence: float = 0.6,
        ambiguity_margin: float = 0.1,
        photo_matcher: Any | None = None,
    ) -> None:
        self.residents = residents or []
        self.pets = pets or []
        self.vehicles = vehicles or []
        self.allow_singleton_match = allow_singleton_match
        self.min_confidence = min_confidence
        self.ambiguity_margin = ambiguity_margin
        self.photo_matcher: Any = photo_matcher

    def register_vehicle(self, vehicle: VehicleConfig) -> None:
        """Register or update a vehicle profile."""
        self.vehicles = [v for v in self.vehicles if v.id != vehicle.id]
        self.vehicles.append(vehicle)

    def register_pet(self, pet: PetConfig) -> None:
        """Register or update a pet profile."""
        self.pets = [p for p in self.pets if p.id != pet.id]
        self.pets.append(pet)

    def register_resident(self, resident: ResidentConfig) -> None:
        """Register or update a resident profile."""
        self.residents = [r for r in self.residents if r.id != resident.id]
        self.residents.append(resident)

    def unregister_resident(self, resident_id: str) -> None:
        """Remove a resident reference from the matcher."""
        self.residents = [r for r in self.residents if r.id != resident_id]

    def unregister_pet(self, pet_id: str) -> None:
        """Remove a pet reference from the matcher."""
        self.pets = [p for p in self.pets if p.id != pet_id]

    def unregister_vehicle(self, vehicle_id: str) -> None:
        """Remove a vehicle reference from the matcher."""
        self.vehicles = [v for v in self.vehicles if v.id != vehicle_id]

    def _catalog(self, entity_type: str) -> list[ResidentConfig | PetConfig | VehicleConfig]:
        if entity_type == "resident":
            return list(self.residents)
        if entity_type == "pet":
            return list(self.pets)
        if entity_type == "vehicle":
            return list(self.vehicles)
        return []

    @staticmethod
    def _entry_by_id(
        catalog: Sequence[ResidentConfig | PetConfig | VehicleConfig], entity_id: str
    ) -> ResidentConfig | PetConfig | VehicleConfig | None:
        return next((entry for entry in catalog if entry.id == entity_id), None)

    @staticmethod
    def _entry_by_name(
        catalog: Sequence[ResidentConfig | PetConfig | VehicleConfig], entity_name: str
    ) -> ResidentConfig | PetConfig | VehicleConfig | None:
        return next((entry for entry in catalog if entry.name == entity_name), None)

    def _applicable_candidates(
        self,
        boxes: list[BoundingBox],
        box_types: list[str | None],
        evidence: Sequence[EntityIdentityEvidence],
    ) -> dict[int, dict[str, _Candidate]]:
        """Return per-box candidates, honoring the evidence targeting rules."""
        indices_by_type: dict[str, list[int]] = {class_type: [] for class_type in _CLASS_TYPES}
        for index, box_type in enumerate(box_types):
            if box_type in indices_by_type:
                indices_by_type[box_type].append(index)

        candidates: dict[int, dict[str, _Candidate]] = {}
        for item in evidence:
            if item.entity_type not in _CLASS_TYPES:
                continue
            catalog = self._catalog(item.entity_type)
            if self._entry_by_id(catalog, item.entity_id) is None:
                continue
            if not isinstance(item.confidence, (int, float)) or math.isnan(item.confidence):
                continue

            if item.box_index is not None:
                index = item.box_index
                if 0 <= index < len(boxes) and box_types[index] == item.entity_type:
                    target_indices = [index]
                else:
                    target_indices = []
            else:
                class_indices = indices_by_type[item.entity_type]
                target_indices = class_indices if len(class_indices) == 1 else []

            source = normalize_source(getattr(item, "source", ""))
            for index in target_indices:
                per_box = candidates.setdefault(index, {})
                confidence = float(item.confidence)
                existing = per_box.get(item.entity_id)
                if existing is None or confidence > existing.score:
                    per_box[item.entity_id] = _Candidate(score=confidence, source=source)
        return candidates

    def _photo_threshold(self) -> float | None:
        """Return the configured reference-photo floor, if a matcher is wired."""
        if self.photo_matcher is None:
            return None
        value = getattr(self.photo_matcher, "min_similarity", None)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        return min(1.0, max(0.0, number))

    @staticmethod
    def _candidate_threshold(
        source: str, effective_min: float, photo_threshold: float | None
    ) -> float:
        """Return the binding floor for one candidate's evidence source."""
        if source == "reference_photo" and photo_threshold is not None:
            return max(effective_min, photo_threshold)
        return effective_min

    @staticmethod
    def _detail_reference(
        details: dict[int, dict[str, Any]], index: int, entity_id: str, fallback: Any
    ) -> str | None:
        detail = details.get(index, {}).get(entity_id) if isinstance(details, dict) else None
        if detail is None:
            detail = fallback
        reference = getattr(detail, "reference", None) if detail is not None else None
        return reference if isinstance(reference, str) else None

    def _merge_photo_candidates(
        self,
        candidates: dict[int, dict[str, _Candidate]],
        evaluated: dict[int, dict[str, _Candidate]],
        boxes: list[BoundingBox],
        box_types: list[str | None],
        frame_bytes: bytes,
        *,
        camera_id: str | None = None,
    ) -> None:
        """Merge validated reference-photo scores into the per-box candidate map.

        The gated scores are the only ones that may name a box. ``evaluated``
        additionally keeps below-gate scores for the read-only explanation.
        """
        if self.photo_matcher is None:
            return
        report_evaluated: dict[int, dict[str, Any]] = {}
        detailed = getattr(self.photo_matcher, "match_boxes_detailed", None)
        if callable(detailed):
            try:
                try:
                    report = detailed(
                        boxes,
                        box_types,
                        frame_bytes,
                        pets=self.pets,
                        vehicles=self.vehicles,
                        camera_id=camera_id,
                    )
                except TypeError:
                    report = detailed(
                        boxes,
                        box_types,
                        frame_bytes,
                        pets=self.pets,
                        vehicles=self.vehicles,
                    )
            except Exception:  # noqa: BLE001 - photo matching is best effort
                logger.debug("Photo matcher failed", exc_info=True)
                return
            photo_scores = getattr(report, "matches", None)
            raw_evaluated = getattr(report, "evaluated", None)
            if isinstance(raw_evaluated, dict):
                report_evaluated = raw_evaluated
        else:
            try:
                try:
                    photo_scores = self.photo_matcher.match_boxes(
                        boxes,
                        box_types,
                        frame_bytes,
                        pets=self.pets,
                        vehicles=self.vehicles,
                        camera_id=camera_id,
                    )
                except TypeError:
                    photo_scores = self.photo_matcher.match_boxes(
                        boxes,
                        box_types,
                        frame_bytes,
                        pets=self.pets,
                        vehicles=self.vehicles,
                    )
            except Exception:  # noqa: BLE001 - photo matching is best effort
                logger.debug("Photo matcher failed", exc_info=True)
                return
        if not isinstance(photo_scores, dict):
            return

        for index, scores in photo_scores.items():
            if not isinstance(index, int) or not 0 <= index < len(boxes):
                continue
            box_type = box_types[index]
            if box_type not in _PHOTO_TYPES:
                continue
            if not isinstance(scores, dict):
                continue
            catalog = self._catalog(box_type)
            valid_ids = {entry.id for entry in catalog}
            per_box = candidates.setdefault(index, {})
            for entity_id, raw_score in scores.items():
                if entity_id not in valid_ids:
                    continue
                detail = raw_score
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                    value = float(raw_score)
                else:
                    nested = getattr(raw_score, "score", None)
                    if isinstance(nested, bool) or not isinstance(nested, (int, float)):
                        continue
                    value = float(nested)
                if not math.isfinite(value):
                    continue
                reference = self._detail_reference(report_evaluated, index, entity_id, detail)
                existing = per_box.get(entity_id)
                if existing is None or value > existing.score:
                    per_box[entity_id] = _Candidate(
                        score=value,
                        source="reference_photo",
                        reference=reference,
                    )

        for index, per_entity in report_evaluated.items():
            if not isinstance(index, int) or not 0 <= index < len(boxes):
                continue
            box_type = box_types[index]
            if box_type not in _PHOTO_TYPES or not isinstance(per_entity, dict):
                continue
            catalog = self._catalog(box_type)
            valid_ids = {entry.id for entry in catalog}
            eval_box = evaluated.setdefault(index, {})
            for entity_id, match in per_entity.items():
                if entity_id not in valid_ids:
                    continue
                raw_value = getattr(match, "score", match)
                if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
                    continue
                number = float(raw_value)
                if not math.isfinite(number):
                    continue
                reference = getattr(match, "reference", None)
                eval_box[entity_id] = _Candidate(
                    score=number,
                    source="reference_photo",
                    reference=reference if isinstance(reference, str) else None,
                )

    def _rejection_reason(
        self,
        box_type: str,
        catalog: Sequence[ResidentConfig | PetConfig | VehicleConfig],
        unscoped: set[str],
        ranked: list[tuple[str, _Candidate]],
        effective_min: float,
        effective_margin: float,
        photo_threshold: float | None,
    ) -> str:
        """Name why an unannotated class box was not named, in plan order."""
        if not catalog:
            return "no_catalog"
        if (
            box_type in _PHOTO_TYPES
            and any(entry.enrolled_photos for entry in catalog)
            and self.photo_matcher is not None
            and getattr(self.photo_matcher, "available", True) is False
        ):
            return "photo_unavailable"
        if box_type in unscoped:
            return "unscoped_evidence"
        if not ranked:
            return "no_evidence"
        top = ranked[0][1]
        threshold = self._candidate_threshold(top.source, effective_min, photo_threshold)
        if top.score < threshold:
            return "below_threshold"
        runner_up = ranked[1][1].score if len(ranked) > 1 else None
        if runner_up is not None and (top.score - runner_up) < effective_margin:
            return "ambiguous"
        return "no_evidence"

    def _build_explanation(
        self,
        annotated_boxes: list[BoundingBox],
        box_types: list[str | None],
        candidates: dict[int, dict[str, _Candidate]],
        evaluated: dict[int, dict[str, _Candidate]],
        evidence: Sequence[EntityIdentityEvidence],
        effective_min: float,
        effective_margin: float,
        photo_threshold: float | None,
    ) -> MatchExplanation:
        """Project the decision inputs into an allowlisted explanation."""
        counts = {
            class_type: sum(1 for box_type in box_types if box_type == class_type)
            for class_type in _CLASS_TYPES
        }
        unscoped: set[str] = {
            item.entity_type
            for item in evidence
            if item.entity_type in _CLASS_TYPES
            and item.box_index is None
            and counts.get(item.entity_type, 0) > 1
        }

        boxes: list[BoxMatchExplanation] = []
        for index, box in enumerate(annotated_boxes):
            if len(boxes) >= MAX_BOXES:
                break
            box_type = box_types[index] if index < len(box_types) else None
            if box_type not in _CLASS_TYPES:
                continue
            catalog = self._catalog(box_type)
            decision = candidates.get(index, {})
            extras = evaluated.get(index, {})
            merged: dict[str, _Candidate] = dict(extras)
            merged.update(decision)
            ranked = sorted(merged.items(), key=lambda item: (-item[1].score, item[0]))
            resolved = (
                self._entry_by_id(catalog, box.entity_id) if box.entity_id is not None else None
            )

            rows: list[CandidateMatch] = []
            for entity_id, candidate in ranked[:MAX_CANDIDATES]:
                entry = self._entry_by_id(catalog, entity_id)
                threshold = self._candidate_threshold(
                    candidate.source, effective_min, photo_threshold
                )
                rows.append(
                    CandidateMatch(
                        entity_id=entity_id,
                        name=entry.name if entry is not None else entity_id,
                        score=candidate.score,
                        source=candidate.source,
                        threshold=threshold,
                        gate_met=candidate.score >= threshold,
                        accepted=resolved is not None and entity_id == resolved.id,
                    )
                )

            if resolved is not None:
                winning = merged.get(resolved.id)
                source = winning.source if winning is not None else "catalog"
                score = winning.score if winning is not None else None
                threshold = self._candidate_threshold(source, effective_min, photo_threshold)
                others = [candidate.score for eid, candidate in ranked if eid != resolved.id]
                boxes.append(
                    BoxMatchExplanation(
                        box_index=index,
                        label=box.label,
                        entity_type=box_type,
                        status="matched",
                        reason=None,
                        entity_id=resolved.id,
                        entity_name=resolved.name,
                        score=score,
                        source=source,
                        threshold=threshold,
                        threshold_met=True if score is None else score >= threshold,
                        margin_met=(
                            True
                            if score is None or not others
                            else (score - max(others)) >= effective_margin
                        ),
                        reference=winning.reference if winning is not None else None,
                        candidates=tuple(rows),
                    )
                )
                continue

            top = ranked[0][1] if ranked else None
            threshold = (
                self._candidate_threshold(top.source, effective_min, photo_threshold)
                if top is not None
                else effective_min
            )
            runner_up = ranked[1][1].score if len(ranked) > 1 else None
            boxes.append(
                BoxMatchExplanation(
                    box_index=index,
                    label=box.label,
                    entity_type=box_type,
                    status="unknown",
                    reason=self._rejection_reason(
                        box_type,
                        catalog,
                        unscoped,
                        ranked,
                        effective_min,
                        effective_margin,
                        photo_threshold,
                    ),
                    entity_id=None,
                    entity_name=None,
                    score=top.score if top is not None else None,
                    source=top.source if top is not None else None,
                    threshold=threshold,
                    threshold_met=bool(top is not None and top.score >= threshold),
                    margin_met=(
                        True
                        if top is None or runner_up is None
                        else (top.score - runner_up) >= effective_margin
                    ),
                    # No photo for a rejected candidate, ever.
                    reference=None,
                    candidates=tuple(rows),
                )
            )

        status: ExplanationStatus = (
            "matched"
            if any(box.status == "matched" for box in boxes)
            else ("unknown" if boxes else "not_applicable")
        )
        return MatchExplanation(
            status=status,
            min_confidence=effective_min,
            ambiguity_margin=effective_margin,
            photo_threshold=photo_threshold,
            boxes=tuple(boxes),
        )

    def match_entities_detailed(
        self,
        boxes: list[BoundingBox],
        frame_bytes: bytes | None = None,
        *,
        evidence: Sequence[EntityIdentityEvidence] | None = None,
        allow_singleton_match: bool | None = None,
        min_confidence: float | None = None,
        ambiguity_margin: float | None = None,
        camera_id: str | None = None,
    ) -> EntityMatchResult:
        """Match boxes and return the decision plus its read-only explanation.

        The decision code is the single source of truth: the legacy
        :meth:`match_entities_for_boxes` delegates here and returns the same
        five-tuple it always did.
        """
        effective_singleton = (
            self.allow_singleton_match if allow_singleton_match is None else allow_singleton_match
        )
        effective_min = self.min_confidence if min_confidence is None else min_confidence
        effective_margin = self.ambiguity_margin if ambiguity_margin is None else ambiguity_margin
        evidence_items = tuple(evidence or ())
        photo_threshold = self._photo_threshold()

        box_types = [entity_type_for_label(box.label) for box in boxes]
        candidates = self._applicable_candidates(boxes, box_types, evidence_items)
        evaluated: dict[int, dict[str, _Candidate]] = {}
        if self.photo_matcher is not None and frame_bytes:
            self._merge_photo_candidates(
                candidates, evaluated, boxes, box_types, frame_bytes, camera_id=camera_id
            )

        annotated_boxes: list[BoundingBox] = []
        supports: list[tuple[str, str, float]] = []

        for index, box in enumerate(boxes):
            box_type = box_types[index]
            entity_id = box.entity_id
            entity_name = box.entity_name
            annotated = entity_id is not None or entity_name is not None
            support_confidence = float(box.confidence)

            per_box = candidates.get(index, {})
            if not annotated and per_box:
                ranked = sorted(per_box.items(), key=lambda item: (-item[1].score, item[0]))
                top_id, top_candidate = ranked[0]
                top_confidence = top_candidate.score
                runner_up = ranked[1][1].score if len(ranked) > 1 else None
                ambiguous = runner_up is not None and top_confidence - runner_up < effective_margin
                if top_confidence >= effective_min and not ambiguous:
                    catalog = self._catalog(box_type) if box_type in _CLASS_TYPES else []
                    entry = self._entry_by_id(catalog, top_id)
                    if entry is not None:
                        entity_id = entry.id
                        entity_name = entry.name
                        support_confidence = top_confidence
            elif not annotated and not per_box and effective_singleton and box_type in _CLASS_TYPES:
                catalog = self._catalog(box_type)
                if len(catalog) == 1:
                    entry = catalog[0]
                    entity_id = entry.id
                    entity_name = entry.name
                    support_confidence = 0.0

            if box_type in _CLASS_TYPES:
                catalog = self._catalog(box_type)
                resolved: ResidentConfig | PetConfig | VehicleConfig | None = None
                if entity_id is not None:
                    resolved = self._entry_by_id(catalog, entity_id)
                if resolved is None and entity_name is not None:
                    resolved = self._entry_by_name(catalog, entity_name)
                if resolved is not None:
                    entity_id = resolved.id
                    entity_name = resolved.name
                    supports.append((box_type, resolved.id, support_confidence))
                else:
                    # Catalog authority: a foreign or stale pre-annotation must
                    # not reach event copy, typed badges, or story prose.
                    entity_id = None
                    entity_name = None

            annotated_boxes.append(
                BoundingBox(
                    label=box.label,
                    confidence=box.confidence,
                    x_min=box.x_min,
                    y_min=box.y_min,
                    x_max=box.x_max,
                    y_max=box.y_max,
                    entity_id=entity_id,
                    entity_name=entity_name,
                )
            )

        matched_names: list[str] = []
        for box in annotated_boxes:
            box_type = entity_type_for_label(box.label)
            if box_type not in _CLASS_TYPES:
                continue
            catalog = self._catalog(box_type)
            resolved = None
            if box.entity_id is not None:
                resolved = self._entry_by_id(catalog, box.entity_id)
            if resolved is None and box.entity_name is not None:
                resolved = self._entry_by_name(catalog, box.entity_name)
            if resolved is not None and resolved.name not in matched_names:
                matched_names.append(resolved.name)

        found: dict[str, str] = {}
        found_support: dict[str, tuple[float, str]] = {}
        for box_type, entity_id, confidence in supports:
            current = found_support.get(box_type)
            if current is None or (-confidence, entity_id) < (-current[0], current[1]):
                found_support[box_type] = (confidence, entity_id)
                found[box_type] = entity_id

        explanation = self._build_explanation(
            annotated_boxes,
            box_types,
            candidates,
            evaluated,
            evidence_items,
            effective_min,
            effective_margin,
            photo_threshold,
        )
        return EntityMatchResult(
            annotated_boxes=annotated_boxes,
            matched_names=matched_names,
            resident_id=found.get("resident"),
            pet_id=found.get("pet"),
            vehicle_id=found.get("vehicle"),
            explanation=explanation,
        )

    def match_entities_for_boxes(
        self,
        boxes: list[BoundingBox],
        frame_bytes: bytes | None = None,
        *,
        evidence: Sequence[EntityIdentityEvidence] | None = None,
        allow_singleton_match: bool | None = None,
        min_confidence: float | None = None,
        ambiguity_margin: float | None = None,
        camera_id: str | None = None,
    ) -> tuple[list[BoundingBox], list[str], str | None, str | None, str | None]:
        """Match bounding boxes against enrolled entities using identity evidence.

        ``frame_bytes`` is used only to crop detection boxes for reference-photo
        scoring when a ``photo_matcher`` is configured; image bytes are never
        searched for catalog text. Photo scores pass through the same threshold
        and ambiguity gate as every other evidence provider.

        ``allow_singleton_match`` defaults to the constructor policy. ``True`` is
        an explicit operator opt-in for deployments with no recognition model;
        it is a prior, not recognition, and never overrides ambiguous or
        low-confidence evidence. Photo matching never consults this opt-in.

        Returns:
            (annotated_boxes, matched_entity_names, resident_id, pet_id, vehicle_id)
        """
        result = self.match_entities_detailed(
            boxes,
            frame_bytes=frame_bytes,
            evidence=evidence,
            allow_singleton_match=allow_singleton_match,
            min_confidence=min_confidence,
            ambiguity_margin=ambiguity_margin,
            camera_id=camera_id,
        )
        return (
            result.annotated_boxes,
            result.matched_names,
            result.resident_id,
            result.pet_id,
            result.vehicle_id,
        )

    def _catalog_name(self, entity_type: str, entity_id: str) -> str | None:
        entry = self._entry_by_id(self._catalog(entity_type), entity_id)
        return entry.name if entry is not None else None

    def annotate_event(
        self,
        event: CameraEvent,
        frame_bytes: bytes | None = None,
        *,
        evidence: Sequence[EntityIdentityEvidence] | None = None,
    ) -> CameraEvent:
        """Annotate event and its bounding boxes with matched catalog entity names."""
        result = self.match_entities_detailed(
            event.metrics.bounding_boxes,
            frame_bytes=frame_bytes,
            evidence=evidence,
        )
        event.metrics.bounding_boxes = result.annotated_boxes

        # Combine any existing matched_entities with new ones
        all_matched = list(dict.fromkeys(event.matched_entities + result.matched_names))
        event.matched_entities = all_matched
        event.metrics.tracked_entities = list(all_matched)

        if result.resident_id and not event.resident_id:
            event.resident_id = result.resident_id
        if result.pet_id and not event.pet_id:
            event.pet_id = result.pet_id
        if result.vehicle_id and not event.vehicle_id:
            event.vehicle_id = result.vehicle_id

        record_explanation(event.metadata, result.explanation)

        # A face-only (or otherwise boxless) event-level identity still deserves
        # an explanation. Only append when no detection box represents the id.
        boxes = result.annotated_boxes
        for entity_type, entity_id, label in (
            ("resident", event.resident_id, "person"),
            ("pet", event.pet_id, "pet"),
            ("vehicle", event.vehicle_id, "vehicle"),
        ):
            if not entity_id:
                continue
            if any(box.entity_id == entity_id for box in boxes):
                continue
            frame_entry = frame_match_explanation(
                tuple(evidence or ()),
                entity_type=entity_type,
                entity_id=entity_id,
                entity_name=self._catalog_name(entity_type, entity_id),
                label=label,
                min_confidence=self.min_confidence,
                ambiguity_margin=self.ambiguity_margin,
                photo_threshold=self._photo_threshold(),
            )
            if frame_entry.boxes and frame_entry.boxes[0].status == "matched":
                record_explanation(event.metadata, frame_entry)

        return event
