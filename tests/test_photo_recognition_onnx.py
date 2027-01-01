"""ONNX visual embedding backend and Pillow fallback tests."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

import lookout.adapters.photo_recognition as photo_recognition_module
from lookout.adapters.photo_recognition import (
    OnnxVisualEmbeddingBackend,
    PhotoDescriptor,
    PhotoRecognitionAdapter,
    PillowAppearanceBackend,
)
from lookout.config.schema import PhotoRecognitionConfig, VehicleConfig
from lookout.domain.models import BoundingBox

CAR_BOX = BoundingBox("car", 0.9, 0.05, 0.05, 0.55, 0.55)


def _png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _render_vehicle(body: tuple[int, int, int] = (120, 128, 140)) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 80, 200, 165], fill=body)
    draw.rectangle([65, 92, 155, 128], fill=(40, 70, 130))
    draw.ellipse([45, 150, 85, 190], fill=(25, 25, 25))
    draw.ellipse([140, 150, 180, 190], fill=(25, 25, 25))
    return image


def _frame_with(reference: Image.Image) -> bytes:
    frame = Image.new("RGB", (440, 440), (245, 246, 248))
    frame.paste(reference, (int(CAR_BOX.x_min * 440), int(CAR_BOX.y_min * 440)))
    buffer = BytesIO()
    frame.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


class _FakeSession:
    def __init__(self, output: list[float]) -> None:
        self.output = output

    def run(self, _outputs: Any, _feed: dict[str, Any]) -> list[Any]:
        return [np.asarray([self.output], dtype=np.float32)]


class _ScriptedBackend:
    name = "onnx-visual-embeddings"
    available = True
    unavailable_reason = None

    def __init__(self, embeddings: list[list[float]]) -> None:
        self._embeddings = embeddings
        self._index = 0

    def describe(self, image: Any) -> PhotoDescriptor:
        vector = self._embeddings[min(self._index, len(self._embeddings) - 1)]
        self._index += 1
        return PhotoDescriptor(
            chroma=(),
            ahash=0,
            bits=0,
            color_layout=(),
            embedding=tuple(vector),
        )


def _vehicle(photo: str) -> VehicleConfig:
    return VehicleConfig(id="vehicle-silver", name="Silver Sedan", enrolled_photos=[photo])


def test_onnx_photo_backend_uses_cosine_similarity(tmp_path: Path) -> None:
    root = tmp_path / "data"
    ref = root / "entities" / "vehicle-silver" / "ref.png"
    ref.parent.mkdir(parents=True)
    ref.write_bytes(_png(_render_vehicle()))
    photo = "/media/entities/vehicle-silver/ref.png"
    frame = _frame_with(_render_vehicle())

    backend = OnnxVisualEmbeddingBackend(session=_FakeSession([1.0, 0.0, 0.0]))
    descriptor = backend.describe(_render_vehicle())
    assert descriptor is not None
    assert descriptor.embedding is not None
    assert descriptor.embedding == pytest.approx((1.0, 0.0, 0.0))

    adapter = PhotoRecognitionAdapter(root, backend=backend)
    matches = adapter.match_boxes(
        [CAR_BOX], ["vehicle"], frame, pets=[], vehicles=[_vehicle(photo)]
    )
    assert "vehicle-silver" in matches.get(0, {})
    assert matches[0]["vehicle-silver"] >= 0.9

    orthogonal = PhotoRecognitionAdapter(
        root,
        backend=_ScriptedBackend([[0.0, 1.0, 0.0], [1.0, 0.0, 0.0]]),
    )
    rejected = orthogonal.match_boxes(
        [CAR_BOX], ["vehicle"], frame, pets=[], vehicles=[_vehicle(photo)]
    )
    assert rejected == {}

    embedding_desc = PhotoDescriptor((), 0, 0, (), embedding=(1.0, 0.0, 0.0))
    baseline_desc = PillowAppearanceBackend().describe(_render_vehicle())
    assert baseline_desc is not None
    assert PhotoRecognitionAdapter._similarity(embedding_desc, baseline_desc) == 0.0
    assert PhotoRecognitionAdapter._similarity(baseline_desc, embedding_desc) == 0.0


def test_photo_backend_falls_back_to_pillow_when_onnx_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    ref = root / "entities" / "vehicle-silver" / "ref.png"
    ref.parent.mkdir(parents=True)
    ref.write_bytes(_png(_render_vehicle()))
    photo = "/media/entities/vehicle-silver/ref.png"

    fallback = PhotoRecognitionAdapter(
        root,
        config=PhotoRecognitionConfig(model_path="/missing/mobilenetv3_small.onnx"),
    )
    assert fallback.backend_name == "pillow-appearance"
    assert fallback.status()["available"] is True
    assert fallback.status()["onnx_available"] is False
    assert fallback.status()["fallback_reason"] == "model_not_found"
    matches = fallback.match_boxes(
        [CAR_BOX],
        ["vehicle"],
        _frame_with(_render_vehicle()),
        pets=[],
        vehicles=[_vehicle(photo)],
    )
    assert "vehicle-silver" in matches.get(0, {})

    def _explode(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ONNX backend must not be constructed for backend=pillow")

    monkeypatch.setattr(photo_recognition_module, "OnnxVisualEmbeddingBackend", _explode)
    pillow_only = PhotoRecognitionAdapter(
        root, config=PhotoRecognitionConfig(backend="pillow", model_path="/missing/model.onnx")
    )
    assert pillow_only.backend_name == "pillow-appearance"
    assert pillow_only.status()["onnx_available"] is False
    assert pillow_only.status()["fallback_reason"] is None

    class _UnavailableBackend:
        name = "unavailable"
        available = False
        unavailable_reason = "no embedding model configured"

        def describe(self, _image: object) -> None:
            return None

    explicit = PhotoRecognitionAdapter(
        root,
        backend=_UnavailableBackend(),
        config=PhotoRecognitionConfig(model_path="/missing/model.onnx"),
    )
    assert explicit.backend_name == "unavailable"
    assert explicit.status()["available"] is False
    assert explicit.status()["fallback_reason"] is None
