"""Pure acoustic taxonomy resolution owned by the domain layer.

The YAMNet adapter only produces a label and a confidence; deciding whether that
label is an emergency, benign, or unknown sound is domain policy. Keeping the
taxonomy here lets ingestion and media enrichment share one resolver without the
domain importing an adapter.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from lookout.domain.models import EventCategory

logger = logging.getLogger(__name__)

__all__ = [
    "AcousticConfigLike",
    "DEFAULT_CONFIDENCE_THRESHOLD",
    "DEFAULT_SOUND_LABEL_CATEGORIES",
    "resolve_acoustic_category",
    "resolve_audio_classification_enabled",
]

DEFAULT_CONFIDENCE_THRESHOLD = 0.5

DEFAULT_SOUND_LABEL_CATEGORIES: dict[str, EventCategory | None] = {
    # Confident emergency labels escalate to an acoustic anomaly.
    "glass_break": EventCategory.ACOUSTIC_ANOMALY,
    "car_alarm": EventCategory.ACOUSTIC_ANOMALY,
    "smoke_alarm": EventCategory.ACOUSTIC_ANOMALY,
    "siren": EventCategory.ACOUSTIC_ANOMALY,
    "gunshot": EventCategory.ACOUSTIC_ANOMALY,
    "scream": EventCategory.ACOUSTIC_ANOMALY,
    # Benign / non-discriminating labels never set an acoustic category.
    "alarm": None,
    "other": None,
    "ambient": None,
    "silence": None,
    "doorbell": None,
    "speech": None,
    "bark": None,
    "dog_bark": None,
    "dog_whimper": None,
    "cat_meow": None,
}


class AcousticConfigLike(Protocol):
    """Config surface the acoustic mapper needs, without importing the config schema."""

    confidence_threshold: float
    sound_label_categories: dict[str, EventCategory | None]


def _find_camera(camera: Any, config: Any | None) -> Any | None:
    """Resolve a camera object from an object or an id without importing config."""
    if camera is None:
        return None
    if not isinstance(camera, str):
        return camera
    for candidate in getattr(config, "cameras", None) or []:
        if str(getattr(candidate, "id", "")) == camera:
            return candidate
    return None


def resolve_audio_classification_enabled(camera: Any, config: Any | None = None) -> bool:
    """Resolve the effective acoustic-classification switch for one camera.

    A per-camera ``audio_classification_enabled is False`` is an explicit veto;
    otherwise the global ``config.audio_classifier.enabled`` decides (default
    ``True``). ``camera`` may be a camera object or a camera id. This helper is
    duck-typed so the domain layer never imports the config schema, and it is
    independent of ``record_audio``.
    """
    target = _find_camera(camera, config)
    override = getattr(target, "audio_classification_enabled", None)
    if override is False:
        return False
    audio_config = getattr(config, "audio_classifier", None)
    return bool(getattr(audio_config, "enabled", True))


def resolve_acoustic_category(
    label: str,
    confidence: float,
    config: AcousticConfigLike | None = None,
) -> tuple[EventCategory | None, str | None]:
    """Map a classifier label to an event category, abstaining with an observable reason.

    Abstentions return ``(None, reason)`` where reason is one of ``low_confidence``,
    ``unmapped_label`` or ``benign_label``. This is the single place the acoustic
    taxonomy is resolved, shared by both ingestion and media enrichment.
    """
    threshold = config.confidence_threshold if config is not None else DEFAULT_CONFIDENCE_THRESHOLD
    taxonomy = (
        config.sound_label_categories if config is not None else DEFAULT_SOUND_LABEL_CATEGORIES
    )

    if confidence < threshold:
        reason = "low_confidence"
        logger.info(
            "Acoustic label '%s' abstained (%s): confidence %.2f < %.2f",
            label,
            reason,
            confidence,
            threshold,
        )
        return None, reason

    if label not in taxonomy:
        reason = "unmapped_label"
        logger.info("Acoustic label '%s' abstained (%s)", label, reason)
        return None, reason

    category = taxonomy[label]
    if category is None:
        reason = "benign_label"
        logger.info("Acoustic label '%s' abstained (%s)", label, reason)
        return None, reason

    return category, None
