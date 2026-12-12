"""Per-camera acoustic-classification opt-out coverage for issue #289."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.audio_classifier import YamnetAudioClassifierAdapter
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    AudioClassifierConfig,
    CameraConfig,
    LookoutConfig,
    StorageConfig,
    resolve_record_audio,
)
from lookout.domain.acoustic import resolve_audio_classification_enabled
from lookout.domain.audio import MediaAudioSample
from lookout.domain.frame_window import MediaBounds
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.service import EventProcessingService
from tests.fixtures.audio_samples import (
    DEFAULT_CLASS_NAMES,
    FakeMediaAudioPort,
    FakeYamnetModel,
    wav_bytes,
)

BARK_SCORES = [0.94, 0.02, 0.02, 0.01, 0.01]


def _adapter(config: AudioClassifierConfig) -> YamnetAudioClassifierAdapter:
    return YamnetAudioClassifierAdapter(
        config=config, model=FakeYamnetModel(BARK_SCORES, DEFAULT_CLASS_NAMES)
    )


def _service(
    *,
    cam1_disabled: bool,
    media_audio: FakeMediaAudioPort | None = None,
) -> EventProcessingService:
    audio_config = AudioClassifierConfig(model_path="models/yamnet.onnx")
    config = SimpleNamespace(
        cameras=[
            SimpleNamespace(
                id="cam1",
                audio_classification_enabled=False if cam1_disabled else None,
            ),
            SimpleNamespace(id="cam2", audio_classification_enabled=None),
        ],
        audio_classifier=audio_config,
    )
    return EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=_adapter(audio_config),
        media_audio=media_audio,  # type: ignore[arg-type]
        config=config,
    )


def _event(event_id: str, camera_id: str, at: datetime) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id=camera_id,
        timestamp=at,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary=f"Unclassified activity on camera {camera_id}",
        media_uri=f"/media/events/{event_id}.mp4",
    )


def test_per_camera_disable_reports_audio_disabled_while_other_cameras_classify() -> None:
    """TR-9 (AC3): an explicit camera opt-out stops only that camera's label."""
    service = _service(cam1_disabled=True)

    disabled = await_ingest(service, "cam1")
    classifying = await_ingest(service, "cam2")

    classification = disabled.metadata["audio_classification"]
    assert classification["status"] == "audio_disabled"
    assert classification["reason"] == "audio_disabled"
    assert "label" not in classification
    assert disabled.metadata["audio_reason"] == "audio_disabled"

    assert classifying.metadata["audio_classification"]["label"] == "dog_bark"
    assert classifying.metadata["audio_classification"]["status"] == "audio_analyzed"


def await_ingest(service: EventProcessingService, camera_id: str) -> Any:
    """Run one ingest synchronously without leaking an event loop."""
    import asyncio

    return asyncio.run(service.ingest_raw_event(camera_id, {"audio": wav_bytes()}))


def test_pass2_enrichment_honors_per_camera_disable_without_extracting_audio() -> None:
    """TR-10 (AC3): the opt-out skips ffmpeg extraction for that camera only."""
    import asyncio

    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    port = FakeMediaAudioPort(MediaAudioSample(wav_bytes(1.0), 1.0, True))
    service = _service(cam1_disabled=True, media_audio=port)
    bounds = MediaBounds(start=start, end=start + timedelta(seconds=1.0))

    disabled = _event("pass2-cam1", "cam1", start)
    asyncio.run(service.repository.save(disabled))
    enriched_disabled = asyncio.run(
        service.enrich_event_from_media(disabled.id, frame_samples=[], media_bounds=bounds)
    )
    assert enriched_disabled is not None
    classification = enriched_disabled.metadata["audio_classification"]
    assert classification["status"] == "audio_disabled"
    assert classification["reason"] == "audio_disabled"
    assert port.calls == []

    classifying = _event("pass2-cam2", "cam2", start)
    asyncio.run(service.repository.save(classifying))
    enriched = asyncio.run(
        service.enrich_event_from_media(classifying.id, frame_samples=[], media_bounds=bounds)
    )
    assert enriched is not None
    assert enriched.metadata["audio_classification"]["label"] == "dog_bark"
    assert len(port.calls) == 1


@pytest.fixture
def configured_app(tmp_path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, TestClient]:
    monkeypatch.setenv("LOOKOUT_MODEL_DIR", str(tmp_path / "models"))
    monkeypatch.delenv("LOOKOUT_DATA_DIR", raising=False)
    data_dir = tmp_path / "data"
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(data_dir), database_path=str(data_dir / "lookout.db")),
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
    adapter = _adapter(config.audio_classifier)
    app.state.audio_classifier = adapter
    app.state.event_service.audio_classifier = adapter
    app.state.event_service.audio_config = config.audio_classifier
    return app, TestClient(app)


def test_camera_settings_patch_persists_audio_opt_out_and_diagnostics_reflect_it(
    configured_app: tuple[Any, TestClient],
) -> None:
    """TR-11 (AC3): PATCH persists the tri-state and diagnostics report it."""
    app, client = configured_app
    config = app.state.config
    record_audio_before = {cam.id: resolve_record_audio(cam, config) for cam in config.cameras}

    patched = client.patch(
        "/api/cameras/cam1/settings", json={"audio_classification_enabled": False}
    )
    assert patched.status_code == 200, patched.text

    cam1 = next(cam for cam in config.cameras if cam.id == "cam1")
    assert cam1.audio_classification_enabled is False

    diag1 = client.get("/api/cameras/cam1/diagnostics")
    assert diag1.status_code == 200, diag1.text
    audio1 = diag1.json()["audio"]
    assert audio1["enabled"] is False
    assert audio1["status"] == "audio_disabled"
    assert audio1["classifier_enabled"] is True

    diag2 = client.get("/api/cameras/cam2/diagnostics")
    assert diag2.status_code == 200, diag2.text
    assert diag2.json()["audio"]["enabled"] is True

    assert resolve_audio_classification_enabled("cam1", config) is False
    assert resolve_audio_classification_enabled("cam2", config) is True
    assert {
        cam.id: resolve_record_audio(cam, config) for cam in config.cameras
    } == record_audio_before


def test_global_disable_keeps_the_audio_classifier_disabled_reason() -> None:
    """An inherited global disable never masquerades as a camera opt-out."""
    import asyncio

    audio_config = AudioClassifierConfig(model_path="models/yamnet.onnx", enabled=False)
    config = SimpleNamespace(
        cameras=[SimpleNamespace(id="cam1", audio_classification_enabled=None)],
        audio_classifier=audio_config,
    )
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=YamnetAudioClassifierAdapter(config=audio_config),
        config=config,
    )
    event = asyncio.run(service.ingest_raw_event("cam1", {"audio": wav_bytes()}))
    classification = event.metadata["audio_classification"]
    assert classification["status"] == "audio_disabled"
    assert classification["reason"] == "audio_classifier_disabled"
