"""Typed identity evidence for saved-entity recognition.

Evidence is a claim with a confidence score, never a prior: a single enrolled
entity is not a match, and a name found in image bytes is not recognition.

``box_index=None`` means the evidence may only be applied to a frame that
contains exactly one detection box of the claimed class. A provider that cannot
associate a face, pet, or vehicle with a specific box simply omits the index and
the matcher keeps the association conservative.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

EntityType = Literal["resident", "pet", "vehicle"]


@dataclass(frozen=True)
class EntityIdentityEvidence:
    """One recognition provider's claim that a class box is a saved entity."""

    entity_type: EntityType
    entity_id: str
    confidence: float
    box_index: int | None = None
    source: str = ""


def resident_evidence_from_matches(
    matches: Sequence[tuple[str, float]], *, source: str = "face_embedding"
) -> list[EntityIdentityEvidence]:
    """Map ``(resident_id, score)`` face matches to resident evidence.

    The face adapter returns ranked matches without box association, so the
    resulting evidence carries no ``box_index`` and is scoped conservatively by
    the matcher.
    """
    return [
        EntityIdentityEvidence(
            entity_type="resident",
            entity_id=resident_id,
            confidence=float(score),
            source=source,
        )
        for resident_id, score in matches
    ]
