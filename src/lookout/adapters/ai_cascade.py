"""Multi-tier AI vision inference cascade adapter and structured output parser."""

import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from typing import Any, Protocol, runtime_checkable

import httpx

from lookout.adapters.light_ml import (
    DetectionOutcome,
    LightMLObjectDetector,
    ObjectDetectorProtocol,
)
from lookout.config.schema import (
    CascadeConfig,
    GeminiConfig,
    LightMLConfig,
    OllamaConfig,
    OpenCodeConfig,
)
from lookout.domain.models import (
    BoundingBox,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
)
from lookout.domain.object_labels import COCO_LABELS, label_category
from lookout.ports.egress import VisionInferencePort

logger = logging.getLogger(__name__)

DEFAULT_VISION_PROMPT = (
    "Analyze this smart home camera image. If nothing is happening or the scene is "
    "clear/empty, use category 'false_positive'. Output JSON with:\n"
    "{\n"
    '  "category": "<courier_delivery|food_delivery|unknown_visitor|'
    'known_pet|vehicle|package_event|security_intrusion|animal_wildlife|false_positive>",\n'
    '  "confidence": <float 0.0-1.0>,\n'
    '  "summary": "<short description>",\n'
    '  "bounding_boxes": [{"label": "<label>", "confidence": <float>, '
    '"x_min": <float>, "y_min": <float>, "x_max": <float>, "y_max": <float>}]\n'
    "}"
)

# Canonical synonym mapping to EventCategory
CATEGORY_SYNONYMS: dict[str, EventCategory] = {
    # Delivery
    "courier_delivery": EventCategory.COURIER_DELIVERY,
    "courier": EventCategory.COURIER_DELIVERY,
    "delivery": EventCategory.COURIER_DELIVERY,
    "delivery_driver": EventCategory.COURIER_DELIVERY,
    "delivery driver": EventCategory.COURIER_DELIVERY,
    "mail_carrier": EventCategory.COURIER_DELIVERY,
    "mail carrier": EventCategory.COURIER_DELIVERY,
    "postal_worker": EventCategory.COURIER_DELIVERY,
    "ups": EventCategory.COURIER_DELIVERY,
    "fedex": EventCategory.COURIER_DELIVERY,
    "amazon": EventCategory.COURIER_DELIVERY,
    "usps": EventCategory.COURIER_DELIVERY,
    # Food delivery
    "food_delivery": EventCategory.FOOD_DELIVERY,
    "food delivery": EventCategory.FOOD_DELIVERY,
    "doordash": EventCategory.FOOD_DELIVERY,
    "ubereats": EventCategory.FOOD_DELIVERY,
    "grubhub": EventCategory.FOOD_DELIVERY,
    "pizza_delivery": EventCategory.FOOD_DELIVERY,
    # Package
    "package_event": EventCategory.PACKAGE_EVENT,
    "package": EventCategory.PACKAGE_EVENT,
    "parcel": EventCategory.PACKAGE_EVENT,
    "box": EventCategory.PACKAGE_EVENT,
    # Resident
    "verified_resident": EventCategory.VERIFIED_RESIDENT,
    "resident": EventCategory.VERIFIED_RESIDENT,
    "homeowner": EventCategory.VERIFIED_RESIDENT,
    # Pet
    "known_pet": EventCategory.KNOWN_PET,
    "pet": EventCategory.KNOWN_PET,
    "dog": EventCategory.KNOWN_PET,
    "cat": EventCategory.KNOWN_PET,
    "puppy": EventCategory.KNOWN_PET,
    "kitten": EventCategory.KNOWN_PET,
    # Wildlife
    "animal_wildlife": EventCategory.ANIMAL_WILDLIFE,
    "wildlife": EventCategory.ANIMAL_WILDLIFE,
    "deer": EventCategory.ANIMAL_WILDLIFE,
    "fox": EventCategory.ANIMAL_WILDLIFE,
    "raccoon": EventCategory.ANIMAL_WILDLIFE,
    "coyote": EventCategory.ANIMAL_WILDLIFE,
    "squirrel": EventCategory.ANIMAL_WILDLIFE,
    "bird": EventCategory.ANIMAL_WILDLIFE,
    # Vehicle
    "vehicle": EventCategory.VEHICLE,
    "vehicle_approach": EventCategory.VEHICLE,
    "car": EventCategory.VEHICLE,
    "truck": EventCategory.VEHICLE,
    "van": EventCategory.VEHICLE,
    "suv": EventCategory.VEHICLE,
    "motorcycle": EventCategory.VEHICLE,
    "bicycle": EventCategory.VEHICLE,
    # Intrusion
    "security_intrusion": EventCategory.SECURITY_INTRUSION,
    "intruder": EventCategory.SECURITY_INTRUSION,
    "intrusion": EventCategory.SECURITY_INTRUSION,
    "break-in": EventCategory.SECURITY_INTRUSION,
    "burglar": EventCategory.SECURITY_INTRUSION,
    # Acoustic
    "acoustic_anomaly": EventCategory.ACOUSTIC_ANOMALY,
    "glass_break": EventCategory.ACOUSTIC_ANOMALY,
    "smoke_alarm": EventCategory.ACOUSTIC_ANOMALY,
    "alarm": EventCategory.ACOUSTIC_ANOMALY,
    "gunshot": EventCategory.ACOUSTIC_ANOMALY,
    "scream": EventCategory.ACOUSTIC_ANOMALY,
    # False positive
    "false_positive": EventCategory.FALSE_POSITIVE,
    "shadow": EventCategory.FALSE_POSITIVE,
    "wind": EventCategory.FALSE_POSITIVE,
    "leaves": EventCategory.FALSE_POSITIVE,
    # Unknown visitor
    "unknown_visitor": EventCategory.UNKNOWN_VISITOR,
    "visitor": EventCategory.UNKNOWN_VISITOR,
    "stranger": EventCategory.UNKNOWN_VISITOR,
    "person": EventCategory.UNKNOWN_VISITOR,
    "human": EventCategory.UNKNOWN_VISITOR,
    # Neutral outcomes (kept last so explicit person/visitor labels still win)
    "abstained": EventCategory.ABSTAINED,
    "unclassified": EventCategory.ABSTAINED,
}


