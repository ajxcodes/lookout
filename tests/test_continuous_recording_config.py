"""Tests for continuous recording configuration schema."""

from lookout.config.schema import CameraConfig, ContinuousRecordingConfig, LookoutConfig


def test_continuous_recording_config_defaults() -> None:
    cfg = ContinuousRecordingConfig()
    assert (
        cfg.enabled is False
        and cfg.segment_seconds == 60
        and cfg.retention_days == 1
        and cfg.max_storage_gb == 50.0
    )


def test_camera_config_continuous_recording_inherits_none() -> None:
    assert CameraConfig(id="c", name="c", stream_url="rtsp://x").continuous_recording is None


def test_lookout_config_has_continuous_block() -> None:
    cfg = LookoutConfig()
    assert isinstance(cfg.continuous_recording, ContinuousRecordingConfig)


def test_buffer_must_cover_pre_plus_max_side() -> None:
    import pytest

    with pytest.raises(ValueError) as exc:
        ContinuousRecordingConfig(
            buffer_enabled=True,
            buffer_seconds=35,
            window_pre_seconds=10.0,
            window_max_side_seconds=30.0,
        )
    assert "buffer_seconds" in str(exc.value)
