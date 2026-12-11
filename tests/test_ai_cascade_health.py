"""Cascade availability health: degradation, recovery, rate limiting, redaction."""

from __future__ import annotations

import json
import logging

import pytest

from lookout.adapters.ai_cascade import (
    CascadeVisionAdapter,
    OfflineVisionFallbackProvider,
)
from lookout.config.schema import CascadeConfig
from lookout.domain.models import DetectionMetrics, EventCategory, InferenceProvenance

_AUTO_TIERS = ["ollama", "gemini", "offline"]


class _Dead:
    def __init__(self, message: str = "connect failed") -> None:
        self.message = message

    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        raise RuntimeError(self.message)


class _Good:
    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        return (
            EventCategory.VEHICLE,
            DetectionMetrics(confidence=0.9),
            InferenceProvenance(
                provider=self.provider,
                model_name="stub",
                latency_ms=1.0,
                confidence=0.9,
            ),
        )


class _Flaky:
    def __init__(self) -> None:
        self.failing = True

    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        if self.failing:
            raise RuntimeError("connect failed")
        return (
            EventCategory.VEHICLE,
            DetectionMetrics(confidence=0.9),
            InferenceProvenance(
                provider="ollama", model_name="moondream", latency_ms=1.0, confidence=0.9
            ),
        )


class _AbstainingLocalEdge:
    def __init__(self, reason: str) -> None:
        self.reason = reason

    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        return (
            EventCategory.ABSTAINED,
            DetectionMetrics(confidence=0.5),
            InferenceProvenance(
                provider="local_edge",
                model_name="yolov8n-onnx",
                latency_ms=1.0,
                confidence=0.5,
                abstain_reason=self.reason,
            ),
        )


@pytest.mark.asyncio
async def test_adapter_health_reports_failed_tiers_and_offline_serving() -> None:
    """TR-1: one failed cloud tier degrades the cascade and serves offline."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["ollama", "offline"]),
        providers={"ollama": _Dead(), "offline": OfflineVisionFallbackProvider()},
    )

    await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert health["degraded"] is True
    assert health["degraded_tiers"] == ["ollama"]
    assert health["serving_tier"] == "offline"


@pytest.mark.asyncio
async def test_tier_success_recovers_degraded_health() -> None:
    """TR-2: the next accepted tier result clears degradation."""
    provider = _Flaky()
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["ollama", "offline"]),
        providers={"ollama": provider, "offline": OfflineVisionFallbackProvider()},
    )

    await adapter.analyze_scene(b"frame")
    assert adapter.health()["degraded"] is True

    provider.failing = False
    await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert health["degraded"] is False
    assert health["last_success_tier"] == "ollama"
    assert health["tiers"]["ollama"]["consecutive_failures"] == 0


@pytest.mark.asyncio
async def test_partial_degradation_names_only_failing_tiers() -> None:
    """TR-3: only the failing tier is degraded when a later tier succeeds."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=_AUTO_TIERS),
        providers={
            "ollama": _Dead(),
            "gemini": _Good("gemini"),
            "offline": OfflineVisionFallbackProvider(),
        },
    )

    await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert health["degraded"] is True
    assert health["degraded_tiers"] == ["ollama"]
    assert health["serving_tier"] == "gemini"


@pytest.mark.asyncio
async def test_intentional_off_mode_reports_healthy() -> None:
    """TR-4: the intentional off mode never nags about disabled cloud tiers."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=_AUTO_TIERS),
        providers={
            "ollama": _Dead(),
            "gemini": _Dead(),
            "offline": OfflineVisionFallbackProvider(),
        },
    )

    await adapter.analyze_scene(b"frame")
    adapter.set_runtime_mode("off")
    health = adapter.health()

    assert health["degraded"] is False
    assert set(health["tiers"]) == {"offline"}


@pytest.mark.asyncio
async def test_unavailable_local_edge_falls_through_to_offline() -> None:
    """TR-5: an unavailable local detector cascades at the abstain confidence."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["local_edge", "offline"]),
        providers={
            "local_edge": _AbstainingLocalEdge("model_not_found"),
            "offline": OfflineVisionFallbackProvider(),
        },
    )

    _, _, provenance = await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert provenance.provider == "offline_fallback"
    assert health["degraded"] is True
    assert "local_edge" in health["degraded_tiers"]


@pytest.mark.asyncio
async def test_local_edge_no_detections_stays_terminal() -> None:
    """TR-6: a genuine no-detection abstention stays a local result."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["local_edge", "offline"]),
        providers={
            "local_edge": _AbstainingLocalEdge("no_detections"),
            "offline": OfflineVisionFallbackProvider(),
        },
    )

    _, _, provenance = await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert provenance.provider == "local_edge"
    assert health["degraded"] is False


@pytest.mark.asyncio
async def test_cascade_failure_warnings_are_rate_limited_per_tier(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-7: repeated tier failures warn once per alert interval."""
    now = [0.0]
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["ollama", "offline"]),
        providers={"ollama": _Dead(), "offline": OfflineVisionFallbackProvider()},
        alert_interval_seconds=3600.0,
        clock=lambda: now[0],
    )

    caplog.set_level(logging.WARNING, logger="lookout.adapters.ai_cascade")
    for _ in range(3):
        await adapter.analyze_scene(b"frame")
    warnings = [m for m in caplog.messages if "Cascade tier 'ollama' unavailable" in m]
    assert len(warnings) == 1

    now[0] = 3601.0
    await adapter.analyze_scene(b"frame")
    warnings = [m for m in caplog.messages if "Cascade tier 'ollama' unavailable" in m]
    assert len(warnings) == 2


@pytest.mark.asyncio
async def test_cascade_health_redacts_credentials_in_tier_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-8: tier errors and their warnings never leak credentials."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["ollama", "offline"]),
        providers={
            "ollama": _Dead("POST https://api.example/v1?key=SECRET failed"),
            "offline": OfflineVisionFallbackProvider(),
        },
    )

    caplog.set_level(logging.WARNING, logger="lookout.adapters.ai_cascade")
    await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert "SECRET" not in json.dumps(health)
    assert "[redacted]" in health["tiers"]["ollama"]["last_error"]
    assert "SECRET" not in caplog.text