class StructuredOutputParser:
    """Robust parser normalizing raw model outputs, markdown fenced JSON, and text."""

    @classmethod
    def parse(cls, raw_output: str) -> tuple[EventCategory, DetectionMetrics, str]:
        """Extract EventCategory, DetectionMetrics, and summary from raw model text."""
        category, metrics, summary, _ = cls.parse_detailed(raw_output)
        return category, metrics, summary

    @classmethod
    def parse_detailed(
        cls, raw_output: str
    ) -> tuple[EventCategory, DetectionMetrics, str, str | None]:
        """Parse model text and carry an explicit reason when the tier abstains."""
        cleaned = raw_output.strip()
        json_str: str | None = None

        # 1. Try markdown fenced code block
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
        if match:
            json_str = match.group(1).strip()
        elif cleaned.startswith("{") and cleaned.endswith("}"):
            json_str = cleaned
        else:
            # Try finding outermost braces in text
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end != -1 and end > start:
                json_str = cleaned[start : end + 1]

        if json_str:
            try:
                data = json.loads(json_str)
                if isinstance(data, dict):
                    return cls._parse_dict(data, cleaned)
            except (json.JSONDecodeError, ValueError):
                pass

        # 2. Conversational text heuristic fallback
        return cls._parse_text_fallback(cleaned)

    @classmethod
    def _parse_dict(
        cls, data: dict[str, Any], raw_output: str
    ) -> tuple[EventCategory, DetectionMetrics, str, str | None]:
        raw_cat = str(data.get("category", "")).strip().lower()
        if not raw_cat:
            category, abstain_reason = EventCategory.ABSTAINED, "unparseable_output"
        elif raw_cat in CATEGORY_SYNONYMS:
            category, abstain_reason = CATEGORY_SYNONYMS[raw_cat], None
        else:
            category, abstain_reason = EventCategory.ABSTAINED, "unmapped_label"

        confidence = 0.8
        try:
            if "confidence" in data:
                confidence = float(data["confidence"])
        except (ValueError, TypeError):
            confidence = 0.8

        summary = str(data.get("summary", data.get("description", raw_output))).strip()

        bounding_boxes: list[BoundingBox] = []
        raw_boxes = data.get("bounding_boxes", data.get("boxes", []))
        if isinstance(raw_boxes, list):
            for item in raw_boxes:
                if isinstance(item, dict):
                    try:
                        label = str(item.get("label", "object"))
                        box_conf = float(item.get("confidence", confidence))
                        if "box" in item and isinstance(item["box"], (list, tuple)):
                            b = item["box"]
                            x_min, y_min, x_max, y_max = (
                                float(b[0]),
                                float(b[1]),
                                float(b[2]),
                                float(b[3]),
                            )
                        else:
                            x_min = float(item.get("x_min", 0.0))
                            y_min = float(item.get("y_min", 0.0))
                            x_max = float(item.get("x_max", 1.0))
                            y_max = float(item.get("y_max", 1.0))

                        bounding_boxes.append(
                            BoundingBox(
                                label=label,
                                confidence=box_conf,
                                x_min=max(0.0, min(1.0, x_min)),
                                y_min=max(0.0, min(1.0, y_min)),
                                x_max=max(0.0, min(1.0, x_max)),
                                y_max=max(0.0, min(1.0, y_max)),
                            )
                        )
                    except (ValueError, TypeError, IndexError):
                        continue

        metrics = DetectionMetrics(
            confidence=confidence,
            bounding_boxes=bounding_boxes,
        )
        return category, metrics, summary, abstain_reason

    @classmethod
    def _parse_text_fallback(
        cls, text: str
    ) -> tuple[EventCategory, DetectionMetrics, str, str | None]:
        text_lower = text.lower()
        matched_category: EventCategory | None = None

        for synonym, cat in CATEGORY_SYNONYMS.items():
            if re.search(rf"\b{re.escape(synonym)}\b", text_lower):
                matched_category = cat
                break

        category = matched_category if matched_category is not None else EventCategory.ABSTAINED
        abstain_reason = None if matched_category is not None else "unparseable_output"
        metrics = DetectionMetrics(
            confidence=0.5,
            bounding_boxes=[],
        )
        return category, metrics, text, abstain_reason


