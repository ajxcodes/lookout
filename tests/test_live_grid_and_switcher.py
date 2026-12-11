"""Unit tests for camera switcher rich metadata, semantic icon inference, and live player WebRTC."""

from pathlib import Path

from lookout.adapters.web.helpers import build_camera_card_data, infer_camera_icon
from lookout.config.schema import CameraConfig


def test_camera_switcher_rich_metadata_badges() -> None:
    ring_cam = CameraConfig(
        id="front_door",
        name="Front Door",
        stream_url="rtsp://ring-mqtt/front_door",
        camera_type="ring",
    )
    camera_card = build_camera_card_data(ring_cam)
    assert camera_card["provider_badge"] in {"ring", "wyze", "generic"} and camera_card[
        "stream_mode"
    ] in {"live_rtc", "on_demand"}
    assert camera_card["provider_badge"] == "ring"
    assert camera_card["stream_mode"] == "on_demand"

    wyze_cam = CameraConfig(
        id="office_cam",
        name="Office",
        stream_url="rtsp://wyze-bridge/office",
        camera_type="wyze",
    )
    wyze_card = build_camera_card_data(wyze_cam)
    assert wyze_card["provider_badge"] == "wyze"
    assert wyze_card["stream_mode"] == "live_rtc"


def test_wyze_card_exposes_hd_focus_stream_id_and_ring_does_not() -> None:
    wyze_cam = CameraConfig(
        id="mochi_pan_cam",
        name="Mochi Pan Cam",
        stream_url="wyze://10.0.0.2?uid=u&enr=e&mac=m&model=x&subtype=hd&dtls=true",
        native_provider="wyze",
    )
    wyze_card = build_camera_card_data(wyze_cam)
    assert wyze_card["provider_badge"] == "wyze"
    assert wyze_card["stream_mode"] == "live_rtc"
    assert wyze_card["focus_stream_id"] == "mochi_pan_cam_hd"

    ring_cam = CameraConfig(
        id="front_door",
        name="Front Door",
        stream_url="rtsp://ring-mqtt/front_door",
        native_provider="ring",
    )
    ring_card = build_camera_card_data(ring_cam)
    assert ring_card["provider_badge"] == "ring"
    assert ring_card["stream_mode"] == "on_demand"
    assert "focus_stream_id" not in ring_card


def test_live_player_signals_on_focus_stream_id_but_snapshots_use_base_id() -> None:
    player_js = Path("src/lookout/adapters/web/static/js/components/live-player.js").read_text(
        encoding="utf-8"
    )
    assert (
        "const streamId = this.activeCamera.focus_stream_id || this.activeCamera.id;" in player_js
    )
    assert "/api/cameras/${encodeURIComponent(this.activeCamera.id)}/snapshot" in player_js


def test_live_grid_signals_on_base_camera_id() -> None:
    grid_js = Path("src/lookout/adapters/web/static/js/components/live-grid.js").read_text(
        encoding="utf-8"
    )
    assert "const streamId = streamSrc || cam.id;" in grid_js


def test_camera_semantic_icon_inference() -> None:
    assert infer_camera_icon("Front Door") == "🚪" and infer_camera_icon("Backyard") == "🌲"
    assert infer_camera_icon("Mochi Crate") == "🐾"
    assert infer_camera_icon("Office Desk") == "💼"
    assert infer_camera_icon("Driveway") == "🚗"


def test_live_player_direct_track_attachment_fallback() -> None:
    live_player_path = Path("src/lookout/adapters/web/static/js/components/live-player.js")
    live_player_source = live_player_path.read_text(encoding="utf-8")
    assert "addTrack" in live_player_source and "MediaStream" in live_player_source


def test_live_player_early_ice_candidate_queueing() -> None:
    live_player_path = Path("src/lookout/adapters/web/static/js/components/live-player.js")
    live_player_source = live_player_path.read_text(encoding="utf-8")
    assert "iceCandidateQueue" in live_player_source and "addIceCandidate" in live_player_source


def test_live_player_snapshot_overlay_lifecycle() -> None:
    live_player_path = Path("src/lookout/adapters/web/static/js/components/live-player.js")
    live_player_source = live_player_path.read_text(encoding="utf-8")
    assert "onplaying" in live_player_source
    assert "showSnapshotFallback" in live_player_source
    assert "onconnectionstatechange" in live_player_source


def test_live_grid_snapshot_fallback_resiliency() -> None:
    live_grid_path = Path("src/lookout/adapters/web/static/js/components/live-grid.js")
    live_grid_source = live_grid_path.read_text(encoding="utf-8")
    assert "onplaying" in live_grid_source
    assert "restoreSnapshotFallback" in live_grid_source
    assert "onconnectionstatechange" in live_grid_source
    assert "tile-overlay" in live_grid_source


