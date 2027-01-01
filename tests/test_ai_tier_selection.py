"""Regression tests for local-first cascade tier selection and VLM summary preservation."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from lookout.adapters.ai_cascade import (
    CascadeVisionAdapter,
    GeminiVisionProvider,
    OllamaVisionProvider,
    OpenCodeVisionProvider,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.sqlite.repository import (
    SqliteEventRepository,
    _deserialize_provenance,
)
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CascadeConfig,
    GeminiConfig,
    LookoutConfig,
    OllamaConfig,
    OpenCodeConfig,
)
from lookout.domain.models import (
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService


def _fail_http(*_args, **_kwargs):
    raise AssertionError("HTTP request attempted for an unconfigured tier")


@pytest.mark.asyncio
async def test_unconfigured_remote_tiers_make_no_http_calls_and_stay_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TR-2: blank credentials/host skip every remote tier with zero latency."""
    monkeypatch.setattr(httpx.AsyncClient, "post", _fail_http)
    monkeypatch.setattr(httpx.AsyncClient, "request", _fail_http)

    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(
            tiers=["ollama", "opencode_go", "gemini", "opencode_free", "offline"]
        ),
        ollama_config=OllamaConfig(host=""),
        opencode_config=OpenCodeConfig(api_key=None),
        gemini_config=GeminiConfig(api_key=None),
    )
    _category, metrics, provenance = await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert provenance.provider == "offline_fallback"
    assert metrics.total_latency_ms == 0.0
    assert health["degraded"] is False
    for name in ("ollama", "opencode_go", "gemini", "opencode_free"):
        tier = health["tiers"][name]
        assert tier["status"] == "not_configured"
        assert tier["attempts"] == 0
        assert tier["failures"] == 0


