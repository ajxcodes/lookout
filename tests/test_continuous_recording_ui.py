"""Camera settings UI and card support-state for continuous recording."""

from __future__ import annotations

from pathlib import Path

from lookout.adapters.web.helpers import build_camera_card_data
from lookout.config.schema import CameraConfig

SETTINGS_JS = (
    Path(__file__).resolve().parents[1]
    / "src/lookout/adapters/web/static/js/components/settings-modal.js"
)
COMPONENTS_CSS = (
    Path(__file__).resolve().parents[1] / "src/lookout/adapters/web/static/css/components.css"
)


def test_ring_continuous_recording_toggle_is_disabled_with_reason() -> None:
    text = SETTINGS_JS.read_text(encoding="utf-8")
    toggle_line = next(
        line
        for line in text.splitlines()
        if "cam-continuous-recording" in line and "<input" in line
    )
    assert "disabled" in toggle_line
    assert "cam-continuous-recording-reason" in text
    assert ".cam-continuous-recording-reason" in COMPONENTS_CSS.read_text(encoding="utf-8")


def test_camera_card_reports_continuous_recording_support() -> None:
    ring = CameraConfig(id="ring1", name="Ring", stream_url="ring://1", provider="ring")
    card = build_camera_card_data(ring)
    assert card["continuous_recording_supported"] is False
    assert card["continuous_recording_reason"]

    generic = CameraConfig(id="cam1", name="Cam", stream_url="rtsp://x")
    generic_card = build_camera_card_data(generic)
    assert generic_card["continuous_recording_supported"] is True
    assert generic_card["continuous_recording_reason"] is None
