"""Unit tests for configuration schemas and YAML loader."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from lookout.config.compat import inspect_config_document
from lookout.config.loader import (
    load_config,
    load_config_from_dict,
    load_config_from_yaml,
)
from lookout.config.schema import (
    AudioClassifierConfig,
    CameraConfig,
    CascadeConfig,
    LightMLConfig,
    NotificationTargetConfig,
    RuntimeHealthConfig,
    WyzeConfig,
)
from lookout.domain.models import EventCategory, ThreatLevel

SAMPLE_VALID_YAML = """
system_name: "Test Lookout"
residents:
  - id: "res-1"
    name: "Alice"
    notification_targets:
      - "webhook-alert"
    enrolled_faces:
      - "/faces/alice.jpg"
pets:
  - id: "pet-1"
    name: "Rex"
    species: "dog"
cameras:
  - id: "cam-front"
    name: "Front Door"
    stream_url: "rtsp://camera.local:554/live"
    enabled: true
    location: "Porch"
    sensitivity: 0.8
    record_duration: 12.0
notification_targets:
  - name: "webhook-alert"
    target_type: "webhook"
    destination: "https://notify.example.com/alerts"
    min_threat_level: "low"
    enabled: true
storage:
  base_path: "/tmp/lookout"
  retention_days: 14
  max_storage_gb: 50.0
"""


def test_valid_config_loads() -> None:
    """TR-5: Verify valid configuration parses and populates camera collection."""
    config = load_config_from_yaml(SAMPLE_VALID_YAML)
    assert len(config.cameras) == 1
    assert config.system_name == "Test Lookout"
    assert config.cameras[0].id == "cam-front"
    assert config.cameras[0].stream_url == "rtsp://camera.local:554/live"


def test_duplicate_camera_id_fails() -> None:
    """TR-6: Verify duplicate camera identifiers are rejected with validation error."""
    invalid_data = {
        "cameras": [
            {"id": "cam-duplicate", "name": "Camera 1", "stream_url": "rtsp://cam1.local/live"},
            {"id": "cam-duplicate", "name": "Camera 2", "stream_url": "rtsp://cam2.local/live"},
        ]
    }
    with pytest.raises(ValidationError) as exc_info:
        load_config_from_dict(invalid_data)
    assert exc_info.value is not None


def test_resident_and_pet_validation() -> None:
    """TR-7: Verify resident and pet entities validate with correct attributes."""
    config = load_config_from_yaml(SAMPLE_VALID_YAML)
    assert config.residents[0].name == "Alice"
    assert config.residents[0].id == "res-1"
    assert config.pets[0].name == "Rex"
    assert config.pets[0].species == "dog"


def test_load_example_config_file() -> None:
    """Verify reference config.example.yaml file loads and passes all validation."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert len(config.cameras) == 1
    assert len(config.residents) == 1
    assert len(config.pets) == 1
    assert len(config.notification_targets) == 1
    assert config.residents[0].name == "Alice"
    assert config.cameras[0].id == "front-porch"


def test_light_ml_config_defaults_and_example_documentation() -> None:
    """TR-18: LightMLConfig defaults are documented by config.example.yaml."""
    defaults = LightMLConfig()
    assert defaults.model_path == "models/yolov8n.onnx"
    assert defaults.confidence_threshold == 0.45
    assert defaults.iou_threshold == 0.45
    assert defaults.input_size == 640
    assert defaults.execution_provider == "auto"
    assert defaults.enabled is True
    assert defaults.max_entities == 20

    example = load_config(Path(__file__).parent.parent / "config.example.yaml").light_ml
    assert example.model_path == defaults.model_path
    assert example.confidence_threshold == defaults.confidence_threshold
    assert example.iou_threshold == defaults.iou_threshold
    assert example.input_size == defaults.input_size
    assert example.execution_provider == defaults.execution_provider
    assert example.enabled is defaults.enabled
    assert example.max_entities == defaults.max_entities


def test_light_ml_config_rejects_unknown_provider_and_bad_iou() -> None:
    """TR-19: invalid execution providers and IoU bounds fail validation."""
    with pytest.raises(ValidationError):
        LightMLConfig(execution_provider="tpu")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        LightMLConfig(iou_threshold=1.5)