@pytest.mark.asyncio
async def test_disabled_remote_tiers_report_disabled_and_make_no_http_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TR-3: explicitly disabled tiers report disabled and never call HTTP."""
    monkeypatch.setattr(httpx.AsyncClient, "post", _fail_http)
    monkeypatch.setattr(httpx.AsyncClient, "request", _fail_http)

    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["opencode_go", "gemini", "offline"]),
        opencode_config=OpenCodeConfig(api_key="configured", enabled=False),
        gemini_config=GeminiConfig(api_key="configured", enabled=False),
    )
    await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert health["tiers"]["opencode_go"]["status"] == "disabled"
    assert health["tiers"]["gemini"]["status"] == "disabled"
    assert health["degraded"] is False


class _UnavailableLocalEdge:
    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        return (
            EventCategory.ABSTAINED,
            DetectionMetrics(confidence=0.5),
            InferenceProvenance(
                provider="local_edge",
                model_name="yolov8n-onnx",
                latency_ms=1.0,
                confidence=0.5,
                abstain_reason="model_not_found",
            ),
        )


@pytest.mark.asyncio
@respx.mock
async def test_configured_remote_tier_escalates_only_after_local_edge_unavailable() -> None:
    """TR-4: a configured Gemini tier escalates after local_edge is unavailable."""
    respx.post(
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-3.5-flash-lite:generateContent?key=test-key"
    ).mock(
        return_value=Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "category": "vehicle",
                                            "confidence": 0.9,
                                            "summary": "Silver sedan in driveway",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ],
                "usageMetadata": {"totalTokenCount": 10},
            },
        )
    )

    gemini_config = GeminiConfig(api_key="test-key")
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(tiers=["local_edge", "gemini", "opencode_go", "offline"]),
        opencode_config=OpenCodeConfig(api_key="configured", enabled=False),
        gemini_config=gemini_config,
        providers={
            "local_edge": _UnavailableLocalEdge(),
            "gemini": GeminiVisionProvider(gemini_config),
            "opencode_go": OpenCodeVisionProvider(
                OpenCodeConfig(api_key="configured", enabled=False), tier_type="go"
            ),
        },
    )

    _category, _metrics, provenance = await adapter.analyze_scene(b"frame")
    health = adapter.health()

    assert provenance.provider == "gemini"
    assert health["tiers"]["opencode_go"]["status"] == "disabled"
    assert health["tiers"]["opencode_go"]["attempts"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_configured_remote_providers_preserve_parsed_summary_in_provenance() -> None:
    """TR-5: configured Ollama, OpenCode, and Gemini keep their parsed summary."""
    summary_text = "Courier dropoff on porch"
    body = json.dumps({"category": "courier_delivery", "confidence": 0.92, "summary": summary_text})

    def ollama_response(_request: httpx.Request) -> Response:
        return Response(200, json={"response": body, "prompt_eval_count": 5})

    def opencode_response(_request: httpx.Request) -> Response:
        return Response(
            200,
            json={
                "choices": [{"message": {"content": body}}],
                "usage": {"total_tokens": 5},
            },
        )

    def gemini_response(_request: httpx.Request) -> Response:
        return Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": body}]}}],
                "usageMetadata": {"totalTokenCount": 5},
            },
        )

    ollama_url = "http://localhost:11434/api/generate"
    opencode_url = "https://api.opencode.ai/v1/chat/completions"
    gemini_url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-3.5-flash-lite:generateContent?key=test-key"
    )
    respx.post(ollama_url).mock(side_effect=ollama_response)
    respx.post(opencode_url).mock(side_effect=opencode_response)
    respx.post(gemini_url).mock(side_effect=gemini_response)

    ollama_config = OllamaConfig(host="http://localhost:11434")
    opencode_config = OpenCodeConfig(api_key="test-key")
    gemini_config = GeminiConfig(api_key="test-key")

    providers = [
        (
            "ollama",
            OllamaVisionProvider(ollama_config),
            CascadeVisionAdapter(
                cascade_config=CascadeConfig(tiers=["ollama", "offline"]),
                ollama_config=ollama_config,
            ),
        ),
        (
            "opencode_go",
            OpenCodeVisionProvider(opencode_config, tier_type="go"),
            CascadeVisionAdapter(
                cascade_config=CascadeConfig(tiers=["opencode_go", "offline"]),
                opencode_config=opencode_config,
            ),
        ),
        (
            "gemini",
            GeminiVisionProvider(gemini_config),
            CascadeVisionAdapter(
                cascade_config=CascadeConfig(tiers=["gemini", "offline"]),
                gemini_config=gemini_config,
            ),
        ),
    ]

    for expected_provider, provider, adapter in providers:
        _category, _metrics, direct = await provider.analyze(b"frame")
        assert direct.provider == expected_provider
        assert direct.summary == summary_text

        _category, _metrics, cascaded = await adapter.analyze_scene(b"frame")
        assert cascaded.provider == expected_provider
        assert cascaded.summary == summary_text


class _SummaryVision:
    async def analyze_scene(self, image_bytes: bytes, prompt: str | None = None):
        return (
            EventCategory.VEHICLE,
            DetectionMetrics(confidence=0.9),
            InferenceProvenance(
                provider="gemini",
                model_name="gemini-3.5-flash-lite",
                latency_ms=1.0,
                confidence=0.9,
                summary="Silver sedan in driveway",
            ),
        )


@pytest.mark.asyncio
async def test_event_service_uses_remote_vlm_summary_instead_of_generic_template() -> None:
    """TR-6: the parsed remote VLM summary becomes the stored event summary."""
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        vision_inference=_SummaryVision(),
    )
    event = await service.ingest_raw_event("cam-front", {"image": b"frame"})

    assert event.summary == "Silver sedan in driveway"
    assert "Detected vehicle on camera" not in event.summary


def test_health_snapshot_exposes_primary_escalation_and_all_tier_statuses() -> None:
    """TR-7: snapshot exposes primary tier, escalation, and every tier status."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(
            tiers=["local_edge", "ollama", "opencode_go", "gemini", "offline"]
        ),
        ollama_config=OllamaConfig(host=""),
        opencode_config=OpenCodeConfig(api_key="configured", enabled=False),
        gemini_config=GeminiConfig(api_key="configured"),
    )
    adapter._health.record_failure("gemini", RuntimeError("boom"))
    health = adapter.health()

    assert health["primary_tier"] == "local_edge"
    assert {name: info["status"] for name, info in health["tiers"].items()} == {
        "local_edge": "active",
        "ollama": "not_configured",
        "opencode_go": "disabled",
        "gemini": "degraded",
        "offline": "active",
    }
    assert health["degraded_tiers"] == ["gemini"]
    assert health["escalation"] == {
        "tiers": ["ollama", "opencode_go", "gemini"],
        "active": [],
        "configured": ["opencode_go", "gemini"],
        "enabled": ["ollama", "gemini"],
    }


class _GoodLocalEdge:
    async def analyze(self, image_bytes: bytes, prompt: str | None = None):
        return (
            EventCategory.VEHICLE,
            DetectionMetrics(confidence=0.9),
            InferenceProvenance(
                provider="local_edge",
                model_name="yolov8n-onnx",
                latency_ms=1.0,
                confidence=0.9,
            ),
        )