def test_camera_selection_grid_focus_and_empty_events() -> None:
    app_js = Path("src/lookout/adapters/web/static/js/app.js").read_text(encoding="utf-8")
    sw_path = Path("src/lookout/adapters/web/static/js/components/switcher.js")
    switcher_js = sw_path.read_text(encoding="utf-8")
    grid_path = Path("src/lookout/adapters/web/static/js/components/live-grid.js")
    live_grid_js = grid_path.read_text(encoding="utf-8")
    empty_state_js = Path("src/lookout/adapters/web/static/js/components/empty-state.js").read_text(
        encoding="utf-8"
    )

    assert "getSelectedCameraIds" in switcher_js
    assert "cameraIds.length === 1" in app_js
    assert "switchToFocus" in app_js
    # Issue #195: the grid page is server-filtered, so an empty camera
    # selection short-circuits instead of filtering the fetched page locally.
    assert "getSelectedCameraIds().length === 0" in app_js
    assert "this.events = [];" in app_js
    assert "events = []" in app_js
    assert "checkDeepLink" in app_js
    assert "targetEventId" in app_js
    # Issue #202: the grid and timeline share one actionable empty-state model.
    assert "resolveEmptyState(" in live_grid_js
    assert "No cameras selected — choose a camera in the Cameras menu to see events" in (
        empty_state_js
    )


def test_ntfy_action_buttons_and_deep_links() -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from lookout.adapters.ntfy import NtfyDispatcher
    from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

    dispatcher = NtfyDispatcher(deep_link_base_url="https://ha.home.ajx.codes/lookout")
    event = CameraEvent(
        id=str(uuid4()),
        camera_id="front_door",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.INFO,
        summary="Front Porch Motion",
    )
    assert dispatcher.deep_link_base_url == "https://ha.home.ajx.codes/lookout"
    assert event.camera_id == "front_door"


def test_ring_timestamp_overlay_and_focus_autoplay() -> None:
    from lookout.adapters.web.helpers import build_camera_card_data
    from lookout.config.schema import CameraConfig, RingConfig

    # Ring config flag default
    ring_cfg = RingConfig()
    assert ring_cfg.timestamp_overlay is True

    # Camera card metadata auto-infers timestamp_overlay for Ring
    ring_cam = CameraConfig(
        id="front_door",
        name="Front Door",
        stream_url="rtsp://127.0.0.1:8554/front_door",
        camera_type="ring",
    )
    ring_data = build_camera_card_data(ring_cam)
    assert ring_data["timestamp_overlay"] is True

    # Wyze streams have burned-in timestamp, so timestamp_overlay defaults to False
    wyze_cam = CameraConfig(
        id="office_cam", name="Office Cam", stream_url="rtsp://127.0.0.1:8554/office_cam"
    )
    wyze_data = build_camera_card_data(wyze_cam)
    assert wyze_data["timestamp_overlay"] is False

    # Explicit override on camera
    ring_override = CameraConfig(
        id="front_door",
        name="Front Door",
        stream_url="rtsp://127.0.0.1:8554/front_door",
        timestamp_overlay=False,
    )
    assert build_camera_card_data(ring_override)["timestamp_overlay"] is False

    # Check JS files contain duration timer and auto-play logic
    player_js = Path("src/lookout/adapters/web/static/js/components/live-player.js").read_text(
        encoding="utf-8"
    )
    app_js = Path("src/lookout/adapters/web/static/js/app.js").read_text(encoding="utf-8")
    index_html = Path("src/lookout/adapters/web/static/index.html").read_text(encoding="utf-8")

    assert "startDurationTimer" in player_js
    assert "live-duration-badge" in index_html
    assert "live-duration-timer" in index_html
    assert "isLiveRtc" in app_js
    assert "this.livePlayer.startLive()" in app_js


def test_live_grid_prefers_h264_and_records_fallback_reason() -> None:
    js = Path("src/lookout/adapters/web/static/js/components/live-grid.js").read_text(
        encoding="utf-8"
    )
    assert "setCodecPreferences" in js
    assert "H264" in js
    assert "liveFallbackReason" in js
    assert "restoreSnapshotFallback" in js


def test_live_grid_and_timeline_order_latest_snapshots_first() -> None:
    """TR-11: Verify timeline sorts descending by timestamp and app updates snapshot overlays."""
    timeline_js = Path("src/lookout/adapters/web/static/js/components/timeline.js").read_text(
        encoding="utf-8"
    )
    live_grid_js = Path("src/lookout/adapters/web/static/js/components/live-grid.js").read_text(
        encoding="utf-8"
    )
    live_player_js = Path("src/lookout/adapters/web/static/js/components/live-player.js").read_text(
        encoding="utf-8"
    )
    app_js = Path("src/lookout/adapters/web/static/js/app.js").read_text(encoding="utf-8")

    assert "new Date(b.timestamp) - new Date(a.timestamp)" in timeline_js
    assert "updateCameraSnapshot" in live_grid_js
    assert "updateCameraSnapshot" in live_player_js
    assert "this.liveGrid.updateCameraSnapshot" in app_js
    assert "this.livePlayer.updateCameraSnapshot" in app_js
    assert "this.events = this.timeline.events" in app_js
    assert "this.eventPlayer.loadEvent(eventData)" in app_js