def test_duplicate_resident_id_fails() -> None:
    """Verify duplicate resident identifiers fail validation."""
    data = {
        "residents": [
            {"id": "res-dup", "name": "Alice"},
            {"id": "res-dup", "name": "Bob"},
        ]
    }
    with pytest.raises(ValidationError):
        load_config_from_dict(data)


def test_duplicate_pet_id_fails() -> None:
    """Verify duplicate pet identifiers fail validation."""
    data = {
        "pets": [
            {"id": "pet-dup", "name": "Dog 1"},
            {"id": "pet-dup", "name": "Dog 2"},
        ]
    }
    with pytest.raises(ValidationError):
        load_config_from_dict(data)


def test_duplicate_notification_target_fails() -> None:
    """Verify duplicate notification target names fail validation."""
    data = {
        "notification_targets": [
            {"name": "ntfy", "target_type": "ntfy", "destination": "topic1"},
            {"name": "ntfy", "target_type": "ntfy", "destination": "topic2"},
        ]
    }
    with pytest.raises(ValidationError):
        load_config_from_dict(data)


def test_resident_references_undefined_target_fails() -> None:
    """Verify resident notification target must exist in notification_targets."""
    data = {
        "residents": [{"id": "res-1", "name": "Alice", "notification_targets": ["unknown-target"]}],
        "notification_targets": [
            {"name": "valid-target", "target_type": "email", "destination": "a@b.com"}
        ],
    }
    with pytest.raises(ValidationError):
        load_config_from_dict(data)


def test_invalid_stream_url_scheme() -> None:
    """Verify unsupported camera stream schemes are rejected."""
    with pytest.raises(ValidationError):
        CameraConfig(id="c1", name="Cam", stream_url="ftp://camera.local/stream")


def test_invalid_stream_url_missing_host() -> None:
    """Verify camera stream url with no netloc or path is rejected."""
    with pytest.raises(ValidationError):
        CameraConfig(id="c1", name="Cam", stream_url="rtsp://")


def test_empty_yaml_produces_defaults() -> None:
    """Verify empty YAML returns default config."""
    config = load_config_from_yaml("")
    assert config.system_name == "Lookout"
    assert config.cameras == []
    assert config.residents == []
    assert config.storage.base_path == "./data"


def test_non_mapping_yaml_raises_value_error() -> None:
    """Verify non-mapping top-level YAML raises ValueError."""
    with pytest.raises(ValueError):
        load_config_from_yaml("- item 1\n- item 2")


def test_non_dict_config_raises_value_error() -> None:
    """Verify non-dict data passed to load_config_from_dict raises ValueError."""
    with pytest.raises(ValueError):
        load_config_from_dict(["not", "a", "dict"])  # type: ignore[arg-type]