@pytest.mark.asyncio
async def test_health_endpoint_exposes_ai_tier_statuses_and_omits_degraded_reason_for_unconfigured_tiers():  # noqa: E501
    """TR-8: /health exposes tier statuses and stays free of ai_cascade_degraded."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(
            tiers=["local_edge", "ollama", "opencode_go", "opencode_free", "gemini", "offline"]
        ),
        ollama_config=OllamaConfig(host=""),
        opencode_config=OpenCodeConfig(api_key=None),
        gemini_config=GeminiConfig(api_key=None),
        providers={
            "local_edge": _GoodLocalEdge(),
            "ollama": OllamaVisionProvider(OllamaConfig(host="")),
            "opencode_go": OpenCodeVisionProvider(OpenCodeConfig(api_key=None), tier_type="go"),
            "opencode_free": OpenCodeVisionProvider(OpenCodeConfig(api_key=None), tier_type="free"),
            "gemini": GeminiVisionProvider(GeminiConfig(api_key=None)),
        },
    )
    await adapter.analyze_scene(b"frame")

    app = create_app(
        config=LookoutConfig(),
        repository=InMemoryEventRepository(),
        vision_adapter=adapter,
    )
    payload = TestClient(app).get("/health").json()
    ai = payload["checks"]["ai"]

    assert ai["primary_tier"] == "local_edge"
    assert ai["escalation"]["tiers"] == ["ollama", "opencode_go", "opencode_free", "gemini"]
    assert ai["tiers"]["ollama"]["status"] == "not_configured"
    assert ai["tiers"]["gemini"]["status"] == "not_configured"
    assert ai["tiers"]["local_edge"]["status"] == "active"
    assert ai["degraded"] is False
    assert "ai_cascade_degraded" not in payload.get("reasons", [])


def test_settings_ai_mode_endpoint_exposes_tier_statuses_primary_and_escalation() -> None:
    """TR-9: settings AI-mode API exposes active_mode, primary, escalation, tiers."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(
            tiers=["local_edge", "ollama", "opencode_go", "opencode_free", "gemini", "offline"]
        ),
        ollama_config=OllamaConfig(host=""),
        opencode_config=OpenCodeConfig(api_key=None),
        gemini_config=GeminiConfig(api_key=None),
    )
    app = create_app(
        config=LookoutConfig(),
        repository=InMemoryEventRepository(),
        vision_adapter=adapter,
    )
    client = TestClient(app)

    data = client.get("/api/settings/ai-mode").json()

    assert data["active_mode"] == "auto"
    assert data["primary_tier"] == "local_edge"
    assert data["escalation"]["tiers"] == ["ollama", "opencode_go", "opencode_free", "gemini"]
    assert data["tiers"]["local_edge"]["status"] == "active"
    assert data["tiers"]["ollama"]["status"] == "not_configured"
    assert data["tiers"]["gemini"]["status"] == "not_configured"


@pytest.mark.asyncio
async def test_sqlite_provenance_roundtrip_preserves_summary(tmp_path: Path) -> None:
    """TR-10: SQLite round-trip preserves provenance summary; legacy omits to None."""
    repo = SqliteEventRepository(db_path=tmp_path / "events.db")
    now = datetime.now(UTC)
    event = CameraEvent(
        id="event-summary",
        camera_id="cam-front",
        timestamp=now,
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Courier dropoff on porch",
        provenance=[
            InferenceProvenance(
                provider="gemini",
                model_name="gemini-3.5-flash-lite",
                latency_ms=12.0,
                confidence=0.9,
                summary="Courier dropoff on porch",
            )
        ],
    )
    await repo.save(event)
    reloaded = await repo.get_by_id(event.id)

    assert reloaded is not None
    assert reloaded.provenance[0].summary == "Courier dropoff on porch"

    legacy = _deserialize_provenance(
        json.dumps(
            [
                {
                    "provider": "ollama",
                    "model_name": "moondream",
                    "latency_ms": 1.0,
                    "confidence": 0.8,
                    "timestamp": now.isoformat(),
                }
            ]
        )
    )
    assert legacy[0].summary is None


def test_default_cascade_tiers_use_local_edge_primary() -> None:
    """TR-1: default cascade puts local_edge first and leaves Ollama blank."""
    tiers = CascadeConfig().tiers
    assert tiers[0] == "local_edge"
    for remote in ("ollama", "opencode_go", "gemini", "opencode_free"):
        assert tiers.index(remote) > tiers.index("local_edge")
    assert tiers[-1] == "offline"
    assert OllamaConfig().host == ""


def test_configured_local_edge_is_default_primary_without_network() -> None:
    """Default config only executes local_edge and offline tiers."""
    adapter = CascadeVisionAdapter()
    health = adapter.health()
    assert health["primary_tier"] == "local_edge"
    assert health["tiers"]["local_edge"]["status"] == "active"
    for name in ("ollama", "opencode_go", "gemini", "opencode_free"):
        assert health["tiers"][name]["status"] == "not_configured"


def test_unconfigured_tiers_are_never_invoked_even_when_listed_first() -> None:
    """Unconfigured tiers listed before offline skip without errors."""
    adapter = CascadeVisionAdapter(
        cascade_config=CascadeConfig(
            tiers=["ollama", "opencode_go", "gemini", "opencode_free", "offline"]
        )
    )
    category, _metrics, provenance = asyncio.run(adapter.analyze_scene(b"frame"))
    assert category == EventCategory.ABSTAINED
    assert provenance.provider == "offline_fallback"
