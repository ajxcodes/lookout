"""CPU-only ONNX face recognition pipeline, abstention, and budget tests."""

from __future__ import annotations

import statistics
import sys
import time
import types
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

import lookout.adapters.face_recognition as face_recognition_module
from lookout.adapters.face_recognition import FaceRecognitionAdapter
from lookout.config.schema import FaceRecognitionConfig
from lookout.face_models import (
    DetectedFace,
    FaceEmbeddingPipeline,
    MobileFaceNetEmbedder,
    YuNetFaceDetector,
    build_face_pipeline,
)
from lookout.vision_runtime import create_cpu_session


def _png_bytes(color: tuple[int, int, int] = (180, 120, 90), size=(80, 80)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


class _FakeDetector:
    available = True
    unavailable_reason = None

    def __init__(self) -> None:
        self.calls = 0

    def detect(
        self, image: Image.Image, *, threshold: float = 0.6, max_faces: int = 5
    ) -> list[DetectedFace]:
        self.calls += 1
        return [DetectedFace(box=(10, 10, 70, 70), score=0.99)]


class _FakeEmbedder:
    available = True
    unavailable_reason = None

    def __init__(self, vector: list[float] | None = None) -> None:
        self.vector = vector or [1.0, 0.0, 0.0]
        self.crops = 0

    def embed(self, image: Image.Image) -> list[float]:
        self.crops += 1
        return list(self.vector)


@pytest.mark.asyncio
async def test_onnx_face_pipeline_matches_enrolled_resident(tmp_path: Path) -> None:
    root = tmp_path / "data"
    ref = root / "entities" / "alice" / "ref.png"
    ref.parent.mkdir(parents=True)
    ref.write_bytes(_png_bytes())

    detector = _FakeDetector()
    embedder = _FakeEmbedder([1.0, 0.0, 0.0])
    pipeline = FaceEmbeddingPipeline(detector, embedder)
    adapter = FaceRecognitionAdapter(
        config=FaceRecognitionConfig(similarity_threshold=0.6),
        media_root=root,
        pipeline=pipeline,
    )
    adapter.replace_resident_faces("alice", ["/media/entities/alice/ref.png"])
    assert len(adapter.gallery.get("alice", [])) == 1

    detector.calls = 0
    matches = await adapter.identify_faces(_png_bytes((20, 30, 40)))
    assert matches and matches[0][0] == "alice"
    assert matches[0][1] >= 0.99
    assert detector.calls == 1

    before = detector.calls
    adapter.extract_embeddings(_png_bytes((40, 50, 60)))
    assert detector.calls == before + 1

    orthogonal = FaceRecognitionAdapter(
        config=FaceRecognitionConfig(similarity_threshold=0.6),
        media_root=root,
        pipeline=pipeline,
    )
    orthogonal.update_resident_embeddings("alice", [[0.0, 1.0, 0.0]])
    assert await orthogonal.identify_faces(_png_bytes((20, 30, 40))) == []


@pytest.mark.asyncio
async def test_missing_face_weights_abstain_without_placeholder_match(tmp_path: Path) -> None:
    adapter = FaceRecognitionAdapter(
        config=FaceRecognitionConfig(
            detector_model_path="/missing/yunet.onnx",
            embedding_model_path="/missing/mobilefacenet.onnx",
        ),
        media_root=tmp_path,
    )
    status = adapter.status()
    assert status["available"] is False
    assert status["reason"] == "not_configured"
    assert status["detector_reason"] == "model_not_found"
    assert status["embedding_reason"] == "model_not_found"
    assert adapter.extract_embeddings(b"raw-image-bytes") == []
    assert await adapter.identify_faces(b"raw-image-bytes") == []
    assert not hasattr(face_recognition_module, "generate_deterministic_embedding")


def test_face_session_uses_cpu_execution_provider_single_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import onnxruntime as ort

    captured: list[dict[str, Any]] = []

    class _FakeSession:
        def __init__(self, path: str, options: Any, *, providers: list[str] | None = None) -> None:
            captured.append({"path": path, "options": options, "providers": list(providers or [])})

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    monkeypatch.setattr(ort, "InferenceSession", _FakeSession)
    model_file = tmp_path / "model.onnx"
    model_file.write_bytes(b"placeholder")

    session, reason = create_cpu_session(str(model_file))
    assert session is not None and reason is None
    YuNetFaceDetector(str(model_file), input_size=320)
    MobileFaceNetEmbedder(str(model_file), input_size=112)

    assert len(captured) == 3
    for call in captured:
        assert call["providers"] == ["CPUExecutionProvider"]
        assert all(
            "CUDA" not in provider and "Tensorrt" not in provider for provider in call["providers"]
        )
        options = call["options"]
        assert options.intra_op_num_threads == 1
        assert options.inter_op_num_threads == 1
        assert options.enable_cpu_mem_arena is False

    fake_module = types.ModuleType("onnxruntime")
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_module)
    missing = tmp_path / "missing-runtime.onnx"
    missing.write_bytes(b"placeholder")
    runtime_session, runtime_reason = create_cpu_session(str(missing))
    assert runtime_session is None
    assert runtime_reason == "onnxruntime_unavailable"