@runtime_checkable
class TierVisionProvider(Protocol):
    """Protocol for an individual vision inference tier provider."""

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        """Perform vision inference on image bytes returning category, metrics, and provenance."""
        ...


def _downscale_image(image_bytes: bytes, max_side: int = 640) -> bytes:
    """Return a JPEG whose longest side is at most ``max_side`` pixels.

    Larger inputs are resized and re-encoded as JPEG; invalid or already-small
    inputs are returned unchanged.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - optional dependency guard
        return image_bytes
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            width, height = img.size
            if max(width, height) <= max_side:
                return image_bytes
            scale = max_side / float(max(width, height))
            new_size = (
                max(1, int(round(width * scale))),
                max(1, int(round(height * scale))),
            )
            resized = img.convert("RGB").resize(new_size)
            out = BytesIO()
            resized.save(out, format="JPEG")
            return out.getvalue()
    except Exception:  # noqa: BLE001 - invalid images pass through unchanged
        return image_bytes


class OllamaVisionProvider:
    """Tier 1: Local Ollama LAN vision inference provider."""

    def __init__(
        self,
        config: OllamaConfig,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._client = client

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        if not str(self.config.host or "").strip():
            raise ValueError("Ollama host is not configured")
        start = time.perf_counter()
        image_bytes = _downscale_image(image_bytes)
        b64_image = base64.b64encode(image_bytes).decode("ascii")
        url = f"{self.config.host.rstrip('/')}/api/generate"
        payload = {
            "model": self.config.model,
            "prompt": prompt or DEFAULT_VISION_PROMPT,
            "images": [b64_image],
            "stream": False,
            "format": "json",
        }

        if self._client is not None:
            resp = await self._client.post(url, json=payload, timeout=self.config.timeout_seconds)
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, json=payload, timeout=self.config.timeout_seconds)

        resp.raise_for_status()
        data = resp.json()

        raw_response = str(data.get("response", ""))
        tokens_used = data.get("prompt_eval_count")
        if tokens_used is None:
            tokens_used = data.get("eval_count")

        latency_ms = (time.perf_counter() - start) * 1000.0
        category, metrics, summary, abstain_reason = StructuredOutputParser.parse_detailed(
            raw_response
        )

        provenance = InferenceProvenance(
            provider="ollama",
            model_name=self.config.model,
            latency_ms=latency_ms,
            confidence=metrics.confidence,
            tokens_used=tokens_used,
            raw_output=raw_response,
            abstain_reason=abstain_reason,
            summary=summary,
        )
        return category, metrics, provenance


class OpenCodeVisionProvider:
    """Tier 2A/2C: OpenCode Cloud Vision Inference Provider (Go and Free tiers)."""

    def __init__(
        self,
        config: OpenCodeConfig,
        tier_type: str = "go",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.tier_type = tier_type  # "go" or "free"
        self._client = client

    @property
    def model_name(self) -> str:
        return self.config.model_go if self.tier_type == "go" else self.config.model_free

    @property
    def provider_id(self) -> str:
        return f"opencode_{self.tier_type}"

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        start = time.perf_counter()
        b64_image = base64.b64encode(image_bytes).decode("ascii")
        url = f"{self.config.api_url.rstrip('/')}/chat/completions"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        payload = {
            "model": self.model_name,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt or DEFAULT_VISION_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64_image}"},
                        },
                    ],
                }
            ],
        }

        if self._client is not None:
            resp = await self._client.post(
                url, json=payload, headers=headers, timeout=self.config.timeout_seconds
            )
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    url, json=payload, headers=headers, timeout=self.config.timeout_seconds
                )

        resp.raise_for_status()
        data = resp.json()

        choices = data.get("choices", [])
        raw_content = ""
        if choices and isinstance(choices, list):
            message = choices[0].get("message", {})
            raw_content = str(message.get("content", ""))

        usage = data.get("usage", {})
        tokens_used = usage.get("total_tokens", usage.get("prompt_tokens"))

        latency_ms = (time.perf_counter() - start) * 1000.0
        category, metrics, summary, abstain_reason = StructuredOutputParser.parse_detailed(
            raw_content
        )

        provenance = InferenceProvenance(
            provider=self.provider_id,
            model_name=self.model_name,
            latency_ms=latency_ms,
            confidence=metrics.confidence,
            tokens_used=tokens_used,
            raw_output=raw_content,
            abstain_reason=abstain_reason,
            summary=summary,
        )
        return category, metrics, provenance


class GeminiVisionProvider:
    """Tier 2B: Google Gemini Multimodal Vision Inference Provider."""

    def __init__(
        self,
        config: GeminiConfig,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._client = client

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        start = time.perf_counter()
        b64_image = base64.b64encode(image_bytes).decode("ascii")

        base_url = f"{self.config.api_url.rstrip('/')}/models/{self.config.model}:generateContent"
        url = f"{base_url}?key={self.config.api_key}" if self.config.api_key else base_url

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt or DEFAULT_VISION_PROMPT},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": b64_image,
                            }
                        },
                    ]
                }
            ]
        }

        if self._client is not None:
            resp = await self._client.post(url, json=payload, timeout=self.config.timeout_seconds)
        else:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, json=payload, timeout=self.config.timeout_seconds)

        resp.raise_for_status()
        data = resp.json()

        candidates = data.get("candidates", [])
        raw_content = ""
        if candidates and isinstance(candidates, list):
            parts = candidates[0].get("content", {}).get("parts", [])
            if parts and isinstance(parts, list):
                raw_content = str(parts[0].get("text", ""))

        usage_meta = data.get("usageMetadata", {})
        tokens_used = usage_meta.get("totalTokenCount", usage_meta.get("promptTokenCount"))

        latency_ms = (time.perf_counter() - start) * 1000.0
        category, metrics, summary, abstain_reason = StructuredOutputParser.parse_detailed(
            raw_content
        )

        provenance = InferenceProvenance(
            provider="gemini",
            model_name=self.config.model,
            latency_ms=latency_ms,
            confidence=metrics.confidence,
            tokens_used=tokens_used,
            raw_output=raw_content,
            abstain_reason=abstain_reason,
            summary=summary,
        )
        return category, metrics, provenance


LOCAL_EDGE_ABSTAIN_CONFIDENCE = 0.5

# Abstention reasons that describe an unavailable local tier rather than a
# genuine no-signal frame. These cascade on to the offline fallback; the
# remaining reasons (``no_detections``/``unmapped_detections``) stay terminal.
LOCAL_EDGE_UNAVAILABLE_REASONS = frozenset(
    {"model_not_found", "onnxruntime_unavailable", "inference_failed", "detector_disabled"}
)

_LOCAL_EDGE_LEGACY_LABELS: tuple[str, ...] = (
    "human",
    "vehicle",
    "pet",
    "animal",
    "package",
    "box",
    "parcel",
)

LOCAL_EDGE_LABEL_CATEGORIES: dict[str, EventCategory] = {
    label: category
    for label in (*COCO_LABELS, *_LOCAL_EDGE_LEGACY_LABELS)
    if (category := label_category(label)) is not None
}

_LOCAL_EDGE_CATEGORY_PRECEDENCE = (
    EventCategory.UNKNOWN_VISITOR,
    EventCategory.VEHICLE,
    EventCategory.KNOWN_PET,
    EventCategory.ANIMAL_WILDLIFE,
    EventCategory.PACKAGE_EVENT,
)


class LocalEdgeVisionProvider:
    """Tier 3: In-process ONNX YOLOv8 detector with no network dependency."""

    def __init__(
        self,
        model_name: str = "yolov8n-onnx",
        npu_runtime: Any = None,
        *,
        light_ml_config: LightMLConfig | None = None,
        detector: ObjectDetectorProtocol | None = None,
        fallback_category: EventCategory = EventCategory.ABSTAINED,
    ) -> None:
        self.light_ml_config = light_ml_config or LightMLConfig()
        self.fallback_category = fallback_category
        self.model_name = model_name
        self.detector: ObjectDetectorProtocol = detector or LightMLObjectDetector(
            config=self.light_ml_config, npu_runtime=npu_runtime
        )

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        start = time.perf_counter()
        if not self.light_ml_config.enabled:
            return self._abstain(EventCategory.ABSTAINED, "detector_disabled", "unavailable", start)

        outcome: DetectionOutcome = self.detector.detect_outcome(image_bytes)
        boxes = [
            box
            for box in outcome.boxes
            if box.confidence >= self.light_ml_config.confidence_threshold
        ][: self.light_ml_config.max_entities]

        if outcome.unavailable_reason is not None:
            return self._abstain(
                EventCategory.ABSTAINED, outcome.unavailable_reason, outcome.backend, start
            )

        if not boxes:
            return self._abstain(self.fallback_category, "no_detections", outcome.backend, start)

        category, winner = self._resolve_category(boxes)
        if category is None or winner is None:
            return self._abstain(
                self.fallback_category, "unmapped_detections", outcome.backend, start
            )

        latency_ms = (time.perf_counter() - start) * 1000.0
        metrics = DetectionMetrics(confidence=winner.confidence, bounding_boxes=boxes)
        provenance = InferenceProvenance(
            provider="local_edge",
            model_name=self.model_name,
            latency_ms=latency_ms,
            confidence=winner.confidence,
            raw_output=(
                f"local_edge:{category.value}:backend={outcome.backend}:boxes={len(boxes)}"
            ),
            abstain_reason=None,
        )
        return category, metrics, provenance

    @staticmethod
    def _resolve_category(
        boxes: list[BoundingBox],
    ) -> tuple[EventCategory | None, BoundingBox | None]:
        for category in _LOCAL_EDGE_CATEGORY_PRECEDENCE:
            matches = [
                box for box in boxes if LOCAL_EDGE_LABEL_CATEGORIES.get(box.label) == category
            ]
            if matches:
                return category, max(matches, key=lambda box: box.confidence)
        return None, None

    def _abstain(
        self,
        category: EventCategory,
        reason: str,
        backend: str,
        start: float,
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        latency_ms = (time.perf_counter() - start) * 1000.0
        metrics = DetectionMetrics(
            confidence=LOCAL_EDGE_ABSTAIN_CONFIDENCE,
            bounding_boxes=[],
        )
        provenance = InferenceProvenance(
            provider="local_edge",
            model_name=self.model_name,
            latency_ms=latency_ms,
            confidence=LOCAL_EDGE_ABSTAIN_CONFIDENCE,
            raw_output=f"local_edge:{category.value}:backend={backend}:reason={reason}",
            abstain_reason=reason,
        )
        return category, metrics, provenance


class OfflineVisionFallbackProvider:
    """Tier 4: Zero-compute fallback that abstains rather than guessing a visitor."""

    def __init__(self, fallback_category: EventCategory = EventCategory.ABSTAINED) -> None:
        self.fallback_category = fallback_category

    async def analyze(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        metrics = DetectionMetrics(
            confidence=0.5,
            bounding_boxes=[],
            total_latency_ms=0.0,
        )
        provenance = InferenceProvenance(
            provider="offline_fallback",
            model_name="media-metadata-fallback",
            latency_ms=0.0,
            confidence=0.5,
            raw_output=f"offline_fallback:{self.fallback_category.value}",
            abstain_reason="all_tiers_unavailable",
        )
        return self.fallback_category, metrics, provenance


TIER_STATUS_ACTIVE = "active"
TIER_STATUS_NOT_CONFIGURED = "not_configured"
TIER_STATUS_DISABLED = "disabled"
TIER_STATUS_DEGRADED = "degraded"

_KEY_VALUE_PATTERN = re.compile(r"(?i)\b(key|token|api_key|apikey|password|secret)=([^\s&'\"]+)")

_REDACT_TIER_PATTERNS = (
    (_KEY_VALUE_PATTERN, r"\1=[redacted]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [redacted]"),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[redacted]\2"),
)


def _redact_tier_error(text: str) -> str:
    """Mask credentials in tier exception text before it reaches health/logs.

    ``redact_error`` from ``native_stream_manager`` is intentionally not
    imported: that would add a frozen cross-adapter edge. This local helper
    covers the credential shapes the cascade surfaces (query parameters,
    Bearer tokens, and URL userinfo).
    """
    redacted = str(text)
    for pattern, replacement in _REDACT_TIER_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


@dataclass
class _TierHealth:
    """Mutable per-tier cascade observations."""

    attempts: int = 0
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    low_confidence: int = 0
    last_error: str | None = None
    last_failure_at: datetime | None = None
    last_success_at: datetime | None = None
    last_low_confidence_at: datetime | None = None


class CascadeHealth:
    """Durable cascade availability state shared by the adapter and health probe.

    Degradation is data-driven: a tier is degraded while its consecutive
    failure count is at or above ``failure_threshold``; the next accepted
    result from that tier clears it. Repeated tier warnings are rate-limited
    per tier with an injected monotonic clock.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 1,
        alert_interval_seconds: float = 3600.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.alert_interval_seconds = max(0.0, float(alert_interval_seconds))
        self.clock: Callable[[], float] = clock or time.monotonic
        self.tiers: dict[str, _TierHealth] = {}
        self.last_cycle_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.last_success_tier: str | None = None
        self.serving_tier: str | None = None
        self._last_alert_at: dict[str, float] = {}

    def _tier(self, tier: str) -> _TierHealth:
        entry = self.tiers.get(tier)
        if entry is None:
            entry = _TierHealth()
            self.tiers[tier] = entry
        return entry

    def record_cycle(self) -> None:
        self.last_cycle_at = datetime.now(UTC)

    def record_success(self, tier: str) -> None:
        entry = self._tier(tier)
        entry.attempts += 1
        entry.successes += 1
        recovered = entry.consecutive_failures > 0
        entry.consecutive_failures = 0
        entry.last_success_at = datetime.now(UTC)
        self.last_success_at = entry.last_success_at
        if tier != "offline":
            self.last_success_tier = tier
        self._last_alert_at.pop(tier, None)
        if recovered and tier != "offline":
            logger.info("Cascade tier '%s' recovered", tier)

    def record_low_confidence(self, tier: str, confidence: float) -> None:
        entry = self._tier(tier)
        entry.attempts += 1
        entry.low_confidence += 1
        entry.last_low_confidence_at = datetime.now(UTC)
        logger.info("Cascade tier '%s' produced low confidence %.2f, cascading", tier, confidence)

    def record_failure(self, tier: str, error: Any, elapsed_ms: float = 0.0) -> None:
        entry = self._tier(tier)
        entry.attempts += 1
        entry.failures += 1
        entry.consecutive_failures += 1
        entry.last_error = _redact_tier_error(str(error))
        entry.last_failure_at = datetime.now(UTC)
        now = self.clock()
        last_alert = self._last_alert_at.get(tier)
        if last_alert is None or (now - last_alert) >= self.alert_interval_seconds:
            logger.warning(
                "Cascade tier '%s' unavailable after %.1fms: %s",
                tier,
                elapsed_ms,
                entry.last_error,
            )
            self._last_alert_at[tier] = now

    def record_disabled(self, tier: str) -> None:
        self._tier(tier)

    def record_not_configured(self, tier: str) -> None:
        self._tier(tier)

    def record_serving(self, tier: str) -> None:
        self.serving_tier = tier

    def snapshot(self, active_tiers: Sequence[tuple[str, bool, bool]], mode: str) -> dict[str, Any]:
        tiers: dict[str, dict[str, Any]] = {}
        degraded_tiers: list[str] = []
        statuses: dict[str, str] = {}
        metadata: dict[str, tuple[bool, bool]] = {}
        for tier, enabled, configured in active_tiers:
            entry = self.tiers.get(tier) or _TierHealth()
            if not enabled:
                status = TIER_STATUS_DISABLED
            elif not configured:
                status = TIER_STATUS_NOT_CONFIGURED
            elif entry.consecutive_failures >= self.failure_threshold:
                status = TIER_STATUS_DEGRADED
            else:
                status = TIER_STATUS_ACTIVE
            statuses[tier] = status
            metadata[tier] = (enabled, configured)
            if status == TIER_STATUS_DEGRADED:
                degraded_tiers.append(tier)
            tiers[tier] = {
                "enabled": enabled,
                "configured": configured,
                "status": status,
                "ok": status != TIER_STATUS_DEGRADED,
                "attempts": entry.attempts,
                "successes": entry.successes,
                "failures": entry.failures,
                "consecutive_failures": entry.consecutive_failures,
                "low_confidence": entry.low_confidence,
                "last_error": entry.last_error,
                "last_failure_at": (
                    entry.last_failure_at.isoformat() if entry.last_failure_at else None
                ),
                "last_success_at": (
                    entry.last_success_at.isoformat() if entry.last_success_at else None
                ),
            }

        remote_names = [
            tier
            for tier, _enabled, _configured in active_tiers
            if tier not in ("local_edge", "offline")
        ]
        escalation = {
            "tiers": remote_names,
            "active": [tier for tier in remote_names if statuses[tier] == TIER_STATUS_ACTIVE],
            "configured": [tier for tier in remote_names if metadata[tier][1]],
            "enabled": [tier for tier in remote_names if metadata[tier][0]],
        }
        degraded = bool(degraded_tiers)
        return {
            "ok": not degraded,
            "degraded": degraded,
            "mode": mode,
            "failure_threshold": self.failure_threshold,
            "primary_tier": active_tiers[0][0] if active_tiers else None,
            "escalation": escalation,
            "serving_tier": self.serving_tier,
            "last_success_tier": self.last_success_tier,
            "last_success_at": (self.last_success_at.isoformat() if self.last_success_at else None),
            "last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "degraded_tiers": degraded_tiers,
            "message": "AI degraded — using offline heuristics" if degraded else None,
            "tiers": tiers,
        }


