"""Settings UI and weight-hygiene coverage for issue #289."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
HARNESS = REPO_ROOT / "tests" / "js" / "audio_provisioning_dom_check.mjs"
DOCS = REPO_ROOT / "docs" / "audio-provisioning.md"


def test_audio_provisioning_dom_harness(tmp_path: Path) -> None:
    """TR-12 (AC4): the headless panel harness renders and mutates correctly."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the audio provisioning DOM test")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout, proc.stdout


def test_settings_audio_tab_is_wired_and_upload_uses_form_data() -> None:
    """TR-13 (AC4): the Audio tab exists and uploads never send a path."""
    html = INDEX.read_text(encoding="utf-8")
    assert html.count('data-settings-tab="audio"') == 1
    assert html.count('data-settings-panel="audio"') == 1
    for element_id in (
        "audio-capability-status",
        "audio-model-path",
        "audio-class-map-path",
        "audio-last-validation",
        "audio-model-file",
        "audio-class-map-file",
        "audio-validate-btn",
        "audio-upload-btn",
        "audio-camera-list",
    ):
        assert f'id="{element_id}"' in html, element_id

    modal = (JS_DIR / "components" / "settings-modal.js").read_text(encoding="utf-8")
    assert 'from "../utils/audio-provisioning.js"' in modal
    for method in ("loadAudioSettings", "validateAudioPair", "uploadAudioModel", "selectAudioPair"):
        assert f"{method}(" in modal, method
    for endpoint in (
        "api/settings/audio/model/validate",
        "api/settings/audio/model",
        "api/settings/audio/model/select",
    ):
        assert endpoint in modal, endpoint

    helper = (JS_DIR / "utils" / "audio-provisioning.js").read_text(encoding="utf-8")
    upload_helper = helper.split("export function buildAudioUploadForm", 1)[1].split(
        "export function audioValidationMessage", 1
    )[0]
    assert "new Impl()" in upload_helper
    assert 'form.append("model"' in upload_helper
    assert 'form.append("class_map"' in upload_helper
    assert "model_path" not in upload_helper
    assert "class_map_path" not in upload_helper


def test_model_weights_and_validation_sidecar_are_gitignored() -> None:
    """TR-14 (AC5): weights and the validation sidecar never enter git."""
    git = shutil.which("git")
    if not git:
        pytest.skip("git is required to prove the no-weights policy")
    for ignored in (
        "models/yamnet.onnx",
        "models/yamnet_class_map.csv",
        "models/.audio-validation.json",
        "data/models/yamnet.onnx",
    ):
        proc = subprocess.run(
            [git, "check-ignore", "-q", ignored],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, ignored

    docs = DOCS.read_text(encoding="utf-8")
    assert "LOOKOUT_MODEL_DIR" in docs
    assert "Never commit model weights" in docs
