"""Tests for the pure local-detection motion gate and dedupe selector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from lookout.domain.local_detection import (
    MotionGate,
    choose_dedupe_target,
    motion_threshold_for_sensitivity,
    resolve_detection_mode,
)
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel


def _event(
    event_id: str,
    at: datetime,
    *,
    native_event_id: str | None = None,
    local_candidate: bool = False,
) -> CameraEvent:
    metadata = {"local_candidate": True} if local_candidate else {}
    return CameraEvent(
        id=event_id,
        camera_id="cam",
        timestamp=at,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary=event_id,
        metadata=metadata,
        native_provider="wyze" if native_event_id else None,
        native_event_id=native_event_id,
    )


def test_motion_gate_requires_consecutive_frames_and_cooldown() -> None:
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    t0 = base
    t1 = base + timedelta(seconds=1)
    t2 = base + timedelta(seconds=2)
    t3 = base + timedelta(seconds=3)
    gate = MotionGate(threshold=0.1, min_frames=2, cooldown_seconds=30.0)

    assert gate.observe("cam", 0.5, at=t0) is False
    assert gate.observe("cam", 0.5, at=t1) is True
    assert gate.observe("cam", 0.0, at=t2) is False
    assert gate.observe("cam", 0.5, at=t3) is False
    assert gate.stats("cam")["suppressed_cooldown"] == 1

    after = t1 + timedelta(seconds=31)
    assert gate.observe("cam", 0.5, at=after) is False
    assert gate.observe("cam", 0.5, at=after + timedelta(seconds=1)) is True
    assert gate.stats("cam")["emitted"] == 2


def test_motion_gate_resets_streak_below_threshold() -> None:
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    gate = MotionGate(threshold=0.1, min_frames=3, cooldown_seconds=0.0)
    assert gate.observe("cam", 0.5, at=base) is False
    assert gate.observe("cam", 0.5, at=base + timedelta(seconds=1)) is False
    assert gate.observe("cam", 0.0, at=base + timedelta(seconds=2)) is False
    assert gate.observe("cam", 0.5, at=base + timedelta(seconds=3)) is False
    assert gate.observe("cam", 0.5, at=base + timedelta(seconds=4)) is False
    assert gate.observe("cam", 0.5, at=base + timedelta(seconds=5)) is True


def test_choose_dedupe_target_prefers_provider_event_for_local_candidate() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    provider_event = _event("provider", now, native_event_id="native-1")
    target = choose_dedupe_target([provider_event], at=now, window_seconds=60.0, source="local")
    assert target is provider_event


def test_choose_dedupe_target_adopts_local_event_for_provider() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    local_event = _event("local", now, local_candidate=True)
    target = choose_dedupe_target([local_event], at=now, window_seconds=60.0, source="provider")
    assert target is local_event


def test_choose_dedupe_target_ignores_outside_window_and_wrong_source() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    far = _event("far", now - timedelta(seconds=120), native_event_id="native-1")
    wrong = _event("wrong", now, local_candidate=True)
    assert choose_dedupe_target([far, wrong], at=now, window_seconds=60.0, source="local") is None


def test_detection_mode_resolution_prefers_explicit_override() -> None:
    assert resolve_detection_mode("local", global_local_enabled=False) == "local"
    assert resolve_detection_mode("cloud", global_local_enabled=True) == "cloud"
    assert resolve_detection_mode("both", global_local_enabled=False) == "both"
    assert resolve_detection_mode(None, global_local_enabled=False) == "cloud"
    assert resolve_detection_mode(None, global_local_enabled=True) == "both"


def test_motion_threshold_scales_with_camera_sensitivity() -> None:
    base = 0.02
    assert motion_threshold_for_sensitivity(0.5, base) == base
    assert motion_threshold_for_sensitivity(1.0, base) < base
    assert motion_threshold_for_sensitivity(0.0, base) > base
    assert motion_threshold_for_sensitivity(1.0, 0.0) == 0.0
    assert motion_threshold_for_sensitivity(0.0, 1.0) == 1.0