def test_file_not_found_raises() -> None:
    """Verify non-existent config file path raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        load_config("/non/existent/path/config.yaml")


def test_notification_target_threat_level_parsing() -> None:
    """Verify min_threat_level parses from string, int, and enum."""
    t1 = NotificationTargetConfig(
        name="t1",
        target_type="webhook",
        destination="http://localhost",
        min_threat_level="high",  # type: ignore[arg-type]
    )
    assert t1.min_threat_level == ThreatLevel.HIGH

    t2 = NotificationTargetConfig(
        name="t2",
        target_type="webhook",
        destination="http://localhost",
        min_threat_level=3,  # type: ignore[arg-type]
    )
    assert t2.min_threat_level == ThreatLevel.HIGH

    t3 = NotificationTargetConfig(
        name="t3",
        target_type="webhook",
        destination="http://localhost",
        min_threat_level=ThreatLevel.CRITICAL,
    )
    assert t3.min_threat_level == ThreatLevel.CRITICAL

    with pytest.raises(ValidationError):
        NotificationTargetConfig(
            name="t4",
            target_type="webhook",
            destination="http://localhost",
            min_threat_level="invalid_level",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        NotificationTargetConfig(
            name="t5",
            target_type="webhook",
            destination="http://localhost",
            min_threat_level=12.34,  # type: ignore[arg-type]
        )


def test_config_compatibility_flags_unknown_field_as_newer_lookout() -> None:
    """TR-7: an extra field is classified as a document from a newer build."""
    report = inspect_config_document({"system_name": "Lookout", "future_field": True})
    assert report.reason == "config_from_newer_lookout"
    assert report.unknown_fields == ("future_field",)


def test_storage_config_sqlite_settings() -> None:
    """TR-27: Verify storage config supports SQLite path, WAL mode, and retention parameters."""
    config = load_config_from_yaml(SAMPLE_VALID_YAML)
    assert config.storage.wal_mode is True
    assert config.storage.database_path == "./data/lookout.db"
    assert config.storage.routine_retention_days == 7
    assert config.storage.critical_retention_days == 30
    assert config.storage.busy_timeout_ms == 5000


def test_transcode_optimization_config_parsing() -> None:
    """TR-19: Verify transcode optimization configuration fields parse correctly."""
    yaml_content = """
    transcode:
      ffmpeg_path: "/opt/bin/ffmpeg"
      use_stream_copy: true
      max_threads: 2
      nice_level: 10
      temp_dir: "/dev/shm"
      gif_fps: 6
      gif_width: 320
      gif_duration: 2.5
      thumbnail_count: 5
    """
    config = load_config_from_yaml(yaml_content)
    assert config.transcode.use_stream_copy is True
    assert config.transcode.max_threads == 2
    assert config.transcode.nice_level == 10
    assert config.transcode.temp_dir == "/dev/shm"


def test_ring_stream_url_scheme_validation() -> None:
    """TR-20: Verify ring:// scheme URLs are permitted for camera stream_url."""
    yaml_content = """
    cameras:
      - id: "ring-doorbell"
        name: "Front Doorbell"
        camera_type: "ring"
        stream_url: "ring://front-doorbell"
    """
    config = load_config_from_yaml(yaml_content)
    assert config.cameras[0].stream_url == "ring://front-doorbell"


def test_ai_inference_config_validation() -> None:
    """TR-30: Validate AI inference configurations for Ollama, OpenCode, and Gemini."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)

    assert config.ollama.model == "moondream"
    assert config.ollama.host == "http://localhost:11434"
    assert config.ollama.timeout_seconds == 5.0
    assert config.opencode.model_go == "deepseek-v4.1-flash"
    assert config.opencode.model_free == "deepseek-v4.1-flash-free"
    assert config.gemini.model == "gemini-3.5-flash-lite"


def test_cascade_tiers_validation() -> None:
    """TR-31: Validate multi-tier cascade configuration and default tier sequence."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)

    assert len(config.cascade.tiers) == 6
    assert config.cascade.tiers == [
        "ollama",
        "opencode_go",
        "gemini",
        "opencode_free",
        "local_edge",
        "offline",
    ]
    assert config.cascade.total_timeout_seconds == 25.0


