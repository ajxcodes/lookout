"""Regression coverage for setup-wizard prefill and merge-on-finalize (#144).

The wizard must show the persisted configuration, never receive a secret value,
and treat a blank credential as "keep the stored secret".  Finalizing with no
edits must not touch ``config.yaml``.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import (
    CameraConfig,
    GeminiConfig,
    HomeAssistantConfig,
    ImmichConfig,
    LookoutConfig,
    MqttConfig,
    NotificationTargetConfig,
    OpenCodeConfig,
    PetConfig,
    ResidentConfig,
    RingConfig,
    StorageConfig,
    WyzeConfig,
)

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"

WYZE_PASSWORD = "WYZE-PASSWORD-144"
WYZE_AUTH = "WYZE-AUTH-144"
WYZE_REFRESH = "WYZE-REFRESH-144"
WYZE_KEY_ID = "WYZE-KEY-ID-144"
WYZE_API_KEY = "WYZE-API-KEY-144"
WYZE_USER = "WYZE-USER-144"
RING_AUTH = "RING-AUTH-144"
RING_REFRESH = "RING-REFRESH-144"
RING_SESSION = "RING-SESSION-144"
OPENCODE_KEY = "OPENCODE-KEY-144"
GEMINI_KEY = "GEMINI-KEY-144"
IMMICH_KEY = "IMMICH-KEY-144"
MQTT_PASSWORD = "MQTT-PASSWORD-144"
HA_TOKEN = "HA-TOKEN-144"
HA_MQTT_PASSWORD = "HA-MQTT-PASSWORD-144"
NEW_GEMINI_KEY = "NEW-GEMINI-KEY-144"

_SECRET_VALUES = (
    WYZE_PASSWORD,
    WYZE_AUTH,
    WYZE_REFRESH,
    WYZE_KEY_ID,
    WYZE_API_KEY,
    WYZE_USER,
    RING_AUTH,
    RING_REFRESH,
    RING_SESSION,
    OPENCODE_KEY,
    GEMINI_KEY,
    IMMICH_KEY,
    MQTT_PASSWORD,
    HA_TOKEN,
    HA_MQTT_PASSWORD,
)


def _seed_config(tmp_path: Path) -> LookoutConfig:
    return LookoutConfig(
        system_name="Home Lookout",
        cameras=[
            CameraConfig(
                id="front-door",
                name="Front Door",
                stream_url="rtsp://camera/front",
                location="Porch",
            ),
            CameraConfig(
                id="back-yard",
                name="Back Yard",
                stream_url="rtsp://camera/back",
            ),
        ],
        residents=[
            ResidentConfig(
                id="alice",
                name="Alice Smith",
                notification_targets=["default-target"],
            )
        ],
        pets=[PetConfig(id="mochi", name="Mochi", species="dog")],
        notification_targets=[
            NotificationTargetConfig(
                name="default-target",
                target_type="webhook",
                destination="http://localhost:8080/webhook",
            )
        ],
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "data" / "lookout.db"),
            retention_days=17,
        ),
        wyze=WyzeConfig(
            email="wyze@example.com",
            password=WYZE_PASSWORD,
            auth_token=WYZE_AUTH,
            refresh_token=WYZE_REFRESH,
            key_id=WYZE_KEY_ID,
            api_key=WYZE_API_KEY,
            user_id=WYZE_USER,
        ),
        ring=RingConfig(
            email="ring@example.com",
            auth_token=RING_AUTH,
            refresh_token=RING_REFRESH,
            session_id=RING_SESSION,
        ),
        opencode=OpenCodeConfig(api_key=OPENCODE_KEY),
        gemini=GeminiConfig(api_key=GEMINI_KEY),
        immich=ImmichConfig(api_key=IMMICH_KEY),
        mqtt=MqttConfig(enabled=True, password=MQTT_PASSWORD),
        home_assistant=HomeAssistantConfig(
            access_token=HA_TOKEN,
            mqtt_password=HA_MQTT_PASSWORD,
        ),
    )


def _write_config(path: Path, config: LookoutConfig) -> None:
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )


@pytest.fixture
def configured_app(tmp_path: Path) -> tuple[TestClient, Any, Path]:
    path = tmp_path / "config.yaml"
    _write_config(path, _seed_config(tmp_path))
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=path,
    )
    app.state.sidecar_dir = tmp_path / "sidecars"
    return TestClient(app), app, path


def _prefill(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/setup/config")
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


def _block(text: str, key: str) -> str:
    blocks: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines(keepends=True):
        if line[:1] and not line[0].isspace() and line[0] not in "#-" and ":" in line:
            current = line.split(":", 1)[0]
            blocks[current] = line
        elif current is not None:
            blocks[current] += line
    return blocks[key]


# TR-1
def test_prefill_returns_cameras_settings_and_provider_status(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC1: reopening the wizard returns existing cameras and settings."""
    client, _app, _path = configured_app
    data = _prefill(client)

    assert data["configured"] is True
    assert data["config"]["system_name"] == "Home Lookout"
    assert (
        data["config"]["cameras"][0]["id"] == "front-door"
        and data["config"]["storage"]["retention_days"] == 17
    )
    assert data["config"]["residents"][0]["name"] == "Alice Smith"
    assert data["config"]["pets"][0]["name"] == "Mochi"
    assert data["config"]["notification_targets"][0]["name"] == "default-target"
    assert data["config"]["home_assistant"]["base_url"] == "http://localhost:8123"
    assert data["providers"]["wyze"]["configured"] is True
    assert data["providers"]["ring"]["logged_out"] is False


