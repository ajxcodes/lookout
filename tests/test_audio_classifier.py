"""Unit tests for model-backed YAMNet acoustic classification."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from lookout.adapters.audio_classifier import (
    YamnetAudioClassifierAdapter,
    audioset_label,
    resolve_acoustic_category,
)
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.memory.notification import MockNotificationAdapter
from lookout.config.schema import AudioClassifierConfig, CameraConfig, LookoutConfig
from lookout.domain.audio import MediaAudioSample
from lookout.domain.frame_window import MediaBounds
from lookout.domain.models import (
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)
from lookout.domain.service import EventProcessingService
from lookout.ports.egress import AudioClassifierPort
from tests.fixtures.audio_samples import (
    FakeMediaAudioPort,
    FakeYamnetModel,
    ScoreByClassYamnetModel,
    WindowedYamnetModel,
    silence_then_tone_wav,
    wav_bytes,
)
from tests.fixtures.inference_samples import (
    BARK_SOUND_ALARM_SAMPLE,
    LOW_CONFIDENCE_GLASS_BREAK_AUDIO,
)


def _bark_adapter() -> YamnetAudioClassifierAdapter:
    return YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]),
    )


def _service(
    model: object,
    *,
    media_audio: object | None = None,
    notification: MockNotificationAdapter | None = None,
) -> EventProcessingService:
    return EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=notification,
        audio_classifier=YamnetAudioClassifierAdapter(
            config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
            model=model,
        ),
        media_audio=media_audio,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_yamnet_adapter_classifies_from_model_scores() -> None:
    """TR-1: model scores produce the taxonomy label, confidence, and provenance."""
    adapter = _bark_adapter()
    label, confidence, provenance = await adapter.classify_audio(wav_bytes())

    assert label == "dog_bark"
    assert confidence >= 0.90
    assert provenance.provider == "yamnet"
    assert provenance.model_name == "models/yamnet.onnx"


@pytest.mark.asyncio
async def test_unavailable_model_never_emits_a_label() -> None:
    """TR-2: ASCII tokens in the payload never produce a label without a model."""
    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="/nonexistent/yamnet.onnx")
    )
    status = adapter.status()
    assert status["available"] is False
    assert status["reason"] == "model_not_found"

    label, confidence, provenance = await adapter.classify_audio(b"dog_bark glass_break siren")
    assert label == ""
    assert confidence == 0.0
    assert provenance.abstain_reason == "model_not_found"

    # The service still processes the event, but persists capability, not a label.
    service = EventProcessingService(repository=InMemoryEventRepository(), audio_classifier=adapter)
    event = await service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": b"dog_bark glass_break siren",
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )
    classification = event.metadata["audio_classification"]
    assert event.category == EventCategory.ABSTAINED
    assert "label" not in classification
    assert classification["status"] == "audio_unavailable"
    assert classification["reason"] == "model_not_found"
    assert event.metadata["abstain_reason"] == "sound_trigger_without_confident_audio"


@pytest.mark.asyncio
async def test_bark_is_benign_persisted_and_not_a_sound_notification() -> None:
    """TR-3 (AC1/AC4): a bark is a benign pet signal, never a sound alarm."""
    notifier = MockNotificationAdapter()
    service = _service(FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]), notification=notifier)
    event = await service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": wav_bytes(),
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )

    assert event.category == EventCategory.ABSTAINED
    classification = event.metadata["audio_classification"]
    assert classification["label"] == "dog_bark"
    assert classification["benign"] is True
    assert classification["pet_vocalization"] is True
    assert "sound" not in service.classify_event_types(event)
    assert len(notifier.sent_notifications) == 0


@pytest.mark.asyncio
async def test_emergency_labels_escalate_and_low_confidence_abstains() -> None:
    """TR-4 (AC2): confident emergencies escalate; a weak score abstains by name."""
    for class_name in ("Glass shatter", "Siren", "Gunshot, gunfire"):
        service = _service(ScoreByClassYamnetModel(class_name, 0.95))
        event = await service.ingest_raw_event(
            "wyze_cam",
            {
                "audio": wav_bytes(),
                "metadata": {"alarm_type": "Sound", "trigger": "sound"},
            },
        )
        assert event.category == EventCategory.ACOUSTIC_ANOMALY, class_name
        assert event.threat_level == ThreatLevel.HIGH
        assert "sound" in service.classify_event_types(event)

    low_service = _service(ScoreByClassYamnetModel("Glass shatter", 0.20))
    low = await low_service.ingest_raw_event(
        "wyze_cam",
        {
            "audio": wav_bytes(),
            "metadata": {"alarm_type": "Sound", "trigger": "sound"},
        },
    )
    assert low.category == EventCategory.ABSTAINED
    assert low.metadata["abstain_reason"] == "low_confidence"
    assert "sound" not in low_service.classify_event_types(low)


@pytest.mark.asyncio
async def test_stage1_and_pass2_share_one_label_for_the_same_clip() -> None:
    """TR-5 (AC5): ingestion and media enrichment classify through one path."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    port = FakeMediaAudioPort(MediaAudioSample(wav_bytes(1.0), 1.0, True))
    service = _service(FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]), media_audio=port)

    ingested = await service.ingest_raw_event("cam", {"audio": wav_bytes(1.0)})
    stage1 = ingested.metadata["audio_classification"]

    event = CameraEvent(
        id="parity-1",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/parity.mp4",
    )
    await service.repository.save(event)
    enriched = await service.enrich_event_from_media(
        event.id,
        frame_samples=[],
        media_bounds=MediaBounds(start=start, end=start + timedelta(seconds=1.0)),
    )
    assert enriched is not None
    pass2 = enriched.metadata["audio_classification"]

    assert (stage1["label"], round(stage1["confidence"], 2)) == (
        pass2["label"],
        round(pass2["confidence"], 2),
    )
    assert pass2["status"] == "audio_analyzed"
    assert port.calls[0]["media_uri"] == "/media/events/parity.mp4"