def test_immich_config_validation() -> None:
    """TR-32: Validate Immich synchronization parameters and inclusion filters."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)

    assert config.immich.sync_interval_hours == 24
    assert config.immich.url == "http://localhost:2283"
    assert "Alice" in config.immich.include_persons
    assert config.face_recognition.similarity_threshold == 0.6
    assert config.audio_classifier.sample_rate == 16000


def test_wyze_config_schema_validation() -> None:
    """TR-14: Validate WyzeConfig schema attributes and defaults."""
    yaml_content = """
    wyze:
      email: "user@wyze.com"
      password: "secretpassword"
      auth_token: "wyze-token-abc"
      enabled: true
    """
    config = load_config_from_yaml(yaml_content)
    assert config.wyze.email == "user@wyze.com" and config.wyze.enabled is True


def test_wyze_device_management_defaults() -> None:
    """TR-24: Device-management lane defaults stay conservative."""
    cfg = WyzeConfig()
    assert cfg.motion_tag_models == ["HL_CAM4"]
    assert cfg.device_management_signature_scheme == "signature2"
    assert cfg.device_capability_path is None
    assert cfg.user_id is None


def test_hl_motion_tag_defaults_and_disjoint_routing() -> None:
    """TR-24: HL lane defaults are disjoint from the cloud lane."""
    config = WyzeConfig()
    assert config.hl_motion_tag_models == ["WYZE_CAKP2JFUS", "HL_PAN3"]
    assert config.hl_control_timeout_seconds == 10.0
    assert set(config.motion_tag_models).isdisjoint(set(config.hl_motion_tag_models)) is True


def test_camera_native_model_defaults_to_none_and_round_trips() -> None:
    """TR-25: native_model is optional and survives a model dump."""
    default_camera = CameraConfig(id="c", name="c", stream_url="rtsp://x/y")
    assert default_camera.native_model is None

    camera = CameraConfig(id="c", name="c", stream_url="rtsp://x/y", native_model="HL_PAN3")
    assert camera.model_dump()["native_model"] == "HL_PAN3"


def test_legacy_wyze_developer_keys_preserved_but_totp_dropped() -> None:
    """TR-10 (AC1): developer keys (and the api_id alias) survive; TOTP is dropped."""
    config = load_config_from_yaml(
        """
        wyze:
          email: "user@wyze.com"
          password: "pw"
          key_id: "legacy-id"
          api_key: "legacy-key"
          totp_key: "JBSWY3DPEHPK3PXP"
        """
    )
    assert config.wyze.key_id == "legacy-id"
    assert config.wyze.api_key == "legacy-key"
    assert not hasattr(config.wyze, "totp_key")
    assert config.wyze.email == "user@wyze.com"

    aliased = load_config_from_yaml(
        """
        wyze:
          email: "user@wyze.com"
          api_id: "legacy-api-id"
        """
    )
    assert aliased.wyze.key_id == "legacy-api-id"
    assert not hasattr(aliased.wyze, "api_id")


def test_ring_config_extended_schema_validation() -> None:
    """TR-15: Validate RingConfig extended schema with refresh token and oauth_url."""
    yaml_content = """
    ring:
      refresh_token: "token-123"
      oauth_url: "https://oauth.ring.com"
      enabled: true
    """
    config = load_config_from_yaml(yaml_content)
    assert (
        config.ring.refresh_token == "token-123"
        and config.ring.oauth_url == "https://oauth.ring.com"
    )


def test_storage_config_extended_schema_validation() -> None:
    """TR-6: Validate extended storage quota configuration and defaults."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert (
        config.storage.max_storage_percent == 80.0
        and config.storage.retention_mode == "fifo_oldest_first"
    )


def test_storage_config_archive_settings_validation() -> None:
    """TR-7: Validate archive settings schema and network share parameters."""
    yaml_content = """
    storage:
      archive_enabled: true
      archive_path: "/mnt/network_archive"
      archive_max_storage_gb: 500.0
      archive_max_storage_percent: 85.0
    """
    config = load_config_from_yaml(yaml_content)
    assert config.storage.archive_enabled is True and config.storage.archive_path is not None


def test_abstain_and_sound_mapping_config_defaults() -> None:
    """TR-24 (AC5, AC6): neutral fallback and thresholded sound taxonomy defaults."""
    assert CascadeConfig().fallback_category == EventCategory.ABSTAINED
    assert AudioClassifierConfig().confidence_threshold == 0.5
    assert (
        AudioClassifierConfig().sound_label_categories["smoke_alarm"]
        == EventCategory.ACOUSTIC_ANOMALY
    )
    assert AudioClassifierConfig().sound_label_categories["bark"] is None

    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert config.cascade.fallback_category == EventCategory.ABSTAINED


def test_camera_sd_coverage_defaults_off_and_round_trips() -> None:
    """TR-28 (AC6): SD coverage is opt-in and round-trips through the schema."""
    default = CameraConfig(id="c", name="c", stream_url="rtsp://x/y")
    assert default.sd_coverage_enabled is False
    enabled = CameraConfig(id="c", name="c", stream_url="rtsp://x/y", sd_coverage_enabled=True)
    assert enabled.model_dump()["sd_coverage_enabled"] is True


def test_wyze_sd_coverage_model_defaults() -> None:
    """TR-29 (AC6): V3-class models are the shipped coverage default."""
    assert WyzeConfig().sd_coverage_models == ["WYZE_CAKP2JFUS", "HL_PAN3"]


