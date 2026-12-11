"""Unit and integration tests for the first-run onboarding setup wizard."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from auth_test_helpers import FakeWyzeIssuer, ReachableNativeAdapter, inject_fake_issuers
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.providers.wyze.authenticator import WyzeChallenge

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"


@pytest.fixture
def unconfigured_app(tmp_path: Path):
    """Provide an app instance pointing to a non-existent config path."""
    non_existent_config = tmp_path / "non_existent_config.yaml"
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=non_existent_config,
    )
    return app, non_existent_config


def test_setup_redirect_when_config_missing(unconfigured_app) -> None:
    """TR-10: Verify root request redirects with HTTP 307 to /setup when unconfigured."""
    app, _ = unconfigured_app
    client = TestClient(app)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/setup"


def test_setup_status_indicates_unconfigured(unconfigured_app) -> None:
    """TR-11: Verify GET /api/setup/status reports configured is False."""
    app, _ = unconfigured_app
    client = TestClient(app)
    response = client.get("/api/setup/status")
    assert response.status_code == 200
    assert response.json()["configured"] is False


def test_setup_test_ai_connection_success(unconfigured_app) -> None:
    """TR-12: Verify POST /api/setup/test-ai validates provider connection."""
    app, _ = unconfigured_app
    client = TestClient(app)
    response = client.post(
        "/api/setup/test-ai",
        json={"provider": "mock", "model": "mock-vision-v1"},
    )
    assert response.status_code == 200 and response.json()["status"] == "ok"


def test_setup_test_camera_stream_validation(unconfigured_app) -> None:
    """TR-13: Verify POST /api/setup/test-camera probes camera stream URL."""
    app, _ = unconfigured_app
    client = TestClient(app)
    response = client.post(
        "/api/setup/test-camera",
        json={"stream_url": "rtsp://mock-cam/live"},
    )
    assert response.status_code == 200 and response.json()["reachable"] is True


def test_setup_test_notification_ping(unconfigured_app, monkeypatch: pytest.MonkeyPatch) -> None:
    """TR-14: Verify POST /api/setup/test-notification dispatches a real ping."""
    app, _ = unconfigured_app
    client = TestClient(app)
    posts: list[str] = []

    class FakeResponse:
        status_code = 200

    async def fake_post(self, url, *args, **kwargs):
        posts.append(str(url))
        return FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://ntfy.local:8089/cameras"},
    )
    body = response.json()
    assert response.status_code == 200
    assert len(posts) == 1
    assert body["sent"] is True and body["status_code"] == 200


def test_setup_notification_probe_reports_invalid_destination_and_delivery_failure(
    unconfigured_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-15: an unsupported type and a delivery exception both report sent: false."""
    app, _ = unconfigured_app
    client = TestClient(app)

    unsupported = client.post(
        "/api/setup/test-notification",
        json={"target_type": "webhook", "destination": "http://localhost:8080/webhook"},
    )
    unsupported_body = unsupported.json()
    assert unsupported.status_code == 200
    assert unsupported_body["sent"] is False
    assert "success" not in unsupported_body["message"].lower()

    async def failing_post(self, *args, **kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", failing_post)
    failed = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://localhost:9999/alert"},
    )
    failed_body = failed.json()
    assert failed.status_code == 200
    assert failed_body["sent"] is False
    assert "success" not in failed_body["message"].lower()


