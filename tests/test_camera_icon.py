"""Camera display-emoji persistence, payload precedence, and UI wiring."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.adapters.web.helpers import build_camera_card_data
from lookout.config.schema import CameraConfig, LookoutConfig

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"


def _camera(**kwargs) -> CameraConfig:
    base = {
        "id": "front-door",
        "name": "Front Door",
        "stream_url": "rtsp://camera/front-door",
    }
    base.update(kwargs)
    return CameraConfig(**base)


def _client(tmp_path: Path) -> tuple[TestClient, Path]:
    config_path = tmp_path / "config.yaml"
    config = LookoutConfig(cameras=[_camera()])
    config_path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    app = create_app(config=None, repository=InMemoryEventRepository(), config_path=config_path)
    return TestClient(app), config_path


def _camera_payload(client: TestClient) -> dict:
    payload = client.get("/api/cameras").json()["cameras"]
    return next(camera for camera in payload if camera["id"] == "front-door")


def test_camera_config_icon_round_trip() -> None:
    camera = _camera(icon="🦉")
    dumped = camera.model_dump(mode="json")
    restored = CameraConfig.model_validate(dumped)

    assert restored.icon == "🦉" and dumped["icon"] == "🦉"


def test_camera_card_payload_prefers_custom_icon_and_records_the_custom_value() -> None:
    custom = build_camera_card_data(_camera(icon="🦉"))
    inferred = build_camera_card_data(_camera())

    assert (
        custom["icon"] == "🦉"
        and custom["icon_custom"] == "🦉"
        and inferred["icon"] == "🚪"
        and inferred["icon_custom"] is None
    )


def test_camera_card_payload_blank_icon_falls_back_to_inference() -> None:
    card = build_camera_card_data(_camera(icon="   "))

    assert card["icon"] == "🚪" and card["icon_custom"] is None


def test_patch_camera_settings_persists_custom_icon(tmp_path: Path) -> None:
    client, config_path = _client(tmp_path)

    response = client.patch("/api/cameras/front-door/settings", json={"icon": "🦉"})
    assert response.status_code == 200, response.text

    payload = _camera_payload(client)
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert (
        payload["icon"] == "🦉"
        and payload["icon_custom"] == "🦉"
        and saved["cameras"][0]["icon"] == "🦉"
    )


def test_patch_blank_or_null_icon_clears_the_override(tmp_path: Path) -> None:
    client, _config_path = _client(tmp_path)

    assert client.patch("/api/cameras/front-door/settings", json={"icon": "🦉"}).status_code == 200
    blanked = client.patch("/api/cameras/front-door/settings", json={"icon": ""})
    assert blanked.status_code == 200, blanked.text
    blank = _camera_payload(client)

    assert client.patch("/api/cameras/front-door/settings", json={"icon": "🦉"}).status_code == 200
    nulled_response = client.patch("/api/cameras/front-door/settings", json={"icon": None})
    assert nulled_response.status_code == 200, nulled_response.text
    nulled = _camera_payload(client)

    assert (
        blank["icon"] == "🚪"
        and blank["icon_custom"] is None
        and nulled["icon"] == "🚪"
        and nulled["icon_custom"] is None
    )


def test_patch_omitted_icon_preserves_the_existing_override(tmp_path: Path) -> None:
    client, _config_path = _client(tmp_path)

    assert client.patch("/api/cameras/front-door/settings", json={"icon": "🦉"}).status_code == 200
    renamed = client.patch(
        "/api/cameras/front-door/settings",
        json={"name": "Front Door Renamed"},
    )
    assert renamed.status_code == 200, renamed.text

    payload = _camera_payload(client)
    assert payload["icon"] == "🦉" and payload["icon_custom"] == "🦉"


def test_camera_emoji_helpers_execute_in_the_node_harness(tmp_path: Path) -> None:
    """Execute the emoji helper/payload-builder harness, skipping when node is absent."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the camera emoji harness")
    harness = Path(__file__).parent / "js" / "camera_icon_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS: shared emoji input + camera settings payload builder" in proc.stdout


def test_camera_emoji_ui_uses_the_shared_input_and_payload_builder() -> None:
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")
    settings_js = (_STATIC / "js/components/settings-modal.js").read_text(encoding="utf-8")
    app_js = (_STATIC / "js/app.js").read_text(encoding="utf-8")
    emoji_js = (_STATIC / "js/utils/emoji.js").read_text(encoding="utf-8")

    assert (
        'id="cs-cam-icon"' in index_html
        and "input-control emoji-input" in index_html
        and "cam-notif-icon" in settings_js
        and "buildCameraSettingsPayload" in app_js
        and "normalizeEmoji" in emoji_js
    )
