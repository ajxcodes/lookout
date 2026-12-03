"""Entry-context regression tests for the shared Setup Wizard (#142).

The Setup Wizard is reachable from first-run onboarding, System Administration,
and a forced camera reauthentication. These tests pin the three contexts, the
return targets, draft retention, and the absence of first-run side effects.

The DOM-level scenarios run through ``tests/js/setup_wizard_entry_points_check.mjs``
on the real ES modules; the page/server tests use the FastAPI test client.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, StorageConfig

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"
_HARNESS = Path(__file__).parent / "js" / "setup_wizard_entry_points_check.mjs"


def _run_scenario(tmp_path: Path, scenario: str) -> dict[str, Any]:
    """Run one headless entry-context scenario and return its DOM_RESULT payload."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the setup-wizard DOM-level tests")
    proc = subprocess.run(
        [node, str(_HARNESS), str(_JS_DIR), scenario],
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


def test_admin_entry_renders_credentials_only_and_done_returns_to_admin(
    tmp_path: Path,
) -> None:
    """TR-1 (AC1/AC2): admin launches the credentials-only surface and returns to admin."""
    result = _run_scenario(tmp_path, "admin")

    assert (
        result["source"] == "admin"
        and result["credentialsOnly"] is True
        and result["stepperHidden"] is True
        and result["panelVisible"] is True
        and result["mountId"] == "auth-only-providers-list"
        and result["closeLabel"] == "Done"
        and result["closeTarget"] == "/?open=settings&section=integrations"
        and result["adoptMode"] == "api"
    )


def test_reauth_entry_forces_provider_modal_and_returns_to_camera(
    tmp_path: Path,
) -> None:
    """TR-2 (AC1/AC2): reauth opens the forced modal and returns to the camera."""
    result = _run_scenario(tmp_path, "reauth")

    assert (
        result["source"] == "reauth"
        and result["modalDisplay"] == "flex"
        and result["modalTitle"] == "Rotate WYZE credentials"
        and result["forceAuth"] is True
        and result["closeLabel"] == "Back to camera"
        and result["returnTarget"] == "/cameras/front-door/live"
        and result["finalizeCalls"] == 0
    )


def test_legacy_reauth_query_maps_to_reauth_entry(tmp_path: Path) -> None:
    """TR-3 (AC1): the legacy ?reauth=<provider> query is the reauth alias."""
    result = _run_scenario(tmp_path, "legacy")

    assert (
        result["source"] == "reauth"
        and result["reauthProvider"] == "ring"
        and result["modalTitle"] == "Rotate RING credentials"
    )


def test_return_path_sanitizer_rejects_cross_origin_targets(tmp_path: Path) -> None:
    """TR-4 (AC2): only same-origin paths survive the return sanitizer."""
    result = _run_scenario(tmp_path, "return")

    assert (
        result["protocolRelative"] == "/safe"
        and result["absolute"] == "/safe"
        and result["backslash"] == "/safe"
        and result["relative"] == "/safe"
        and result["sameOrigin"] == "/cameras/front-door/live?x=1"
        and result["unknownSource"] == "onboarding"
        and result["invalidProvider"] == ""
    )


def test_wizard_progress_survives_reentry_without_reset(tmp_path: Path) -> None:
    """TR-5 (AC3): a second wizard instance restores step and entered values."""
    result = _run_scenario(tmp_path, "progress")

    assert (
        result["restoredStep"] == 3
        and result["residentName"] == "Persisted Resident"
        and result["cameraName"] == "Persisted Camera"
        and result["residentCount"] == 1
    )


def test_configured_entries_do_not_finalize_or_seed_first_run_defaults(
    tmp_path: Path,
) -> None:
    """TR-6 (AC4): admin/reauth never finalize and onboarding does not re-seed."""
    result = _run_scenario(tmp_path, "no-first-run")

    assert (
        result["adminFinalizeCalls"] == 0
        and result["reauthFinalizeCalls"] == 0
        and result["adminTargets"] == 0
        and result["reauthTargets"] == 0
        and result["onboardingTargets"] == 0
    )


def test_setup_page_exposes_entry_context_mount_points() -> None:
    """TR-7 (AC1): the served page carries the credentials-only mount points."""
    html = (_STATIC / "setup.html").read_text(encoding="utf-8")

    assert (
        'id="auth-only-panel"' in html
        and 'id="auth-only-providers-list"' in html
        and 'id="btn-auth-only-close"' in html
        and 'id="setup-title"' in html
        and 'id="setup-subtitle"' in html
    )


def test_configured_app_keeps_state_after_admin_and_reauth_entry(tmp_path: Path) -> None:
    """TR-8 (AC4): entering admin/reauth never rewrites a configured app."""
    path = tmp_path / "config.yaml"
    config = LookoutConfig(
        system_name="Entry Context Regression",
        cameras=[
            CameraConfig(
                id="front-door",
                name="Front Door",
                stream_url="rtsp://camera/front",
            )
        ],
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "data" / "lookout.db"),
        ),
    )
    path.write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False), encoding="utf-8"
    )
    before = path.read_bytes()

    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=path,
    )
    client = TestClient(app)

    admin = client.get("/setup?source=admin&return=%2F%3Fopen%3Dsettings%26section%3Dintegrations")
    assert admin.status_code == 200, admin.text
    assert 'id="auth-only-panel"' in admin.text

    reauth = client.get("/setup?source=reauth&reauth=wyze&return=%2Fcameras%2Ffront-door%2Flive")
    assert reauth.status_code == 200, reauth.text
    assert 'id="auth-only-providers-list"' in reauth.text

    status = client.get("/api/setup/status")
    assert (
        status.json()["configured"] is True
        and path.read_bytes() == before
        and '<base href="/">' in admin.text
    )


def test_launch_surfaces_link_to_the_right_entry_context() -> None:
    """TR-9 (AC1): settings launches admin mode; camera reauth carries a return path."""
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")
    settings_js = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")
    app_js = (_JS_DIR / "app.js").read_text(encoding="utf-8")

    assert (
        'id="open-credential-manager"' in index_html
        and "?source=admin&return=" in settings_js
        and "?source=reauth&reauth=" in app_js
        and "openSettingsFromLocation" in app_js
    )