def test_setup_face_upload_rejects_non_image_and_oversize_payloads(
    unconfigured_app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-16: only a small JPEG/PNG/WebP upload is stored."""
    app, _ = unconfigured_app
    client = TestClient(app)
    monkeypatch.chdir(tmp_path)

    non_image = client.post(
        "/api/setup/upload-face",
        files={"file": ("notes.txt", b"not an image", "text/plain")},
        data={"resident_id": "resident-1"},
    )
    assert non_image.status_code == 422

    oversize = client.post(
        "/api/setup/upload-face",
        files={"file": ("huge.jpg", b"x" * (5 * 1024 * 1024 + 1), "image/jpeg")},
        data={"resident_id": "resident-1"},
    )
    assert oversize.status_code == 422

    accepted = client.post(
        "/api/setup/upload-face",
        files={"file": ("alice.jpg", b"tiny-jpeg-bytes", "image/jpeg")},
        data={"resident_id": "alice_1"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "uploaded"
    assert (tmp_path / "data" / "faces" / "alice_1" / "alice.jpg").exists()


def test_setup_camera_probe_accepts_wyze_scheme_and_rejects_unknown(
    unconfigured_app,
) -> None:
    """TR-17: Wyze native URLs short-circuit and unknown schemes name themselves."""
    app, _ = unconfigured_app
    client = TestClient(app)

    wyze = client.post("/api/setup/test-camera", json={"stream_url": "wyze:camera-1"})
    assert wyze.status_code == 200 and wyze.json()["reachable"] is True

    unknown = client.post("/api/setup/test-camera", json={"stream_url": "ftp://camera"})
    body = unknown.json()
    assert unknown.status_code == 200
    assert body["reachable"] is False
    assert "ftp" in body["error"]


def test_wizard_renders_four_auth_states_without_hardcoded_credentials() -> None:
    """TR-16 (AC6): the shared component handles every auth state."""
    source = (
        Path(__file__).parents[1]
        / "src/lookout/adapters/web/static/js/components/provider-auth-card.js"
    ).read_text(encoding="utf-8")
    for state in ("pre_authenticated", "2fa_required", "authenticated", "error"):
        assert state in source
    assert "rotate" in source.lower()
    assert "password123" not in source
    assert "logout" in source.lower()


def test_wizard_collects_developer_keys_but_never_totp_secret() -> None:
    """TR-11 (AC1/AC4): the shared component collects the developer pair, never a TOTP secret."""
    static = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
    component = (static / "js/components/provider-auth-card.js").read_text(encoding="utf-8")
    wyze_manifest = (
        Path(__file__).parents[1] / "src/lookout/providers/wyze/manifest.json"
    ).read_text(encoding="utf-8")
    ring_manifest = (
        Path(__file__).parents[1] / "src/lookout/providers/ring/manifest.json"
    ).read_text(encoding="utf-8")
    assert "cred-api-id" in component
    assert "cred-api-key" in component
    assert "cred-totp" not in component
    assert "api_id" in component
    assert "api_key" in component
    combined = (component + wyze_manifest + ring_manifest).lower()
    assert "authenticator" in combined
    assert "totp_key" not in combined


def test_setup_finalize_generates_valid_yaml(unconfigured_app) -> None:
    """TR-15: Verify POST /api/setup/finalize writes valid YAML config and transitions state."""
    app, target_path = unconfigured_app
    client = TestClient(app)

    payload = {
        "system_name": "Onboarded Lookout Installation",
        "cameras": [
            {
                "id": "porch",
                "name": "Porch Camera",
                "stream_url": "rtsp://localhost:8554/porch",
                "camera_type": "generic",
            }
        ],
        "residents": [
            {
                "id": "alice",
                "name": "Alice Smith",
                "notification_targets": ["ntfy-cameras"],
            }
        ],
        "notification_targets": [
            {
                "name": "ntfy-cameras",
                "target_type": "ntfy",
                "destination": "http://ntfy.local:8089/cameras",
            }
        ],
    }

    response = client.post("/api/setup/finalize", json=payload)
    assert response.status_code == 200
    assert target_path.exists() and "system_name" in target_path.read_text()

    # Verify that app is now configured
    status_res = client.get("/api/setup/status")
    assert status_res.status_code == 200
    assert status_res.json()["configured"] is True


def _wizard_payload() -> dict[str, Any]:
    """Approximate the wizard's first-run ``configData`` body (no ``wyze`` key)."""
    return {
        "system_name": "Lookout",
        "residents": [],
        "pets": [],
        "cameras": [],
        "notification_targets": [
            {
                "name": "default-target",
                "target_type": "ntfy",
                "destination": "http://ntfy.local:8089/cameras",
            }
        ],
        "storage": {
            "base_path": "./data",
            "database_path": "./data/lookout.db",
        },
        "ring": {
            "auth_token": None,
            "api_url": "https://api.ring.com",
            "timeout_seconds": 15.0,
        },
    }


def _first_run_app(tmp_path: Path) -> tuple[TestClient, Any, Path]:
    """Build an unconfigured app with an offline, reachable native adapter."""
    target_path = tmp_path / "config.yaml"
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=target_path,
    )
    app.state.sidecar_dir = tmp_path / "sidecars"
    app.state.wyze_native = ReachableNativeAdapter(provider="wyze")
    return TestClient(app), app, target_path


