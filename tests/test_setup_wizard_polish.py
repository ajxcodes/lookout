"""Headless DOM-level tests for the setup-wizard polish (#207).

Each test drives the real ES modules through ``tests/js/dom_shim.mjs`` and
asserts the DOM_RESULT payload reported by ``setup_wizard_polish_check.mjs``.
"""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"


def _run_polish_harness(tmp_path: Path, scenario: str) -> dict[str, Any]:
    """Run one harness scenario and return its DOM_RESULT payload."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the setup wizard polish harness")
    harness = Path(__file__).parent / "js" / "setup_wizard_polish_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR), scenario],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            return json.loads(line[len("DOM_RESULT=") :])
    raise AssertionError(f"polish harness produced no result: {proc.stdout} {proc.stderr}")


def test_provider_field_map_toggles_groups_and_retains_key_drafts(tmp_path: Path) -> None:
    """TR-18: visibility/labels follow the provider map and key drafts survive."""
    rendered = _run_polish_harness(tmp_path, "providers")
    states = rendered["states"]

    assert states["ollama"]["hostHidden"] is False
    assert states["ollama"]["keyHidden"] is True
    assert states["ollama"]["modelHidden"] is False
    assert states["ollama"]["hostRequired"] == "true"

    for cloud in ("gemini", "opencode"):
        assert states[cloud]["hostHidden"] is True
        assert states[cloud]["keyHidden"] is False
        assert states[cloud]["modelHidden"] is False
        assert states[cloud]["modelRequired"] == "true"
        assert states[cloud]["note"].strip()

    assert states["local_edge"]["hostHidden"] is True
    assert states["local_edge"]["keyHidden"] is True
    assert states["local_edge"]["modelHidden"] is True
    assert states["local_edge"]["note"].strip()

    # The stored Gemini secret makes the visible cloud key optional.
    assert states["gemini"]["keyRequired"] is None
    assert rendered["retainedKey"] == "DRAFT-GEMINI-KEY-207"
    # The retained draft must survive into the finalize payload, not just the
    # input: the progress save on provider change must not erase it.
    assert rendered["finalizeKey"] == "DRAFT-GEMINI-KEY-207"


def test_camera_validation_sets_inline_errors_and_blocks_rows(tmp_path: Path) -> None:
    """TR-19: empty, bad-scheme and duplicate drafts report inline and add no row."""
    rendered = _run_polish_harness(tmp_path, "camera")

    empty = rendered["empty"]
    assert empty["count"] == 0
    assert empty["idError"]
    assert empty["idInvalid"] == "true"

    bad_scheme = rendered["badScheme"]
    assert bad_scheme["count"] == 0
    assert "rtsp" in bad_scheme["urlError"]
    assert bad_scheme["urlInvalid"] == "true"

    duplicate = rendered["duplicate"]
    assert duplicate["count"] == 1
    assert "already" in duplicate["idError"]

    valid = rendered["valid"]
    assert valid["count"] == 1
    assert valid["rows"] == 1
    assert valid["idErrorHidden"] is True and valid["urlErrorHidden"] is True


def test_face_upload_reports_type_size_and_http_failures_inline(tmp_path: Path) -> None:
    """TR-20: upload failures are inline, detailed, and reset the file input."""
    rendered = _run_polish_harness(tmp_path, "face")

    wrong_type = rendered["wrongType"]
    assert "is-error" in wrong_type["statusClass"]
    assert "JPEG" in wrong_type["statusText"]
    assert wrong_type["uploadRequests"] == 0
    assert wrong_type["fileValue"] == ""

    oversize = rendered["oversize"]
    assert "is-error" in oversize["statusClass"]
    assert "5 MB" in oversize["statusText"]
    assert oversize["uploadRequests"] == 0
    assert oversize["fileValue"] == ""

    server_error = rendered["serverError"]
    assert "is-error" in server_error["statusClass"]
    assert "Unsupported image payload" in server_error["statusText"]
    assert server_error["fileValue"] == ""

    success = rendered["success"]
    assert "is-success" in success["statusClass"]
    assert success["statusText"].startswith("Uploaded")


def test_camera_rows_escape_names_and_label_remove_buttons(tmp_path: Path) -> None:
    """TR-21: camera names render as text and Remove buttons name their camera."""
    rendered = _run_polish_harness(tmp_path, "camera-rows")

    assert "<img" not in rendered["rowHtml"]
    assert '<img src=x onerror="alert(1)">' in rendered["nameText"]
    assert rendered["nameClass"] == "setup-camera-name"
    assert rendered["urlClass"] == "setup-camera-url"
    assert rendered["removeLabel"] == 'Remove <img src=x onerror="alert(1)"> camera'


def test_provider_panel_paints_loading_skeleton_before_cards(tmp_path: Path) -> None:
    """TR-22: the parent panel is busy with two skeletons until cards render."""
    rendered = _run_polish_harness(tmp_path, "loading")

    before = rendered["before"]
    assert before["ariaBusy"] == "true"
    assert before["skeletons"] == 2
    assert "Loading providers" in before["text"]

    after = rendered["after"]
    assert after["ariaBusy"] == "false"
    assert after["cards"] == 2
    assert after["skeletons"] == 0
    assert after["hasWyze"] is True and after["hasRing"] is True