def test_face_crop_budget_under_100ms_and_80mb_rss(tmp_path: Path) -> None:
    import numpy as np

    detector_shapes: list[tuple[int, ...]] = []
    embedder_shapes: list[tuple[int, ...]] = []

    class _DetectorSession:
        def __init__(self) -> None:
            counts = [40 * 40, 20 * 20, 10 * 10]
            self._cls: list[Any] = []
            self._obj: list[Any] = []
            self._bbox: list[Any] = []
            self._kps: list[Any] = []
            for count in counts:
                cls = np.full((1, count, 1), -20.0, dtype=np.float32)
                obj = np.full((1, count, 1), -20.0, dtype=np.float32)
                bbox = np.zeros((1, count, 4), dtype=np.float32)
                kps = np.zeros((1, count, 10), dtype=np.float32)
                self._cls.append(cls)
                self._obj.append(obj)
                self._bbox.append(bbox)
                self._kps.append(kps)
            self._cls[0][0, 820, 0] = 4.0
            self._obj[0][0, 820, 0] = 4.0
            self._bbox[0][0, 820, :] = [0.0, 0.0, 3.0, 3.0]

        def get_inputs(self) -> list[Any]:
            return [types.SimpleNamespace(name="input", shape=[1, 3, 320, 320])]

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

        def run(self, _outputs: Any, feed: dict[str, Any]) -> list[Any]:
            tensor = next(iter(feed.values()))
            detector_shapes.append(tuple(int(v) for v in tensor.shape))
            return [
                self._cls[0],
                self._cls[1],
                self._cls[2],
                self._obj[0],
                self._obj[1],
                self._obj[2],
                self._bbox[0],
                self._bbox[1],
                self._bbox[2],
                self._kps[0],
                self._kps[1],
                self._kps[2],
            ]

    class _EmbedderSession:
        def get_inputs(self) -> list[Any]:
            return [types.SimpleNamespace(name="input", shape=[1, 3, 112, 112])]

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

        def run(self, _outputs: Any, feed: dict[str, Any]) -> list[Any]:
            tensor = next(iter(feed.values()))
            embedder_shapes.append(tuple(int(v) for v in tensor.shape))
            return [np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)]

    def _factory(path: str, _options: Any, *, providers: list[str] | None = None) -> Any:
        return _DetectorSession() if "yunet" in path else _EmbedderSession()

    detector_path = tmp_path / "yunet.onnx"
    embedder_path = tmp_path / "mobilefacenet.onnx"
    detector_path.write_bytes(b"placeholder")
    embedder_path.write_bytes(b"placeholder")

    def _rss_bytes() -> int:
        try:
            status = Path("/proc/self/status").read_text(encoding="utf-8")
        except OSError:
            return 0
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
        return 0

    before_rss = _rss_bytes()
    pipeline = build_face_pipeline(
        FaceRecognitionConfig(
            detector_model_path=str(detector_path),
            embedding_model_path=str(embedder_path),
        ),
        session_factory=_factory,
    )
    assert pipeline.available
    query = _png_bytes((120, 130, 140), size=(320, 320))
    warmup = pipeline.detect_and_embed(query, min_confidence=0.6, max_faces=5)
    assert warmup

    timings: list[float] = []
    for _ in range(5):
        start = time.perf_counter()
        embeddings = pipeline.detect_and_embed(query, min_confidence=0.6, max_faces=5)
        timings.append((time.perf_counter() - start) * 1000.0)
        assert embeddings
    after_rss = _rss_bytes()

    assert statistics.median(timings) < 100.0
    assert after_rss - before_rss < 80 * 1024 * 1024
    assert all(shape == (1, 3, 320, 320) for shape in detector_shapes)
    assert all(shape == (1, 3, 112, 112) for shape in embedder_shapes)


def test_face_enrollment_extracts_embeddings_from_reference_files(tmp_path: Path) -> None:
    root = tmp_path / "data"
    ref = root / "entities" / "alice" / "ref.png"
    ref.parent.mkdir(parents=True)
    ref.write_bytes(_png_bytes())

    pipeline = FaceEmbeddingPipeline(_FakeDetector(), _FakeEmbedder([1.0, 0.0, 0.0]))
    adapter = FaceRecognitionAdapter(media_root=root, pipeline=pipeline)
    adapter.replace_resident_faces("alice", ["/media/entities/alice/ref.png"])
    assert len(adapter.gallery.get("alice", [])) == 1

    adapter.replace_resident_faces("alice", [])
    assert "alice" not in adapter.gallery

    unavailable = FaceRecognitionAdapter(
        config=FaceRecognitionConfig(
            detector_model_path="/missing/yunet.onnx",
            embedding_model_path="/missing/mobilefacenet.onnx",
        ),
        media_root=root,
    )
    unavailable.replace_resident_faces("alice", ["/media/entities/alice/ref.png"])
    assert "alice" not in unavailable.gallery