@pytest.mark.asyncio
async def test_pass2_extracts_audio_from_media_and_clamps_to_bounds() -> None:
    """TR-6 (AC7): a long window is clamped to the real 4 s media and reported partial."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    bounds = MediaBounds(start=start, end=start.replace(second=4))
    port = FakeMediaAudioPort(MediaAudioSample(wav_bytes(4.0), 4.0, True))
    service = _service(FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]), media_audio=port)
    event = CameraEvent(
        id="partial-1",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/partial.mp4",
        metadata={
            "window": {
                "start": start.isoformat(),
                "end": start.replace(second=10).isoformat(),
            }
        },
    )
    await service.repository.save(event)

    enriched = await service.enrich_event_from_media(
        event.id, frame_samples=[], media_bounds=bounds
    )

    assert enriched is not None
    classification = enriched.metadata["audio_classification"]
    assert classification["status"] == "audio_partial"
    assert classification["reason"] == "audio_shorter_than_window"
    assert classification["audio_duration_seconds"] == 4.0
    assert classification["audio_started_at"] == bounds.start.isoformat()
    assert port.calls[0]["start_offset"] == 0.0
    assert port.calls[0]["duration"] == 4.0


@pytest.mark.asyncio
async def test_unavailable_media_and_disabled_record_audio_report_named_states() -> None:
    """TR-7 (AC8/AC9): missing media and disabled audio never fabricate a label."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    for reason, expected_status in (
        ("media_unavailable", "audio_unavailable"),
        ("record_audio_disabled", "audio_disabled"),
    ):
        port = FakeMediaAudioPort(MediaAudioSample(b"", 0.0, False, reason))
        service = _service(FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]), media_audio=port)
        event = CameraEvent(
            id=f"state-{reason}",
            camera_id="cam",
            timestamp=start,
            category=EventCategory.ABSTAINED,
            threat_level=ThreatLevel.INFO,
            summary="Unclassified activity on camera cam",
            media_uri="/media/events/silent.mp4",
        )
        await service.repository.save(event)

        enriched = await service.enrich_event_from_media(event.id, frame_samples=[])

        assert enriched is not None
        classification = enriched.metadata["audio_classification"]
        assert classification["status"] == expected_status
        assert classification["reason"] == reason
        assert "label" not in classification


