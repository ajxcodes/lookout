"""Settings/health identity-model status and configuration default tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.web.app import create_app
from lookout.config.loader import load_config
from lookout.config.schema import (
    FaceRecognitionConfig,
    LookoutConfig,
    PhotoRecognitionConfig,
    StorageConfig,
)

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"


class _FakeAvailableFace:
    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "available": True,
            "backend": "onnx",
            "reason": None,
            "model_name": "mobilefacenet",
            "detector_model_path": "models/yunet.onnx",
            "embedding_model_path": "models/mobilefacenet.onnx",
            "detector_available": True,
            "embedding_available": True,
            "detector_reason": None,
            "embedding_reason": None,
            "execution_provider": "CPUExecutionProvider",
            "gallery_embeddings": 1,
        }


def test_settings_vision_and_health_expose_identity_model_status(tmp_path: Path) -> None:
    data = tmp_path / "data"
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(data), database_path=str(data / "lookout.db"))
    )
    with TestClient(create_app(config=config)) as client:
        vision_response = client.get("/api/settings/vision")
        assert vision_response.status_code == 200, vision_response.text
        vision = vision_response.json()
        assert vision["face"]["available"] is False
        assert vision["face"]["reason"] == "not_configured"
        assert vision["photo"]["backend"] == "pillow-appearance"
        assert vision["photo"]["onnx_available"] is False
        assert vision["photo"]["fallback_reason"] == "model_not_found"
        provisioning = vision["provisioning"]
        assert provisioning["model_dir"]
        assert provisioning["face"]["detector_model_path"]
        assert provisioning["face"]["detector_exists"] is False
        assert provisioning["face"]["embedding_model_path"]
        assert provisioning["face"]["embedding_exists"] is False
        assert provisioning["photo"]["model_path"]
        assert provisioning["photo"]["exists"] is False

        health_response = client.get("/health")
        assert health_response.status_code in (200, 503), health_response.text
        health = health_response.json()
        assert health["status"] == "ok"
        reasons = health.get("reasons") or []
        assert "not_configured" not in reasons
        assert "model_not_found" not in reasons
        checks = health["checks"]
        assert checks["face_recognition"]["available"] is False
        assert checks["face_recognition"]["reason"] == "not_configured"
        assert checks["photo_recognition"]["backend"] == "pillow-appearance"
        assert checks["photo_recognition"]["onnx_available"] is False
        assert checks["photo_recognition"]["fallback_reason"] == "model_not_found"

        client.app.state.face_recognition = _FakeAvailableFace()
        updated_vision = client.get("/api/settings/vision").json()
        assert updated_vision["face"]["available"] is True
        updated_health = client.get("/health").json()
        assert updated_health["checks"]["face_recognition"]["available"] is True


def test_identity_config_defaults_and_example_and_ui_status_wiring() -> None:
    assert FaceRecognitionConfig().detector_model_path == "models/yunet.onnx"
    assert FaceRecognitionConfig().embedding_model_path == "models/mobilefacenet.onnx"
    assert FaceRecognitionConfig().model_name == "mobilefacenet"
    assert PhotoRecognitionConfig().backend == "auto"
    assert PhotoRecognitionConfig().model_path == "models/mobilenetv3_small.onnx"
    assert PhotoRecognitionConfig().input_size == 224

    example = load_config(REPO_ROOT / "config.example.yaml")
    assert example.face_recognition.detector_model_path == "models/yunet.onnx"
    assert example.face_recognition.embedding_model_path == "models/mobilefacenet.onnx"
    assert example.face_recognition.model_name == "mobilefacenet"
    assert example.photo_recognition.backend == "auto"
    assert example.photo_recognition.model_path == "models/mobilenetv3_small.onnx"
    assert example.photo_recognition.input_size == 224

    html = (STATIC / "index.html").read_text(encoding="utf-8")
    settings_js = (STATIC / "js/components/settings-modal.js").read_text(encoding="utf-8")
    assert "face-recognition-status" in html
    assert "photo-recognition-status" in html
    section_start = html.index('id="section-ai"')
    section_end = html.index("</section>", section_start)
    ai_panel = html[section_start:section_end]
    assert "face-recognition-status" in ai_panel
    assert "photo-recognition-status" in ai_panel
    assert "api/settings/vision" in settings_js
    assert html.count("data-settings-tab=") == 13
    assert html.count("data-settings-panel=") == 13
