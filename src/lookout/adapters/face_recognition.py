"""Local biometric face recognition adapter using cosine similarity matching."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeGuard

from lookout.config.schema import FaceRecognitionConfig, ResidentConfig
from lookout.face_models import build_face_pipeline
from lookout.media_paths import resolve_reference_for_recognition
from lookout.ports.egress import FaceRecognitionPort

logger = logging.getLogger(__name__)


def compute_cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two numeric vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def _is_1d_numeric_vector(val: Sequence[Any]) -> TypeGuard[Sequence[float | int]]:
    """Determine whether a sequence represents a 1D numeric vector."""
    return bool(val) and isinstance(val[0], (int, float))


class FaceRecognitionAdapter(FaceRecognitionPort):
    """Local biometric face verification against enrolled resident embeddings.

    Embeddings come only from an injected extractor, explicit JSON numeric
    vectors (a precomputed-vector test seam), or real ONNX inference over a
    detector-cropped face. Missing weights or an unavailable runtime abstain
    with an empty gallery/result set rather than fabricating a match.
    """

    def __init__(
        self,
        config: FaceRecognitionConfig | None = None,
        residents: list[ResidentConfig] | None = None,
        extractor: Callable[[bytes], list[list[float]]] | None = None,
        media_root: Path | None = None,
        pipeline: Any | None = None,
    ) -> None:
        self.config = config or FaceRecognitionConfig()
        self._gallery: dict[str, list[list[float]]] = {}
        self._extractor = extractor
        self.media_root = Path(media_root) if media_root is not None else None
        if pipeline is not None:
            self._pipeline: Any | None = pipeline
        elif extractor is None:
            self._pipeline = build_face_pipeline(self.config)
        else:
            self._pipeline = None

        if residents:
            for res in residents:
                face_refs = [ref for ref in res.enrolled_faces if isinstance(ref, str)]
                if face_refs:
                    self.replace_resident_faces(res.id, face_refs)

    @property
    def gallery(self) -> dict[str, list[list[float]]]:
        """Access enrolled gallery embeddings dictionary."""
        return self._gallery

    def update_resident_embeddings(
        self, resident_id: str, embeddings: list[list[float]] | list[float] | list[Any]
    ) -> None:
        """Register or extend enrolled facial embeddings for a resident."""
        if not embeddings:
            return

        # Handle 1D vector passed directly
        if _is_1d_numeric_vector(embeddings):
            to_add: list[list[float]] = [[float(x) for x in embeddings]]
        else:
            to_add = []
            for item in embeddings:
                if isinstance(item, (list, tuple)):
                    to_add.append([float(x) for x in item])

        if resident_id not in self._gallery:
            self._gallery[resident_id] = []
        self._gallery[resident_id].extend(to_add)

    def remove_resident(self, resident_id: str) -> None:
        """Drop a resident from the live gallery."""
        self._gallery.pop(resident_id, None)

    def _reference_path(self, resident_id: str, reference: str) -> Path | None:
        if self.media_root is not None:
            return resolve_reference_for_recognition(self.media_root, resident_id, reference)
        candidate = Path(reference)
        if candidate.is_absolute() and candidate.is_file():
            return candidate
        return None

    def replace_resident_faces(self, resident_id: str, face_refs: list[str]) -> None:
        """Replace a resident's gallery with embeddings extracted from ``face_refs``."""
        refs = [str(ref) for ref in face_refs if str(ref).strip()]
        if not refs:
            self._gallery.pop(resident_id, None)
            return

        embeddings: list[list[float]] = []
        limit = max(1, int(getattr(self.config, "max_reference_embeddings", 8)))
        for ref in refs:
            if len(embeddings) >= limit:
                break
            path = self._reference_path(resident_id, ref)
            if path is None:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            extracted = self.extract_embeddings(data)
            for vector in extracted:
                if len(embeddings) >= limit:
                    break
                if isinstance(vector, (list, tuple)) and vector:
                    try:
                        embeddings.append([float(x) for x in vector])
                    except (TypeError, ValueError):
                        continue

        if not embeddings:
            self._gallery.pop(resident_id, None)
            return
        self._gallery[resident_id] = embeddings

    def extract_embeddings(self, image_bytes: bytes) -> list[list[float]]:
        """Extract facial embedding vectors from image bytes."""
        if self._extractor is not None:
            try:
                return self._extractor(image_bytes)
            except Exception:  # noqa: BLE001 - extractor failures abstain
                logger.debug("Face embedding extractor failed", exc_info=True)
                return []

        # 1. Explicit precomputed JSON numeric-vector payload compatibility.
        try:
            parsed = json.loads(image_bytes.decode("utf-8", errors="ignore"))
            if isinstance(parsed, list):
                if parsed and isinstance(parsed[0], (int, float)):
                    return [[float(x) for x in parsed]]
                if parsed and isinstance(parsed[0], list):
                    vectors: list[list[float]] = []
                    for vec in parsed:
                        if not isinstance(vec, (list, tuple)) or not vec:
                            return []
                        if not all(isinstance(x, (int, float)) for x in vec):
                            return []
                        vectors.append([float(x) for x in vec])
                    return vectors
            if isinstance(parsed, dict) and "embeddings" in parsed:
                embs = parsed["embeddings"]
                if isinstance(embs, list):
                    vectors = []
                    for vec in embs:
                        if not isinstance(vec, (list, tuple)) or not vec:
                            return []
                        if not all(isinstance(x, (int, float)) for x in vec):
                            return []
                        vectors.append([float(x) for x in vec])
                    return vectors
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            pass

        # 2. Real ONNX face detection + embedding pipeline.
        pipeline = self._pipeline
        if pipeline is None or not bool(getattr(pipeline, "available", False)):
            return []
        try:
            try:
                result = pipeline.detect_and_embed(
                    image_bytes,
                    min_confidence=float(self.config.min_face_confidence),
                    max_faces=int(self.config.max_faces),
                )
            except TypeError:
                result = pipeline.detect_and_embed(image_bytes)
            if not isinstance(result, list):
                return []
            embeddings: list[list[float]] = []
            for vector in result:
                if isinstance(vector, (list, tuple)) and vector:
                    embeddings.append([float(x) for x in vector])
            return embeddings
        except Exception:  # noqa: BLE001 - inference failures abstain
            logger.debug("Face embedding extraction failed", exc_info=True)
            return []

    async def identify_faces(self, image_bytes: bytes) -> list[tuple[str, float]]:
        """Identify enrolled resident faces; returns list of (resident_id, confidence)."""
        if not self.config.enabled or not self._gallery:
            return []

        query_embeddings = self.extract_embeddings(image_bytes)
        if not query_embeddings:
            return []

        resident_scores: dict[str, float] = {}

        for query_emb in query_embeddings:
            for res_id, enrolled_list in self._gallery.items():
                for enrolled_emb in enrolled_list:
                    sim = compute_cosine_similarity(query_emb, enrolled_emb)
                    if sim > resident_scores.get(res_id, 0.0):
                        resident_scores[res_id] = sim

        # Filter by similarity threshold
        matches: list[tuple[str, float]] = [
            (res_id, score)
            for res_id, score in resident_scores.items()
            if score >= self.config.similarity_threshold
        ]

        # Rank candidates descending by confidence
        matches.sort(key=lambda x: x[1], reverse=True)
        return matches

    def status(self) -> dict[str, Any]:
        """Report model provisioning/backend status without raising."""
        pipeline = self._pipeline
        detector = getattr(pipeline, "detector", None) if pipeline is not None else None
        embedder = getattr(pipeline, "embedder", None) if pipeline is not None else None
        pipeline_available = bool(getattr(pipeline, "available", False))

        if detector is not None:
            detector_available = bool(getattr(detector, "available", False))
            detector_reason = getattr(detector, "unavailable_reason", None)
        else:
            detector_available = pipeline_available
            detector_reason = (
                None
                if detector_available
                else (
                    getattr(pipeline, "unavailable_reason", None)
                    if pipeline is not None
                    else "not_configured"
                )
            )
        if embedder is not None:
            embedding_available = bool(getattr(embedder, "available", False))
            embedding_reason = getattr(embedder, "unavailable_reason", None)
        else:
            embedding_available = pipeline_available
            embedding_reason = (
                None
                if embedding_available
                else (
                    getattr(pipeline, "unavailable_reason", None)
                    if pipeline is not None
                    else "not_configured"
                )
            )

        available = bool(
            self.config.enabled
            and detector_available
            and embedding_available
            and pipeline_available
        )
        if not self.config.enabled:
            reason: str | None = "face_recognition_disabled"
        elif available:
            reason = None
        else:
            reasons = [
                str(r) for r in (detector_reason, embedding_reason) if isinstance(r, str) and r
            ]
            if any(r == "model_not_found" for r in reasons):
                reason = "not_configured"
            elif any(r == "onnxruntime_unavailable" for r in reasons):
                reason = "onnxruntime_unavailable"
            elif any(r in ("model_load_failed", "model_format_unsupported") for r in reasons):
                reason = "model_load_failed"
            else:
                reason = "not_configured"

        execution_provider: str | None = None
        if available:
            for component in (detector, embedder):
                provider = getattr(component, "active_provider", None) if component else None
                if isinstance(provider, str) and provider:
                    execution_provider = provider
                    break
            if execution_provider is None:
                execution_provider = "CPUExecutionProvider"

        return {
            "enabled": bool(self.config.enabled),
            "available": available,
            "backend": "onnx" if available else "unavailable",
            "reason": reason,
            "model_name": self.config.model_name,
            "detector_model_path": self.config.detector_model_path,
            "embedding_model_path": self.config.embedding_model_path,
            "detector_available": detector_available,
            "embedding_available": embedding_available,
            "detector_reason": detector_reason,
            "embedding_reason": embedding_reason,
            "execution_provider": execution_provider,
            "gallery_embeddings": sum(len(items) for items in self._gallery.values()),
        }
