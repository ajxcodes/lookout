"""Camera diagnostics UI: DOM harness plus static wiring/read-only guard."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"
_COMPONENT = _JS_DIR / "components/camera-diagnostics.js"
_SETTINGS = _JS_DIR / "components/settings-modal.js"


def test_camera_diagnostics_dom_harness(tmp_path: Path) -> None:
    """TR-16 (AC1/AC4/AC5): the DOM harness proves states, redaction, and checks."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the camera diagnostics DOM surface test")
    harness = Path(__file__).parent / "js" / "camera_diagnostics_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout


def test_settings_modal_wires_diagnostics_without_mutating_endpoints() -> None:
    """TR-17 (AC3): Settings wires the panel and the component never mutates cameras."""
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")
    settings = _SETTINGS.read_text(encoding="utf-8")
    component = _COMPONENT.read_text(encoding="utf-8")

    assert index_html.count('id="camera-diagnostics-list"') == 1
    assert index_html.count('id="camera-diagnostics-status"') == 1
    assert "renderCameraDiagnostics" in settings and "runDiagnosticAction" in settings
    assert "loadCameraDiagnostics" in settings

    for url in (
        "/snapshot",
        "/live/diagnostics",
        "/api/settings/audio",
        "/diagnostics/logs",
        "/notification-targets/",
    ):
        assert url in component, url
    for method in ('method: "PUT"', 'method: "PATCH"', 'method: "DELETE"'):
        assert method not in component, method
    assert component.count('method: "POST"') == 1
    assert "notification-targets/" in component