@pytest.mark.asyncio
async def test_event_processing_service_acoustic_anomaly_escalation() -> None:
    """A confident emergency audio stub escalates to ACOUSTIC_ANOMALY/HIGH."""
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=_StubAudio("glass_break", 0.95),
    )
    processed = await service.ingest_raw_event(
        "cam-living-room", {"image": b"camera snapshot", "audio": b"glass breaks"}
    )
    assert processed.category == EventCategory.ACOUSTIC_ANOMALY
    assert processed.threat_level == ThreatLevel.HIGH


def test_audio_classifier_implements_audio_classifier_port() -> None:
    """The adapter still satisfies the runtime-checked classifier port."""
    adapter = YamnetAudioClassifierAdapter()
    assert isinstance(adapter, AudioClassifierPort)


class _StubVision:
    """Vision stub for a confident, catalog-backed pet result on the bark sample."""

    def __init__(self, category: EventCategory, confidence: float = 0.95) -> None:
        self.category = category
        self.confidence = confidence

    async def analyze_scene(
        self, image_bytes: bytes, prompt: str | None = None
    ) -> tuple[EventCategory, DetectionMetrics, InferenceProvenance]:
        return (
            self.category,
            DetectionMetrics(confidence=self.confidence),
            InferenceProvenance(
                provider="gemini",
                model_name="gemini-3.5-flash-lite",
                latency_ms=1.0,
                confidence=self.confidence,
            ),
        )


class _StubAudio:
    """Classifier stub returning a fixed label/confidence with YAMNet provenance."""

    def __init__(self, label: str, confidence: float) -> None:
        self.label = label
        self.confidence = confidence

    async def classify_audio(self, audio_bytes: bytes) -> tuple[str, float, InferenceProvenance]:
        return (
            self.label,
            self.confidence,
            InferenceProvenance(
                provider="yamnet",
                model_name="models/yamnet.onnx",
                latency_ms=1.0,
                confidence=self.confidence,
                raw_output=f"{self.label}:{self.confidence:.2f}",
            ),
        )


@pytest.mark.asyncio
async def test_bark_sound_alarm_sample_is_not_acoustic_anomaly() -> None:
    """TR-15 (AC4): the sampled Sound/bark event stays a benign pet event."""
    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        vision_inference=_StubVision(EventCategory.KNOWN_PET, 0.95),
        audio_classifier=_StubAudio("dog_bark", 0.89),
    )
    event = await service.ingest_raw_event("cam-porch", BARK_SOUND_ALARM_SAMPLE)
    assert event.category == EventCategory.KNOWN_PET
    assert "Sound alarm" not in event.summary
    assert event.metadata["audio_classification"]["label"] == "dog_bark"
    assert event.metadata["audio_classification"]["benign"] is True
    assert event.metadata["audio_classification"]["pet_vocalization"] is True


@pytest.mark.asyncio
async def test_low_confidence_audio_abstains_in_both_passes() -> None:
    """TR-16 (AC6): below-threshold audio abstains in ingest and enrichment."""
    repo = InMemoryEventRepository()
    service = EventProcessingService(
        repository=repo,
        audio_classifier=_StubAudio("glass_break", 0.05),
    )
    ingested = await service.ingest_raw_event(
        "cam", {"image": b"camera frame", "audio": LOW_CONFIDENCE_GLASS_BREAK_AUDIO}
    )
    assert ingested.category == EventCategory.ABSTAINED
    assert ingested.threat_level == ThreatLevel.INFO
    assert ingested.metadata["abstain_reason"] == "low_confidence"

    event = CameraEvent(
        id="low-conf-1",
        camera_id="cam",
        timestamp=datetime.now(UTC),
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
    )
    await repo.save(event)
    enriched = await service.enrich_event_from_media(
        event.id,
        frame_samples=[],
        audio_bytes=LOW_CONFIDENCE_GLASS_BREAK_AUDIO,
    )
    assert enriched is not None
    assert enriched.category == EventCategory.ABSTAINED
    assert enriched.threat_level == ThreatLevel.INFO
    assert enriched.metadata["abstain_reason"] == "low_confidence"


