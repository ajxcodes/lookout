"""Provisioning, validation, live rebind, and health coverage for issue #289."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.audio_classifier import (
    YamnetAudioClassifierAdapter,
    load_class_map,
    validate_yamnet_pair,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    AudioClassifierConfig,
    CameraConfig,
    LookoutConfig,
    StorageConfig,
)
from lookout.domain.models import EventCategory
from tests.fixtures.audio_samples import wav_bytes

CLASS_MAP_CSV = (
    b"index,mid,display_name\n"
    b"0,a,Dog\n"
    b"1,b,Glass shatter\n"
    b"2,c,Siren\n"
    b'3,d,"Gunshot, gunfire"\n'
    b"4,e,Speech\n"
)
SHORT_CLASS_MAP_CSV = b"index,mid,display_name\n0,a,Dog\n1,b,Siren\n"
MODEL_BYTES = b"\x08\x01smoke-onnx-bytes"
TFLITE_BYTES = b"\x00\x00\x00\x00TFL3xxxx"


class ProvisionedFakeModel:
    """Five-class model seam whose declared width is independent of the map."""

    def __init__(self, class_map_path: str, output_width: int = 5) -> None:
        self.class_names = load_class_map(class_map_path)
        self.output_class_count = output_width
        self.available = True
        self.unavailable_reason: str | None = None
        self.smoke_samples: list[int] = []

    def infer(self, samples: Sequence[float]) -> list[list[float]]:
        self.smoke_samples.append(len(samples))
        scores = [0.02] * self.output_class_count
        if scores:
            scores[0] = 0.94
        return [scores]


def provisioned_factory(
    model_path: str, class_map_path: str, sample_rate: int
) -> ProvisionedFakeModel:
    _ = (model_path, sample_rate)
    return ProvisionedFakeModel(class_map_path)


@pytest.fixture
def audio_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, TestClient]]:
    monkeypatch.setenv("LOOKOUT_MODEL_DIR", str(tmp_path / "models"))
    monkeypatch.delenv("LOOKOUT_DATA_DIR", raising=False)
    data_dir = tmp_path / "data"
    config = LookoutConfig(
        system_name="test-289",
        storage=StorageConfig(
            base_path=str(data_dir),
            database_path=str(data_dir / "lookout.db"),
        ),
        audio_classifier=AudioClassifierConfig(
            model_path="models/yamnet.onnx",
            class_map_path="models/yamnet_class_map.csv",
            confidence_threshold=0.5,
        ),
        cameras=[
            CameraConfig(id="cam1", name="Front", stream_url="rtsp://127.0.0.1/cam1"),
            CameraConfig(id="cam2", name="Back", stream_url="rtsp://127.0.0.1/cam2"),
        ],
    )
    app = create_app(
        config=config,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "config.yaml",
    )
    app.state.audio_model_factory = provisioned_factory
    yield app, TestClient(app)


def _upload(
    client: TestClient,
    *,
    model: tuple[str, bytes, str] = ("yamnet.onnx", MODEL_BYTES, "application/octet-stream"),
    class_map: tuple[str, bytes, str] | None = (
        "yamnet_class_map.csv",
        CLASS_MAP_CSV,
        "text/csv",
    ),
) -> Any:
    files: dict[str, tuple[str, bytes, str]] = {"model": model}
    if class_map is not None:
        files["class_map"] = class_map
    return client.post("/api/settings/audio/model", files=files)


def test_validate_yamnet_pair_accepts_matching_model_and_class_map(tmp_path: Path) -> None:
    """TR-1 (AC1): a matching ONNX model and 5-row class map validate."""
    model = tmp_path / "yamnet.onnx"
    model.write_bytes(MODEL_BYTES)
    class_map = tmp_path / "yamnet_class_map.csv"
    class_map.write_bytes(CLASS_MAP_CSV)

    result = validate_yamnet_pair(model, class_map, model_factory=provisioned_factory)

    assert result.valid is True
    assert result.reason is None
    assert result.class_count == 5
    assert result.smoke_label == "dog_bark"
    assert result.smoke_confidence is not None and result.smoke_confidence >= 0.9


def test_valid_upload_makes_health_available_and_classifies_bark(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-2 (AC1): a valid upload becomes the live capability and labels a bark."""
    app, client = audio_app

    upload = _upload(client)
    assert upload.status_code == 200, upload.text
    assert upload.json()["validation"]["valid"] is True

    health = client.get("/api/health")
    assert health.status_code == 200, health.text
    audio = health.json()["checks"]["audio"]
    assert audio["available"] is True, audio
    assert audio["reason"] is None, audio
    assert audio["class_count"] == 5, audio

    label, confidence, provenance = asyncio.run(
        app.state.audio_classifier.classify_audio(wav_bytes())
    )
    assert label == "dog_bark"
    assert confidence >= 0.9
    assert provenance.provider == "yamnet"