def test_runtime_health_config_defaults_and_nonzero_event_age() -> None:
    """Runtime health thresholds are configurable and reject a zero event age."""
    defaults = RuntimeHealthConfig()
    assert defaults.enabled is True
    assert defaults.max_pid_percent == 0.85
    assert defaults.max_zombie_processes == 25
    assert defaults.max_event_age_seconds == 43200.0
    assert defaults.max_concurrent_clips == 2

    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert config.runtime_health.enabled is True
    assert config.runtime_health.max_event_age_seconds > 0

    with pytest.raises(ValidationError):
        RuntimeHealthConfig(max_event_age_seconds=0)


def test_runtime_health_camera_silence_threshold_defaults_and_validation() -> None:
    """TR-12: the per-camera silence threshold is configurable and positive."""
    assert RuntimeHealthConfig().max_camera_silence_seconds == 14400.0

    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert config.runtime_health.max_camera_silence_seconds == 14400.0

    with pytest.raises(ValidationError):
        RuntimeHealthConfig(max_camera_silence_seconds=0)


def test_native_polling_config_defaults_and_overrides() -> None:
    """TR-16 (AC4): native polling defaults are configurable."""
    from lookout.config.schema import LookoutConfig, NativeConfig

    defaults = NativeConfig()
    assert defaults.poll_interval_seconds == 15.0 and defaults.lookback_seconds == 600.0

    cfg = LookoutConfig(native={"poll_interval_seconds": 30.0, "lookback_seconds": 120.0})
    assert cfg.native.poll_interval_seconds == 30.0
    assert cfg.native.lookback_seconds == 120.0


def test_config_example_documents_native_polling_defaults() -> None:
    """TR-17 (AC4): config.example.yaml documents native polling defaults."""
    example_path = Path(__file__).parent.parent / "config.example.yaml"
    config = load_config(example_path)
    assert config.native.lookback_seconds == 600.0


def test_detection_interval_rejects_negative_values() -> None:
    """TR-13: the local detection interval must be non-negative."""
    accepted = CameraConfig(id="c", name="c", stream_url="rtsp://x/y", detection_interval_seconds=0)
    assert accepted.detection_interval_seconds == 0
    with pytest.raises(ValidationError):
        CameraConfig(id="c", name="c", stream_url="rtsp://x/y", detection_interval_seconds=-1)


def test_cascade_fallback_category_rejects_false_positive() -> None:
    """TR-4 (AC3): a neutral fallback can never be false_positive."""
    with pytest.raises(ValidationError):
        CascadeConfig(fallback_category=EventCategory.FALSE_POSITIVE)

    assert CascadeConfig(fallback_category=EventCategory.ABSTAINED).fallback_category == (
        EventCategory.ABSTAINED
    )
    assert (
        CascadeConfig(fallback_category=EventCategory.UNKNOWN_VISITOR).fallback_category
        == EventCategory.UNKNOWN_VISITOR
    )
    assert CascadeConfig().fallback_category == EventCategory.ABSTAINED


def test_go2rtc_rtsp_fallback_default_is_documented() -> None:
    """TR-21: the RTSP fallback flag defaults on and matches config.example.yaml."""
    from lookout.config.schema import Go2RtcConfig

    assert Go2RtcConfig().native_rtsp_port == 8554
    assert Go2RtcConfig().native_rtsp_port_auto_fallback is True
    example = load_config(Path(__file__).parent.parent / "config.example.yaml").go2rtc
    assert example.native_rtsp_port_auto_fallback is True


def test_cascade_unknown_visitor_fallback_warns_but_remains_valid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TR-5: aggressive fallback remains valid but warns about unverified motion."""
    default = CascadeConfig()
    assert default.fallback_category == EventCategory.ABSTAINED

    caplog.clear()
    with caplog.at_level("WARNING", logger="lookout.config.schema"):
        config = CascadeConfig(fallback_category=EventCategory.UNKNOWN_VISITOR)
    assert config.fallback_category == EventCategory.UNKNOWN_VISITOR
    assert any(
        "unverified" in record.message.lower() and "person signal" in record.message.lower()
        for record in caplog.records
    )