def test_sound_taxonomy_uses_configurable_label_category_table() -> None:
    """TR-17 (AC5): the default table and a user override are honored."""
    config = AudioClassifierConfig()
    for label in ("car_alarm", "smoke_alarm", "siren", "glass_break", "gunshot", "scream"):
        assert config.sound_label_categories[label] == EventCategory.ACOUSTIC_ANOMALY
    for label in (
        "bark",
        "dog_bark",
        "doorbell",
        "speech",
        "other",
        "ambient",
        "silence",
        "alarm",
    ):
        assert config.sound_label_categories[label] is None

    override = AudioClassifierConfig(
        sound_label_categories={"car_alarm": EventCategory.SECURITY_INTRUSION}
    )
    assert resolve_acoustic_category("car_alarm", 0.9, override) == (
        EventCategory.SECURITY_INTRUSION,
        None,
    )


def test_audioset_label_maps_silence_to_silence() -> None:
    """TR-1/AC3 (#312): Silence maps to silence and is benign, not other."""
    assert audioset_label("Silence") == "silence"
    assert audioset_label("Dog bark") == "dog_bark"
    assert resolve_acoustic_category("silence", 0.99, AudioClassifierConfig()) == (
        None,
        "benign_label",
    )


@pytest.mark.asyncio
async def test_silence_windows_do_not_mask_bark_window() -> None:
    """TR-1 (AC1): silence windows must not mask a real bark window."""

    class _RowsModel:
        class_names = ("Silence", "Dog", "Speech")

        def infer(self, samples):
            rows = [[1.0, 0.01, 0.01] for _ in range(15)]
            rows.append([0.01, 0.95, 0.01])
            return rows

    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=_RowsModel(),
    )
    label, confidence, provenance = await adapter.classify_audio(wav_bytes(2.0))

    assert label == "dog_bark"
    assert confidence >= 0.5
    assert label != "other"
    assert label != "silence"
    assert provenance.provider == "yamnet"


@pytest.mark.asyncio
async def test_specific_bark_beats_generic_animal_other_in_same_window() -> None:
    """TR-2 (AC1 edge): specific bark beats generic Animal/other in same window."""

    class _RowsModel:
        class_names = ("Animal", "Dog", "Bark", "Silence")

        def infer(self, samples):
            return [[0.998, 0.985, 0.705, 0.001]]

    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=_RowsModel(),
    )
    label, confidence, _provenance = await adapter.classify_audio(wav_bytes(1.0))

    assert label == "dog_bark"
    assert confidence >= 0.5


@pytest.mark.asyncio
async def test_genuinely_silent_segment_abstains_as_silence() -> None:
    """TR-3 (AC2): genuine silence maps to silence and benign abstain."""

    class _RowsModel:
        class_names = ("Silence", "Dog", "Speech")

        def infer(self, samples):
            return [[0.99, 0.01, 0.01] for _ in range(5)]

    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=_RowsModel(),
    )
    label, confidence, _provenance = await adapter.classify_audio(wav_bytes(1.0))

    assert label == "silence"
    assert confidence >= 0.9
    assert resolve_acoustic_category(label, confidence, AudioClassifierConfig()) == (
        None,
        "benign_label",
    )