@pytest.mark.parametrize(
    ("method", "wire_mfa_type", "access", "refresh"),
    [
        ("email", "Email", "EMAIL_A", "EMAIL_R"),
        ("sms", "PrimaryPhone", "SMS_A", "SMS_R"),
        ("totp", "TotpVerificationCode", "TOTP_A", "TOTP_R"),
    ],
)
def test_first_run_two_factor_token_survives_finalize(
    tmp_path: Path, method: str, wire_mfa_type: str, access: str, refresh: str
) -> None:
    """AC1/AC2/AC3: a step-2 token reaches ``app.state`` and ``config.yaml``."""
    issuer = FakeWyzeIssuer(
        access=access,
        refresh=refresh,
        challenge=WyzeChallenge(
            method=method,
            wire_mfa_type=wire_mfa_type,
            verification_id=f"{method}-vid",
            destination="u***@example.com",
        ),
    )
    inject_fake_issuers(wyze=issuer)
    client, app, target_path = _first_run_app(tmp_path)

    login = client.post(
        "/api/auth/wyze/login",
        json={"email": "u@example.com", "password": "pw"},
    )
    assert login.status_code == 200, login.text
    body = login.json()
    assert body["status"] == "2fa_required"
    assert body["method"] == method

    verify = client.post(
        "/api/auth/wyze/verify",
        json={"session_id": body["session_id"], "code": "654321"},
    )
    assert verify.json()["status"] == "authenticated", verify.text
    assert app.state.config.wyze.auth_token == access

    finalize = client.post("/api/setup/finalize", json=_wizard_payload())
    assert finalize.status_code == 200, finalize.text
    assert app.state.config.wyze.auth_token == access
    saved = yaml.safe_load(target_path.read_text(encoding="utf-8"))
    assert saved["wyze"]["auth_token"] == access
    assert saved["wyze"]["refresh_token"] == refresh