class CascadeVisionAdapter(VisionInferencePort):
    """Egress adapter orchestrating a resilient 4-tier vision inference cascade."""

    def __init__(
        self,
        cascade_config: CascadeConfig | None = None,
        ollama_config: OllamaConfig | None = None,
        opencode_config: OpenCodeConfig | None = None,
        gemini_config: GeminiConfig | None = None,
        providers: dict[str, TierVisionProvider] | None = None,
        light_ml_config: LightMLConfig | None = None,
        alert_interval_seconds: float = 3600.0,
        failure_threshold: int = 1,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cascade_config = cascade_config or CascadeConfig()
        self.ollama_config = ollama_config or OllamaConfig()
        self.opencode_config = opencode_config or OpenCodeConfig()
        self.gemini_config = gemini_config or GeminiConfig()
        self.light_ml_config = light_ml_config or LightMLConfig()

        if providers is not None:
            self._providers = dict(providers)
        else:
            self._providers = {
                "ollama": OllamaVisionProvider(self.ollama_config),
                "opencode_go": OpenCodeVisionProvider(self.opencode_config, tier_type="go"),
                "gemini": GeminiVisionProvider(self.gemini_config),
                "opencode_free": OpenCodeVisionProvider(self.opencode_config, tier_type="free"),
                "local_edge": LocalEdgeVisionProvider(
                    light_ml_config=self.light_ml_config,
                    fallback_category=self.cascade_config.fallback_category,
                ),
                "offline": OfflineVisionFallbackProvider(self.cascade_config.fallback_category),
            }
        self._runtime_mode: str = "auto"
        self._health = CascadeHealth(
            failure_threshold=failure_threshold,
            alert_interval_seconds=alert_interval_seconds,
            clock=clock,
        )

    def get_runtime_mode(self) -> str:
        """Return the current runtime AI cascade mode."""
        return self._runtime_mode

    @staticmethod
    def _non_blank(value: Any) -> bool:
        if value is None:
            return False
        return bool(str(value).strip())

    def _tier_configuration(
        self, tier_name: str, provider: TierVisionProvider
    ) -> tuple[bool, bool]:
        """Return ``(enabled, configured)`` using local attribute checks only."""
        if tier_name == "offline":
            return True, True
        if tier_name == "local_edge":
            enabled = bool(self.light_ml_config.enabled)
            configured = self._non_blank(self.light_ml_config.model_path)
            return enabled, configured
        config = getattr(provider, "config", None)
        if config is None:
            return True, True
        enabled = bool(getattr(config, "enabled", True))
        configured = True
        if hasattr(config, "host") and not self._non_blank(getattr(config, "host", None)):
            configured = False
        if hasattr(config, "api_key") and not self._non_blank(getattr(config, "api_key", None)):
            configured = False
        if hasattr(config, "api_url") and not self._non_blank(getattr(config, "api_url", None)):
            configured = False
        if hasattr(config, "model"):
            if not self._non_blank(getattr(config, "model", None)):
                configured = False
        elif hasattr(provider, "model_name") and not self._non_blank(
            getattr(provider, "model_name", None)
        ):
            configured = False
        return enabled, configured

    def _active_tiers(self) -> list[tuple[str, bool, bool]]:
        """Return the current tiers with their enabled and configured state."""
        active: list[tuple[str, bool, bool]] = []
        for tier_name in self.cascade_config.tiers:
            provider = self._providers.get(tier_name)
            if provider is None:
                continue
            enabled, configured = self._tier_configuration(tier_name, provider)
            active.append((tier_name, enabled, configured))
        return active

    def health(self) -> dict[str, Any]:
        """Return a JSON-ready snapshot of cascade availability."""
        return self._health.snapshot(self._active_tiers(), self._runtime_mode)

    def set_runtime_mode(self, mode: str) -> None:
        """Set the runtime AI cascade mode and dynamically configure active tiers."""
        mode_lower = mode.lower()
        if mode_lower == "auto":
            self.cascade_config.tiers = [
                "local_edge",
                "ollama",
                "opencode_go",
                "gemini",
                "opencode_free",
                "offline",
            ]
        elif mode_lower == "local_only":
            self.cascade_config.tiers = ["local_edge", "ollama", "offline"]
        elif mode_lower == "gemini_only":
            self.cascade_config.tiers = ["gemini", "offline"]
        elif mode_lower == "off":
            self.cascade_config.tiers = ["offline"]
        else:
            raise ValueError(f"Unknown runtime AI mode: {mode}")
        self._runtime_mode = mode_lower

    async def analyze_scene(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        """Execute inference cascade sequentially until success or offline fallback."""
        cumulative_latency_ms = 0.0
        self._health.record_cycle()

        for tier_name in self.cascade_config.tiers:
            provider = self._providers.get(tier_name)
            if provider is None:
                continue

            enabled, configured = self._tier_configuration(tier_name, provider)
            if not enabled:
                self._health.record_disabled(tier_name)
                continue
            if not configured:
                self._health.record_not_configured(tier_name)
                continue

            tier_start = time.perf_counter()
            try:
                # Per-tier timeout budget: check provider-specific config first,
                # falling back to the configured cascade total_timeout_seconds
                timeout_sec = float(self.cascade_config.total_timeout_seconds)
                if (
                    hasattr(provider, "config")
                    and getattr(provider.config, "timeout_seconds", None) is not None
                ):
                    timeout_sec = float(provider.config.timeout_seconds)

                cat, metrics, prov = await asyncio.wait_for(
                    provider.analyze(image_bytes, prompt),
                    timeout=timeout_sec,
                )
                elapsed_ms = (time.perf_counter() - tier_start) * 1000.0
                if tier_name != "offline":
                    cumulative_latency_ms += elapsed_ms

                # An unavailable local detector must cascade even when its
                # abstention confidence sits exactly at min_confidence, so this
                # branch runs before the confidence gate.
                abstain_reason = getattr(prov, "abstain_reason", None)
                if abstain_reason in LOCAL_EDGE_UNAVAILABLE_REASONS:
                    self._health.record_failure(tier_name, abstain_reason, elapsed_ms)
                    continue

                min_conf = getattr(self.cascade_config, "min_confidence", 0.0)
                if (
                    prov.confidence is not None
                    and prov.confidence < min_conf
                    and tier_name != "offline"
                ):
                    self._health.record_low_confidence(tier_name, prov.confidence)
                    continue

                metrics.total_latency_ms = cumulative_latency_ms
                self._health.record_success(tier_name)
                self._health.record_serving(tier_name)
                return cat, metrics, prov

            except Exception as exc:
                elapsed_ms = (time.perf_counter() - tier_start) * 1000.0
                if tier_name != "offline":
                    cumulative_latency_ms += elapsed_ms
                self._health.record_failure(tier_name, exc, elapsed_ms)
                continue

        # Ultimate fallback
        offline_provider = self._providers.get("offline") or OfflineVisionFallbackProvider(
            self.cascade_config.fallback_category
        )
        cat, metrics, prov = await offline_provider.analyze(image_bytes, prompt)
        metrics.total_latency_ms = cumulative_latency_ms
        self._health.record_serving("offline")
        return cat, metrics, prov