@pytest.mark.asyncio
async def test_enrichment_falls_back_to_continuous_audio_when_provider_clip_has_no_audio_track() -> (  # noqa: E501
    None
):
    """TR-4 (AC3): no-audio provider clip falls back to continuous segment audio."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    port = FakeMediaAudioPort(MediaAudioSample(b"", 0.0, False, "no_audio_track"))

    async def _continuous_source(camera_id: str, window: object, requested: float | None):
        assert camera_id == "cam"
        return MediaAudioSample(wav_bytes(1.0), 1.0, True)

    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=YamnetAudioClassifierAdapter(
            config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
            model=FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]),
        ),
        media_audio=port,  # type: ignore[arg-type]
        continuous_audio_source=_continuous_source,  # type: ignore[arg-type]
    )
    event = CameraEvent(
        id="fallback-1",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/silent.mp4",
        metadata={
            "window": {
                "start": start.isoformat(),
                "end": (start + timedelta(seconds=4)).isoformat(),
            }
        },
    )
    await service.repository.save(event)

    enriched = await service.enrich_event_from_media(
        event.id,
        frame_samples=[],
        media_bounds=MediaBounds(start=start, end=start + timedelta(seconds=10)),
    )

    assert enriched is not None
    classification = enriched.metadata["audio_classification"]
    assert classification["label"] == "dog_bark"
    assert classification["source"] == "continuous_segment"
    assert classification["fallback_attempted"] is True


@pytest.mark.asyncio
async def test_enrichment_fallback_silent_provider_audio_uses_continuous_source() -> None:
    """TR-5 (AC3/AC2): silent provider audio falls back; silence fallback stays benign."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    bounds = MediaBounds(start=start, end=start + timedelta(seconds=10))

    class _FlipModel:
        class_names = ("Silence", "Dog", "Speech")

        def __init__(self) -> None:
            self.calls = 0

        def infer(self, samples):
            self.calls += 1
            if self.calls == 1:
                return [[0.99, 0.01, 0.01]]
            return [[0.01, 0.95, 0.01]]

    silent_provider = FakeMediaAudioPort(MediaAudioSample(wav_bytes(1.0), 1.0, True))

    async def _bark_source(camera_id: str, window: object, requested: float | None):
        return MediaAudioSample(wav_bytes(1.0), 1.0, True)

    service = EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=YamnetAudioClassifierAdapter(
            config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
            model=_FlipModel(),
        ),
        media_audio=silent_provider,  # type: ignore[arg-type]
        continuous_audio_source=_bark_source,  # type: ignore[arg-type]
    )
    event = CameraEvent(
        id="fallback-silence-1",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/quiet.mp4",
        metadata={
            "window": {
                "start": start.isoformat(),
                "end": (start + timedelta(seconds=4)).isoformat(),
            }
        },
    )
    await service.repository.save(event)
    enriched = await service.enrich_event_from_media(
        event.id, frame_samples=[], media_bounds=bounds
    )
    assert enriched is not None
    classification = enriched.metadata["audio_classification"]
    assert classification["label"] == "dog_bark"
    assert classification["source"] == "continuous_segment"
    assert classification["fallback_attempted"] is True

    class _AlwaysSilence:
        class_names = ("Silence", "Dog", "Speech")

        def infer(self, samples):
            return [[0.99, 0.01, 0.01]]

    async def _silent_source(camera_id: str, window: object, requested: float | None):
        return MediaAudioSample(wav_bytes(1.0), 1.0, True)

    service2 = EventProcessingService(
        repository=InMemoryEventRepository(),
        audio_classifier=YamnetAudioClassifierAdapter(
            config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
            model=_AlwaysSilence(),
        ),
        media_audio=FakeMediaAudioPort(MediaAudioSample(wav_bytes(1.0), 1.0, True)),  # type: ignore[arg-type]
        continuous_audio_source=_silent_source,  # type: ignore[arg-type]
    )
    event2 = CameraEvent(
        id="fallback-silence-2",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/quiet2.mp4",
        metadata={
            "window": {
                "start": start.isoformat(),
                "end": (start + timedelta(seconds=4)).isoformat(),
            }
        },
    )
    await service2.repository.save(event2)
    enriched2 = await service2.enrich_event_from_media(
        event2.id, frame_samples=[], media_bounds=bounds
    )
    assert enriched2 is not None
    classification2 = enriched2.metadata["audio_classification"]
    assert classification2["label"] == "silence"
    assert classification2["fallback_attempted"] is True
    assert enriched2.category == EventCategory.ABSTAINED