def test_first_run_no_2fa_token_survives_finalize(tmp_path: Path) -> None:
    """AC5: a no-2FA token issued at login also reaches ``config.yaml``."""
    issuer = FakeWyzeIssuer(
        tokens={"access_token": "NO2FA_A", "refresh_token": "NO2FA_R"},
        challenge=None,
    )
    inject_fake_issuers(wyze=issuer)
    client, app, target_path = _first_run_app(tmp_path)

    login = client.post(
        "/api/auth/wyze/login",
        json={"email": "u@example.com", "password": "pw"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["status"] == "authenticated"
    assert app.state.config.wyze.auth_token == "NO2FA_A"
    assert issuer.complete_calls == 0

    finalize = client.post("/api/setup/finalize", json=_wizard_payload())
    assert finalize.status_code == 200, finalize.text
    assert app.state.config.wyze.auth_token == "NO2FA_A"
    saved = yaml.safe_load(target_path.read_text(encoding="utf-8"))
    assert saved["wyze"]["auth_token"] == "NO2FA_A"
    assert saved["wyze"]["refresh_token"] == "NO2FA_R"


def test_first_run_developer_keys_survive_finalize(tmp_path: Path) -> None:
    """TR-7 (AC1): step-2 developer keys reach config.yaml through finalize."""
    issuer = FakeWyzeIssuer()
    inject_fake_issuers(wyze=issuer)
    client, app, target_path = _first_run_app(tmp_path)

    login = client.post(
        "/api/auth/wyze/login",
        json={
            "email": "u@example.com",
            "password": "pw",
            "api_id": "api-id-123",
            "api_key": "api-key-456",
        },
    )
    assert login.status_code == 200, login.text
    assert login.json()["status"] == "2fa_required"

    verify = client.post(
        "/api/auth/wyze/verify",
        json={"session_id": login.json()["session_id"], "code": "654321"},
    )
    assert verify.json()["status"] == "authenticated", verify.text

    finalize = client.post("/api/setup/finalize", json=_wizard_payload())
    assert finalize.status_code == 200, finalize.text

    saved = yaml.safe_load(target_path.read_text(encoding="utf-8"))
    assert saved["wyze"]["key_id"] == "api-id-123"
    assert saved["wyze"]["api_key"] == "api-key-456"


def _run_provider_cards_dom_check(tmp_path: Path) -> dict[str, Any]:
    """Run the headless provider-card harness and return its DOM_RESULT payload."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the provider-card DOM-level test")
    harness = Path(__file__).parent / "js" / "setup_provider_cards_dom_check.mjs"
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
            return json.loads(line[len("DOM_RESULT=") :])
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


def test_every_provider_card_exposes_canonical_actions(tmp_path: Path) -> None:
    """TR-8 (AC1/AC5): every connected manifest provider card exposes the canonical actions."""
    rendered = _run_provider_cards_dom_check(tmp_path)
    expected = ["Test", "Adopt Stream", "Rotate credentials", "Log out"]

    cards = rendered["before"]["cards"]
    assert {card["id"] for card in cards} == {
        "card-provider-wyze",
        "card-provider-ring",
    }
    for card in cards:
        assert card["buttons"] == expected
        for label in expected:
            assert card["buttons"].count(label) == 1
        assert len(card["buttonIds"]) == len(set(card["buttonIds"])) == 4


def test_rotate_button_opens_forced_reauth_and_posts_to_rotate(tmp_path: Path) -> None:
    """TR-2 (AC2): Rotate opens the forced modal and posts to /rotate with force."""
    rendered = _run_provider_cards_dom_check(tmp_path)

    assert rendered["rotate"]["display"] == "flex"
    assert rendered["rotate"]["title"] == "Rotate WYZE credentials"
    assert rendered["rotate"]["force"] is True
    assert rendered["rotateRequest"]["url"].endswith("/api/auth/wyze/rotate")
    assert rendered["rotateRequest"]["method"] == "POST"
    assert rendered["rotateRequest"]["body"]["force"] is True


def test_provider_cards_do_not_duplicate_on_rerender(tmp_path: Path) -> None:
    """TR-3 (AC3): re-entering Step 2 rebuilds the cards without duplicates."""
    rendered = _run_provider_cards_dom_check(tmp_path)
    expected = ["Test", "Adopt Stream", "Rotate credentials", "Log out"]

    after = rendered["after"]
    assert after["cardCount"] == 2
    assert after["duplicateIds"] == []
    for card in after["cards"]:
        assert card["buttons"] == expected
        for label in expected:
            assert card["buttons"].count(label) == 1


def test_setup_html_has_no_hardcoded_provider_cards() -> None:
    """TR-4 (AC5): the static markup has no cards; the shared component is the only path."""
    static = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
    html = (static / "setup.html").read_text(encoding="utf-8")
    script = (static / "js/setup-wizard.js").read_text(encoding="utf-8")
    component = (static / "js/components/provider-auth-card.js").read_text(encoding="utf-8")

    assert 'id="sidecar-providers-list"' in html
    for pid in ("wyze", "ring"):
        for element in (
            f'id="card-provider-{pid}"',
            f'id="btn-adopt-{pid}"',
            f'id="btn-auth-{pid}"',
            f'id="btn-rotate-{pid}"',
            f'id="btn-logout-{pid}"',
            f'id="btn-test-{pid}"',
        ):
            assert element not in html
    assert "modal-credentials" not in html
    assert "modal-2fa" not in html
    assert "cred-" not in html

    assert "ProviderAuthPanel" in script
    assert "renderProviderCards" not in script
    for label in ("Test", "Adopt Stream", "Rotate credentials", "Log out", "Connect"):
        assert label in component


def test_adopt_prefill_comes_from_the_manifest(tmp_path: Path) -> None:
    """TR-6 (AC1): Adopt pre-fills the same stream URI the old hardcoded card used."""
    rendered = _run_provider_cards_dom_check(tmp_path)

    assert rendered["adopt"]["url"] == "rtsp://localhost:8554/wyze_cam"
    assert rendered["adopt"]["cameraId"] == "wyze-camera"
    assert rendered["adopt"]["cameraName"] == "Wyze Cam Bridge"

    providers = Path(__file__).parents[1] / "src/lookout/providers"
    wyze = json.loads((providers / "wyze" / "manifest.json").read_text(encoding="utf-8"))
    ring = json.loads((providers / "ring" / "manifest.json").read_text(encoding="utf-8"))
    assert wyze["default_stream_url"] == "rtsp://localhost:8554/wyze_cam"
    assert ring["default_stream_url"] == "ring://doorbell_1"


def test_finalize_keeps_explicit_body_credentials(tmp_path: Path) -> None:
    """A body that supplies provider credentials overrides the live values."""
    issuer = FakeWyzeIssuer(
        tokens={"access_token": "NO2FA_A", "refresh_token": "NO2FA_R"},
        challenge=None,
    )
    inject_fake_issuers(wyze=issuer)
    client, app, target_path = _first_run_app(tmp_path)
    client.post(
        "/api/auth/wyze/login",
        json={"email": "u@example.com", "password": "pw"},
    )

    payload = _wizard_payload()
    payload["wyze"] = {
        "auth_token": "EXPLICIT_A",
        "refresh_token": "EXPLICIT_R",
        "email": "explicit@example.com",
    }
    finalize = client.post("/api/setup/finalize", json=payload)
    assert finalize.status_code == 200, finalize.text
    assert app.state.config.wyze.auth_token == "EXPLICIT_A"
    saved = yaml.safe_load(target_path.read_text(encoding="utf-8"))
    assert saved["wyze"]["auth_token"] == "EXPLICIT_A"


def test_setup_test_notification_ping_makes_real_ntfy_request(
    unconfigured_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-15: the ntfy test ping performs one real request and reports 200."""
    app, _ = unconfigured_app
    client = TestClient(app)
    posts: list[str] = []

    class FakeResponse:
        status_code = 200

    async def fake_post(self, url, *args, **kwargs):
        posts.append(str(url))
        return FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://ntfy.local:8089/cameras"},
    )
    body = response.json()
    assert len(posts) == 1
    assert response.json()["sent"] is True and body["status_code"] == 200


def test_setup_test_notification_ping_reports_non_2xx(
    unconfigured_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-16: a non-2xx ntfy response is reported as a failure."""
    app, _ = unconfigured_app
    client = TestClient(app)

    class FakeResponse:
        status_code = 500

    async def fake_post(self, url, *args, **kwargs):
        return FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "ntfy", "destination": "http://ntfy.local:8089/cameras"},
    )
    body = response.json()
    assert body["sent"] is False and body["status_code"] == 500


def test_setup_test_notification_rejects_unsupported_target_type(
    unconfigured_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-17: an unimplemented target type is rejected without a request."""
    app, _ = unconfigured_app
    client = TestClient(app)
    posts: list[str] = []

    async def fake_post(self, url, *args, **kwargs):
        posts.append(str(url))
        return None

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post(
        "/api/setup/test-notification",
        json={"target_type": "webhook", "destination": "http://localhost:8080/webhook"},
    )
    body = response.json()
    assert body["sent"] is False
    assert "unsupported" in body["message"].lower()
    assert posts == []


def _existing_ntfy_config(tmp_path: Path) -> tuple[TestClient, Any, Path]:
    target_path = tmp_path / "config.yaml"
    target_path.write_text(
        yaml.safe_dump(
            {
                "system_name": "Existing Lookout",
                "cameras": [{"id": "cam1", "name": "Cam", "stream_url": "rtsp://example/cam1"}],
                "notification_targets": [
                    {
                        "name": "ntfy-cameras",
                        "target_type": "ntfy",
                        "destination": "http://ntfy.local:8089/cameras",
                        "min_threat_level": 0,
                        "enabled": True,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=target_path,
    )
    return TestClient(app), app, target_path


def test_setup_finalize_preserves_existing_ntfy_target(tmp_path: Path) -> None:
    """TR-18: an empty submitted list preserves the on-disk ntfy target byte-for-byte."""
    client, _app, target_path = _existing_ntfy_config(tmp_path)
    before = target_path.read_bytes()

    response = client.post("/api/setup/finalize", json={"notification_targets": []})

    assert response.status_code == 200, response.text
    assert response.json()["changed"] is False
    after = yaml.safe_load(target_path.read_text(encoding="utf-8"))
    assert after["notification_targets"][0]["destination"] == "http://ntfy.local:8089/cameras"
    assert after["notification_targets"][0]["target_type"] == "ntfy"
    assert target_path.read_bytes() == before


def test_setup_finalize_rejects_enabled_unsupported_target_with_422(
    tmp_path: Path,
) -> None:
    """TR-19: an enabled webhook target is refused instead of persisted."""
    client, _app, target_path = _existing_ntfy_config(tmp_path)

    response = client.post(
        "/api/setup/finalize",
        json={
            "notification_targets": [
                {
                    "name": "home-assistant-webhook",
                    "target_type": "webhook",
                    "destination": "http://localhost:8080/webhook",
                    "enabled": True,
                }
            ]
        },
    )

    assert response.status_code == 422
    assert "ntfy" in response.json()["detail"]
    assert (
        yaml.safe_load(target_path.read_text(encoding="utf-8"))["notification_targets"][0][
            "target_type"
        ]
        == "ntfy"
    )


def test_setup_finalize_refuses_config_written_by_newer_lookout(tmp_path: Path) -> None:
    """TR-20: an unknown field marks the document as written by a newer build."""
    target_path = tmp_path / "config.yaml"
    original = (
        "system_name: Lookout\n"
        "future_field: true\n"
        "notification_targets:\n"
        "- name: ntfy-cameras\n"
        "  target_type: ntfy\n"
        "  destination: http://ntfy.local:8089/cameras\n"
    )
    target_path.write_text(original, encoding="utf-8")
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=target_path,
    )
    client = TestClient(app)

    response = client.post("/api/setup/finalize", json={})

    assert response.status_code == 422
    assert "newer Lookout" in response.json()["detail"]
    assert target_path.read_text(encoding="utf-8") == original


def test_setup_finalize_rebinds_notification_runtime_without_restart(
    tmp_path: Path,
) -> None:
    """TR-21: finalize swaps the runtime and rebinds the event service."""
    client, app, _target_path = _existing_ntfy_config(tmp_path)
    old_runtime = app.state.notification_runtime

    response = client.post(
        "/api/setup/finalize",
        json={
            "notification_targets": [
                {
                    "name": "ntfy-cameras",
                    "target_type": "ntfy",
                    "destination": "http://ntfy.local:8089/cameras-new",
                    "min_threat_level": 0,
                    "enabled": True,
                }
            ]
        },
    )

    assert response.status_code == 200, response.text
    new_runtime = app.state.notification_runtime
    assert new_runtime is not old_runtime
    assert app.state.event_service.notification is app.state.notification_runtime
    assert new_runtime.dispatcher.topic_url.endswith("/cameras-new")