def test_invalid_and_missing_pairs_are_rejected_with_named_reasons_and_keep_the_working_pair(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-3 (AC2): every rejection is named and leaves the working pair active."""
    app, client = audio_app
    assert _upload(client).status_code == 200
    audio_config = app.state.config.audio_classifier
    working_model = audio_config.model_path
    working_class_map = audio_config.class_map_path

    rejected = _upload(client, model=("yamnet.tflite", TFLITE_BYTES, "application/octet-stream"))
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["reason"] == "model_format_unsupported"

    missing = _upload(client, class_map=None)
    assert missing.status_code == 422, missing.text
    assert missing.json()["reason"] == "class_map_not_found"

    mismatch = _upload(client, class_map=("short.csv", SHORT_CLASS_MAP_CSV, "text/csv"))
    assert mismatch.status_code == 422, mismatch.text
    assert mismatch.json()["reason"] == "class_map_model_mismatch"

    invalid_map = _upload(client, class_map=("bad.csv", b"\xff\xfe\x00bad", "text/csv"))
    assert invalid_map.status_code == 422, invalid_map.text
    assert invalid_map.json()["reason"] == "class_map_invalid"

    assert audio_config.model_path == working_model
    assert audio_config.class_map_path == working_class_map
    label, confidence, _ = asyncio.run(app.state.audio_classifier.classify_audio(wav_bytes()))
    assert (label, confidence >= 0.9) == ("dog_bark", True)
    assert client.get("/api/health").json()["checks"]["audio"]["available"] is True


def test_upload_limits_and_containment(
    audio_app: tuple[Any, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-4 (AC2): size limits, traversal-safe installs, and select rejection."""
    app, client = audio_app
    model_dir = app.state.audio_provisioner.model_dir

    import lookout.adapters.web.routes.settings as settings_routes

    monkeypatch.setattr(settings_routes, "MAX_MODEL_BYTES", 8)
    too_large = _upload(client, model=("yamnet.onnx", b"012345678", "application/octet-stream"))
    assert too_large.status_code == 413, too_large.text
    assert too_large.json()["reason"] == "model_too_large"
    monkeypatch.setattr(settings_routes, "MAX_MODEL_BYTES", 64 * 1024 * 1024)

    for filename in ("../../evil.onnx", "..\\evil.onnx"):
        installed = _upload(client, model=(filename, MODEL_BYTES, "application/octet-stream"))
        assert installed.status_code == 200, installed.text

    assert not (model_dir / "evil.onnx").exists()
    assert list(model_dir.glob(".staging-*")) == []

    selected = client.post(
        "/api/settings/audio/model/select",
        json={"model_file": "../evil.onnx", "class_map_file": "yamnet_class_map.csv"},
    )
    assert selected.status_code == 422, selected.text
    assert selected.json()["reason"] == "invalid_filename"

    active_model = Path(app.state.config.audio_classifier.model_path).name
    active_map = Path(app.state.config.audio_classifier.class_map_path).name
    (model_dir / "linked.onnx").symlink_to(model_dir / active_model)
    symlinked = client.post(
        "/api/settings/audio/model/select",
        json={"model_file": "linked.onnx", "class_map_file": active_map},
    )
    assert symlinked.status_code == 422, symlinked.text
    assert symlinked.json()["reason"] == "invalid_filename"


def test_valid_upload_rebinds_the_live_classifier_and_event_service(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-5 (AC4): the live classifier and event service share the new adapter."""
    app, client = audio_app
    old = app.state.audio_classifier

    assert _upload(client).status_code == 200

    assert app.state.audio_classifier is not old
    assert app.state.event_service.audio_classifier is app.state.audio_classifier
    assert app.state.event_service.audio_config is app.state.config.audio_classifier
    status = app.state.audio_classifier.status()
    assert status["available"] is True
    assert status["model_path"] == app.state.config.audio_classifier.model_path
    assert status["class_map_path"] == app.state.config.audio_classifier.class_map_path
    assert status["model_path"].startswith("models/yamnet-")
    assert status["class_map_path"].startswith("models/yamnet-class-map-")


def test_settings_audio_reports_active_paths_and_last_validation_without_restart(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-6 (AC4): the settings snapshot reflects the activated pair immediately."""
    app, client = audio_app
    assert _upload(client).status_code == 200
    audio_config = app.state.config.audio_classifier

    payload = client.get("/api/settings/audio").json()
    assert payload["status"]["available"] is True
    assert payload["status"]["model_path"] == audio_config.model_path
    assert payload["status"]["class_map_path"] == audio_config.class_map_path

    provisioning = payload["provisioning"]
    assert Path(provisioning["resolved_model_path"]).is_file()
    assert Path(provisioning["resolved_class_map_path"]).is_file()
    assert provisioning["model_exists"] is True
    assert provisioning["class_map_exists"] is True

    last = provisioning["last_validation"]
    assert last["valid"] is True
    assert last["reason"] is None
    assert last["checked_at"]
    assert last["model_path"] == audio_config.model_path
    assert last["class_map_path"] == audio_config.class_map_path


def test_audio_controls_persist_and_rebind_without_touching_model_paths(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-7 (AC4): global controls persist and rebind with stable paths."""
    app, client = audio_app
    assert _upload(client).status_code == 200
    audio_config = app.state.config.audio_classifier
    model_path = audio_config.model_path
    class_map_path = audio_config.class_map_path

    response = client.put(
        "/api/settings/audio",
        json={
            "enabled": True,
            "confidence_threshold": 0.72,
            "sound_label_categories": {"dog_bark": None, "siren": "acoustic_anomaly"},
        },
    )
    assert response.status_code == 200, response.text
    assert audio_config.confidence_threshold == 0.72
    assert audio_config.sound_label_categories["siren"] is EventCategory.ACOUSTIC_ANOMALY
    assert audio_config.model_path == model_path
    assert audio_config.class_map_path == class_map_path
    assert app.state.audio_classifier.config.confidence_threshold == 0.72
    assert client.get("/api/settings/audio").json()["config"]["confidence_threshold"] == 0.72


def test_select_existing_pair_validates_before_persisting(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-8 (AC4): an existing pair can be selected by basename after validation."""
    app, client = audio_app
    model_dir = app.state.audio_provisioner.model_dir
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "yamnet-custom.onnx").write_bytes(MODEL_BYTES)
    (model_dir / "yamnet_custom.csv").write_bytes(CLASS_MAP_CSV)

    response = client.post(
        "/api/settings/audio/model/select",
        json={"model_file": "yamnet-custom.onnx", "class_map_file": "yamnet_custom.csv"},
    )
    assert response.status_code == 200, response.text
    audio_config = app.state.config.audio_classifier
    assert audio_config.model_path == "models/yamnet-custom.onnx"
    assert audio_config.class_map_path == "models/yamnet_custom.csv"
    assert client.get("/api/settings/audio").json()["status"]["available"] is True

    missing = client.post(
        "/api/settings/audio/model/select",
        json={"model_file": "missing.onnx", "class_map_file": "yamnet_custom.csv"},
    )
    assert missing.status_code == 422, missing.text
    assert missing.json()["reason"] == "model_not_found"
    assert audio_config.model_path == "models/yamnet-custom.onnx"
    assert audio_config.class_map_path == "models/yamnet_custom.csv"


def test_health_exposes_last_validation_after_rebind(
    audio_app: tuple[Any, TestClient],
) -> None:
    """TR-15 (AC4): health carries the real validation record after activation."""
    app, client = audio_app

    before = client.get("/api/health").json()["checks"]["audio"]
    assert before.get("last_validation") is None

    assert _upload(client).status_code == 200
    audio = client.get("/api/health").json()["checks"]["audio"]
    last = client.get("/api/settings/audio").json()["provisioning"]["last_validation"]

    assert audio["class_count"] == 5
    assert audio["last_validation"]["valid"] is True
    assert audio["last_validation"]["reason"] is None
    assert audio["last_validation"]["checked_at"] == last["checked_at"]


def test_capability_status_includes_class_count_and_disabled_reason() -> None:
    """A status snapshot reports the model width and keeps the existing keys."""
    from types import SimpleNamespace

    config = AudioClassifierConfig(model_path="models/yamnet.onnx")
    model = SimpleNamespace(
        class_names=("Dog", "Siren"),
        output_class_count=5,
        available=True,
        unavailable_reason=None,
    )
    adapter = YamnetAudioClassifierAdapter(config=config, model=model)
    status = adapter.status()
    assert status["class_count"] == 5
    assert status["backend"] == "onnx"