@pytest.mark.asyncio
async def test_audio_source_metadata_present_for_provider_clip() -> None:
    """TR-6 (AC4 regression): normal provider-clip classification records source metadata."""
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    port = FakeMediaAudioPort(MediaAudioSample(wav_bytes(1.0), 1.0, True))
    service = _service(FakeYamnetModel([0.94, 0.02, 0.02, 0.01, 0.01]), media_audio=port)
    event = CameraEvent(
        id="source-meta-1",
        camera_id="cam",
        timestamp=start,
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera cam",
        media_uri="/media/events/bark.mp4",
    )
    await service.repository.save(event)

    enriched = await service.enrich_event_from_media(
        event.id,
        frame_samples=[],
        media_bounds=MediaBounds(start=start, end=start + timedelta(seconds=1.0)),
    )

    assert enriched is not None
    classification = enriched.metadata["audio_classification"]
    assert classification["source"] == "provider_clip"
    assert classification["fallback_attempted"] is False


@pytest.mark.asyncio
async def test_silence_then_bark_windowed_classifies_as_dog_bark_not_silence() -> None:
    """TR-1: 15s silence followed by 4s bark classifies as dog_bark, not silence/other."""
    class_names = ("Silence", "Dog", "Speech", "Glass shatter")
    silence_rows = [[0.99, 0.003, 0.004, 0.003]] * 15
    bark_rows = [[0.01, 0.95, 0.02, 0.02]] * 4
    model = WindowedYamnetModel(silence_rows + bark_rows, class_names=class_names)
    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=model,
    )

    label, confidence, provenance = await adapter.classify_audio(
        silence_then_tone_wav(silence_seconds=15.0, tone_seconds=4.0)
    )

    assert label == "dog_bark"
    assert confidence >= 0.9
    assert label not in {"other", "silence"}
    assert provenance.provider == "yamnet"


@pytest.mark.asyncio
async def test_silence_then_bark_notifies_once_when_pet_vocalization_opted_in_else_zero() -> None:
    """TR-2: same silence+bark event notifies once when opted in, zero when not."""
    class_names = ("Silence", "Dog", "Speech", "Glass shatter")
    silence_rows = [[0.99, 0.003, 0.004, 0.003]] * 15
    bark_rows = [[0.01, 0.95, 0.02, 0.02]] * 4
    model = WindowedYamnetModel(silence_rows + bark_rows, class_names=class_names)
    adapter = YamnetAudioClassifierAdapter(
        config=AudioClassifierConfig(model_path="models/yamnet.onnx"),
        model=model,
    )
    wav_bytes_19s = silence_then_tone_wav(silence_seconds=15.0, tone_seconds=4.0)
    payload = {"audio": wav_bytes_19s, "metadata": {"alarm_type": "Sound", "trigger": "sound"}}

    # Enabled case: pet_vocalization opted in, INFO threshold allows benign bark.
    enabled_notifier = MockNotificationAdapter()
    enabled_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=enabled_notifier,
        audio_classifier=adapter,
        notification_threshold=ThreatLevel.INFO,
        config=LookoutConfig(
            cameras=[
                CameraConfig(
                    id="cam1",
                    name="Cam 1",
                    stream_url="rtsp://localhost/cam1",
                    notification_min_threat=ThreatLevel.INFO,
                    notification_event_types=[
                        "motion",
                        "sound",
                        "person",
                        "ding",
                        "pet_vocalization",
                    ],
                    notification_categories=["abstained"],
                )
            ]
        ),
    )
    enabled_event = await enabled_service.ingest_raw_event("cam1", payload)
    enabled_classification = enabled_event.metadata["audio_classification"]
    assert enabled_classification["label"] == "dog_bark"
    assert enabled_classification["pet_vocalization"] is True
    assert len(enabled_notifier.sent_notifications) == 1

    # Disabled case: pet_vocalization not opted in (motion also omitted).
    disabled_notifier = MockNotificationAdapter()
    disabled_service = EventProcessingService(
        repository=InMemoryEventRepository(),
        notification=disabled_notifier,
        audio_classifier=adapter,
        notification_threshold=ThreatLevel.INFO,
        config=LookoutConfig(
            cameras=[
                CameraConfig(
                    id="cam1",
                    name="Cam 1",
                    stream_url="rtsp://localhost/cam1",
                    notification_min_threat=ThreatLevel.INFO,
                    notification_event_types=["sound", "ding", "person"],
                )
            ]
        ),
    )
    await disabled_service.ingest_raw_event("cam1", payload)
    assert len(disabled_notifier.sent_notifications) == 0
