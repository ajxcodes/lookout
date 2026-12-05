"""Unit tests for the domain-owned acoustic taxonomy resolver."""

from lookout.config.schema import AudioClassifierConfig
from lookout.domain.acoustic import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    DEFAULT_SOUND_LABEL_CATEGORIES,
    resolve_acoustic_category,
)
from lookout.domain.models import EventCategory


def test_resolve_acoustic_category_uses_domain_defaults() -> None:
    """TR-208: emergency labels escalate with the domain defaults when no config is given."""
    category, reason = resolve_acoustic_category("smoke_alarm", 0.9)
    assert category == EventCategory.ACOUSTIC_ANOMALY
    assert reason is None


def test_domain_defaults_match_the_config_schema_defaults() -> None:
    """The config schema takes its defaults from the domain taxonomy."""
    config = AudioClassifierConfig()
    assert config.confidence_threshold == DEFAULT_CONFIDENCE_THRESHOLD
    assert config.sound_label_categories == DEFAULT_SOUND_LABEL_CATEGORIES


def test_resolve_acoustic_category_abstains_below_threshold() -> None:
    category, reason = resolve_acoustic_category("smoke_alarm", 0.1)
    assert category is None
    assert reason == "low_confidence"


def test_resolve_acoustic_category_abstains_for_unmapped_label() -> None:
    category, reason = resolve_acoustic_category("not_a_known_label", 0.9)
    assert category is None
    assert reason == "unmapped_label"


def test_resolve_acoustic_category_treats_null_mapping_as_benign() -> None:
    category, reason = resolve_acoustic_category("dog_bark", 0.9)
    assert category is None
    assert reason == "benign_label"


def test_resolve_acoustic_category_honors_a_config_override() -> None:
    config = AudioClassifierConfig(
        confidence_threshold=0.95,
        sound_label_categories={"car_alarm": EventCategory.SECURITY_INTRUSION},
    )
    assert resolve_acoustic_category("car_alarm", 0.9, config) == (None, "low_confidence")
    assert resolve_acoustic_category("car_alarm", 0.99, config) == (
        EventCategory.SECURITY_INTRUSION,
        None,
    )
    assert resolve_acoustic_category("smoke_alarm", 0.99, config) == (None, "unmapped_label")