# TR-2
def test_prefill_never_returns_or_logs_secret_values(
    configured_app: tuple[TestClient, Any, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """AC5: no secret value is returned to the browser or written to a log."""
    client, _app, _path = configured_app
    caplog.set_level(logging.DEBUG)

    response = client.get("/api/setup/config")

    assert response.status_code == 200
    assert "WYZE-AUTH-144" not in response.text and "GEMINI-KEY-144" not in caplog.text
    for secret in _SECRET_VALUES:
        assert secret not in response.text, f"secret leaked in prefill: {secret}"
        assert secret not in caplog.text, f"secret logged: {secret}"

    data = response.json()
    assert data["config"]["wyze"]["auth_token"] is None
    assert data["secrets"]["wyze.auth_token"] is True
    assert data["secrets"]["gemini.api_key"] is True
    assert data["secrets"]["ring.session_id"] is True


# TR-3
def test_finalize_with_no_edits_leaves_config_byte_for_byte(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC3: posting the prefill unchanged does not rewrite or back up the file."""
    client, _app, path = configured_app
    before = path.read_bytes()
    payload = _prefill(client)["config"]

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 200, response.text
    assert (
        response.json()["changed"] is False
        and path.read_bytes() == before
        and list(path.parent.glob("config.yaml.bak.*")) == []
    )


# TR-4
def test_finalize_blank_secret_preserves_stored_value(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC2: blank/null secrets keep the on-disk credential."""
    client, _app, path = configured_app
    payload = _prefill(client)["config"]
    payload["wyze"]["auth_token"] = ""
    payload["gemini"]["api_key"] = None
    payload["home_assistant"]["access_token"] = "   "
    payload["mqtt"]["password"] = "***"

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 200, response.text
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (
        after["gemini"]["api_key"] == "GEMINI-KEY-144"
        and after["opencode"]["api_key"] == "OPENCODE-KEY-144"
    )
    assert after["wyze"]["auth_token"] == WYZE_AUTH
    assert after["home_assistant"]["access_token"] == HA_TOKEN
    assert after["mqtt"]["password"] == MQTT_PASSWORD


# TR-5
def test_finalize_changed_secret_replaces_only_that_secret(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC2: a supplied secret replaces the stored value; others stay."""
    client, _app, path = configured_app
    payload = _prefill(client)["config"]
    payload["gemini"]["api_key"] = NEW_GEMINI_KEY

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 200, response.text
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (
        after["gemini"]["api_key"] == NEW_GEMINI_KEY
        and after["opencode"]["api_key"] == "OPENCODE-KEY-144"
    )
    assert after["immich"]["api_key"] == IMMICH_KEY
    assert NEW_GEMINI_KEY not in response.text


# TR-6
def test_finalize_editing_one_camera_changes_only_that_block(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC4: only the edited top-level block is re-serialized."""
    client, _app, path = configured_app
    before_text = path.read_text(encoding="utf-8")
    before_doc = yaml.safe_load(before_text)
    payload = _prefill(client)["config"]
    payload["cameras"][0]["name"] = "Front Door Renamed"

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 200, response.text
    after_text = path.read_text(encoding="utf-8")
    after_doc = yaml.safe_load(after_text)
    assert {key for key in before_doc if before_doc[key] != after_doc[key]} == {
        "cameras"
    } and _block(after_text, "wyze") == _block(before_text, "wyze")
    assert after_doc["cameras"][0]["name"] == "Front Door Renamed"


# TR-7
def test_finalize_editing_system_name_preserves_other_secrets_and_sections(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC4: unrelated sections and secrets survive a single-field edit."""
    client, _app, path = configured_app
    before_doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload = _prefill(client)["config"]
    payload["system_name"] = "Renamed Lookout"

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 200, response.text
    after_doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after_doc["system_name"] == "Renamed Lookout"
    assert (
        after_doc["home_assistant"]["access_token"] == "HA-TOKEN-144"
        and after_doc["mqtt"]["password"] == "MQTT-PASSWORD-144"
    )
    assert after_doc["cameras"] == before_doc["cameras"]


# TR-8
def test_finalize_invalid_payload_does_not_echo_submitted_secret(
    configured_app: tuple[TestClient, Any, Path],
) -> None:
    """AC5: pydantic's ``input_value`` is never echoed on validation failure."""
    client, _app, path = configured_app
    before = path.read_bytes()
    payload = _prefill(client)["config"]
    payload["cameras"][0]["stream_url"] = "ftp://LEAK-SECRET-144/live"

    response = client.post("/api/setup/finalize", json=payload)

    assert response.status_code == 422 and "LEAK-SECRET-144" not in response.text
    assert path.read_bytes() == before


# TR-9
def test_prefill_on_unconfigured_app_returns_defaults(tmp_path: Path) -> None:
    """AC1: a fresh install still gets an empty, default configuration."""
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=tmp_path / "missing.yaml",
    )
    data = TestClient(app).get("/api/setup/config").json()

    assert data["configured"] is False and data["config"]["cameras"] == []
    assert data["config"]["system_name"] == "Lookout"


# TR-10
def test_prefill_reads_disk_not_stale_live_config(tmp_path: Path) -> None:
    """AC1: prefill reflects what will load on next start (disk), not memory."""
    path = tmp_path / "config.yaml"
    disk = _seed_config(tmp_path)
    disk.system_name = "Home Lookout"
    _write_config(path, disk)

    stale = disk.model_copy(deep=True)
    stale.system_name = "Stale Live Config"
    app = create_app(
        config=stale,
        repository=InMemoryEventRepository(),
        config_path=path,
    )
    data = TestClient(app).get("/api/setup/config").json()

    assert data["config"]["system_name"] == "Home Lookout"


def _run_prefill_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the wizard prefill DOM harness")
    harness = Path(__file__).parent / "js" / "setup_wizard_prefill_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            result: dict[str, Any] = json.loads(line[len("DOM_RESULT=") :])
            return result
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


# TR-11
def test_wizard_dom_prefills_fields_and_keeps_secret_blank(tmp_path: Path) -> None:
    """AC1/AC2: the browser prefills fields, never a secret, and gathers edits."""
    result = _run_prefill_harness(tmp_path)

    assert (
        result["aiKeyValue"] == ""
        and result["aiKeyStatus"].startswith("Configured")
        and result["cameraRows"] == 2
        and result["geminiKeyInPayload"] is None
        and result["secretLeak"] is False
    )
    assert result["aiProvider"] == "gemini"
    assert result["aiHost"].endswith("/v1beta")
    assert result["aiModel"] == "gemini-3.5-flash-lite"
    assert result["residentName"] == "Alice Smith"
    assert result["petName"] == "Mochi"
    assert result["notificationName"] == "default-target"
    assert result["residentCount"] == 1
    assert result["petCount"] == 1
    assert result["notificationCount"] == 1
    assert result["editedKey"] == NEW_GEMINI_KEY
