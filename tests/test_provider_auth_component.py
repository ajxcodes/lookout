"""Parity tests for the shared provider-auth component used by both surfaces."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"
_CANONICAL_ACTIONS = [
    "Adopt Stream",
    "Authenticate",
    "Rotate credentials",
    "Log out",
    "Test",
]


def _run_parity_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the provider-auth parity DOM test")
    harness = Path(__file__).parent / "js" / "provider_auth_parity_dom_check.mjs"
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


def test_both_surfaces_render_the_same_provider_auth_actions_and_status(
    tmp_path: Path,
) -> None:
    """TR-1 (AC1/AC4): both surfaces expose the same action set and status text."""
    rendered = _run_parity_harness(tmp_path)
    setup = rendered["setup"]
    admin = rendered["admin"]

    assert setup["actions"] == admin["actions"] == _CANONICAL_ACTIONS
    assert setup["statuses"] == admin["statuses"]
    assert set(setup["statuses"]) == {"wyze", "ring"}


def test_both_surfaces_authenticate_rotate_logout_and_test(tmp_path: Path) -> None:
    """TR-2 (AC2/AC4): both surfaces run the full auth lifecycle."""
    rendered = _run_parity_harness(tmp_path)
    for surface in ("setup", "admin"):
        calls = rendered["calls"][surface]
        urls = [call["url"] for call in calls]
        assert any(url.endswith("/api/auth/wyze/status") for url in urls), surface
        assert any(url.endswith("/api/auth/wyze/login") for url in urls), surface
        assert any(url.endswith("/api/auth/wyze/verify") for url in urls), surface
        assert any(url.endswith("/api/auth/wyze/resend") for url in urls), surface
        assert any(url.endswith("/api/auth/wyze/logout") for url in urls), surface
        assert any(url.endswith("/api/auth/wyze/test-connection") for url in urls), surface

        rotate_calls = [c for c in calls if c["url"].endswith("/api/auth/wyze/rotate")]
        assert rotate_calls, surface
        assert rotate_calls[0]["body"]["force"] is True, surface


def test_provider_card_and_auth_modal_code_lives_only_in_the_shared_component() -> None:
    """TR-3 (AC3): no duplicated card/modal implementation remains."""
    wizard = (_JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    settings = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")
    setup_html = (_STATIC / "setup.html").read_text(encoding="utf-8")
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")

    assert "ProviderAuthPanel" in wizard
    assert "ProviderAuthPanel" in settings
    assert "renderProviderCards" not in wizard
    assert "open2faModal" not in wizard
    assert "submitCredentials" not in wizard
    assert "open2faModal" not in settings
    assert "modal-credentials" not in setup_html
    assert "modal-2fa" not in setup_html
    assert "btn-test-conn" not in settings
    assert "sidecar bridge" not in settings.lower()
    assert "sidecar bridge" not in index_html.lower()
    assert "Sidecar Bridges" not in index_html


def test_credential_values_are_never_rendered_or_logged(tmp_path: Path) -> None:
    """TR-4 (AC6): credential values never reach DOM text/attributes or logs."""
    rendered = _run_parity_harness(tmp_path)
    secrets = rendered["secrets"]
    assert secrets["rendered"] is False
    assert secrets["logged"] is False
    assert secrets["cleared"] is True


def test_provider_manifests_expose_auth_guidance() -> None:
    """TR-5 (AC5): provider-specific guidance comes from the manifests."""
    app = create_app(config=LookoutConfig(system_name="Provider Guidance Test"))
    client = TestClient(app)
    response = client.get("/api/providers")
    assert response.status_code == 200
    providers = {p["id"]: p for p in response.json()["providers"]}

    wyze_guidance = " ".join(providers["wyze"]["auth_guidance"])
    ring_guidance = " ".join(providers["ring"]["auth_guidance"]).lower()
    assert "SSO" in wyze_guidance
    assert "Developer API Key ID" in wyze_guidance
    assert "one-time" in ring_guidance


def test_shared_component_uses_only_the_unified_auth_contract() -> None:
    """TR-6 (AC7): one per-provider contract, no per-screen endpoints."""
    component = (_JS_DIR / "components/provider-auth-card.js").read_text(encoding="utf-8")
    wizard = (_JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    settings = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")

    for template in (
        "/api/auth/${providerId}/status",
        "/api/auth/${providerId}/login",
        "/api/auth/${providerId}/rotate",
        "/api/auth/${providerId}/verify",
        "/api/auth/${providerId}/resend",
        "/api/auth/${providerId}/logout",
        "/api/auth/${providerId}/test-connection",
        "/api/auth/adopt",
    ):
        assert template in component, template

    assert "/api/auth/wyze" not in component
    assert "/api/auth/ring" not in component
    assert "/api/auth/status" not in component
    assert "/api/auth/test-connection" not in component

    assert "/api/auth/" not in wizard
    assert "/api/auth/" not in settings


def test_provider_status_labels_are_shared_and_complete(tmp_path: Path) -> None:
    """TR-7 (AC1/AC3): the badge vocabulary is complete and shared."""
    rendered = _run_parity_harness(tmp_path)
    labels = rendered["statusLabels"]
    assert labels["pre_authenticated"] == "Connected (Pre-authenticated)"
    assert labels["authenticated"] == "Connected (Authenticated)"
    assert labels["connected"] == "Connected"
    assert labels["2fa_required"] == "2FA required"
    assert labels["logged_out"] == "Logged out"
    assert labels["error"] == "Authentication error"
    assert labels["disconnected"] == "Disconnected"
    assert labels["unknown"] == "Unconfigured"
