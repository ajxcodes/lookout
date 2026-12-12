"""Unified Entity Reference Catalog matcher across People, Pets, and Vehicles."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from typing import Any

from lookout.config.schema import PetConfig, ResidentConfig, VehicleConfig
from lookout.domain.copy import entity_type_for_label
from lookout.domain.identity import EntityIdentityEvidence
from lookout.domain.models import BoundingBox, CameraEvent

logger = logging.getLogger(__name__)

_CLASS_TYPES = ("resident", "pet", "vehicle")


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
    ) -> dict[int, dict[str, float]]:
        """Return per-box candidates, honoring the evidence targeting rules."""
        indices_by_type: dict[str, list[int]] = {class_type: [] for class_type in _CLASS_TYPES}
        for index, box_type in enumerate(box_types):
            if box_type in indices_by_type:
                indices_by_type[box_type].append(index)

        candidates: dict[int, dict[str, float]] = {}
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

            for index in target_indices:
                per_box = candidates.setdefault(index, {})
                confidence = float(item.confidence)
                per_box[item.entity_id] = max(per_box.get(item.entity_id, 0.0), confidence)
        return candidates

    def _merge_photo_candidates(
        self,
        candidates: dict[int, dict[str, float]],
        boxes: list[BoundingBox],
        box_types: list[str | None],
        frame_bytes: bytes,
    ) -> None:
        """Merge validated reference-photo scores into the per-box candidate map."""
        try:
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
            if box_type not in ("pet", "vehicle"):
                continue
            if not isinstance(scores, dict):
                continue
            catalog = self._catalog(box_type)
            valid_ids = {entry.id for entry in catalog}
            per_box = candidates.setdefault(index, {})
            for entity_id, score in scores.items():
                if entity_id not in valid_ids:
                    continue
                if isinstance(score, bool) or not isinstance(score, (int, float)):
                    continue
                value = float(score)
                if not math.isfinite(value):
                    continue
                per_box[entity_id] = max(per_box.get(entity_id, 0.0), value)

    def match_entities_for_boxes(
        self,
        boxes: list[BoundingBox],
        frame_bytes: bytes | None = None,
        *,
        evidence: Sequence[EntityIdentityEvidence] | None = None,
        allow_singleton_match: bool | None = None,
        min_confidence: float | None = None,
        ambiguity_margin: float | None = None,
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
        effective_singleton = (
            self.allow_singleton_match if allow_singleton_match is None else allow_singleton_match
        )
        effective_min = self.min_confidence if min_confidence is None else min_confidence
        effective_margin = self.ambiguity_margin if ambiguity_margin is None else ambiguity_margin

        box_types = [entity_type_for_label(box.label) for box in boxes]
        candidates = self._applicable_candidates(boxes, box_types, evidence or ())
        if self.photo_matcher is not None and frame_bytes:
            self._merge_photo_candidates(candidates, boxes, box_types, frame_bytes)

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
                ranked = sorted(per_box.items(), key=lambda item: (-item[1], item[0]))
                top_id, top_confidence = ranked[0]
                runner_up = ranked[1][1] if len(ranked) > 1 else None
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

        return (
            annotated_boxes,
            matched_names,
            found.get("resident"),
            found.get("pet"),
            found.get("vehicle"),
        )

    def annotate_event(
        self,
        event: CameraEvent,
        frame_bytes: bytes | None = None,
        *,
        evidence: Sequence[EntityIdentityEvidence] | None = None,
    ) -> CameraEvent:
        """Annotate event and its bounding boxes with matched catalog entity names."""
        boxes, names, res_id, pet_id, veh_id = self.match_entities_for_boxes(
            event.metrics.bounding_boxes,
            frame_bytes=frame_bytes,
            evidence=evidence,
        )
        event.metrics.bounding_boxes = boxes

        # Combine any existing matched_entities with new ones
        all_matched = list(dict.fromkeys(event.matched_entities + names))
        event.matched_entities = all_matched
        event.metrics.tracked_entities = list(all_matched)

        if res_id and not event.resident_id:
            event.resident_id = res_id
        if pet_id and not event.pet_id:
            event.pet_id = pet_id
        if veh_id and not event.vehicle_id:
            event.vehicle_id = veh_id

        return event
