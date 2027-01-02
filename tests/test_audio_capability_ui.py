"""Audio capability and audio-toggle UI contracts plus Node helper harness (#346)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).parents[1]
_STATIC = _REPO / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"
_INDEX = _STATIC / "index.html"


def test_camera_settings_and_notifications_links_ui_expose_audio_and_companion_controls() -> None:
    """TR-23: HTML/JS expose the new controls, formatter, and links contract."""
    html = _INDEX.read_text(encoding="utf-8")
    settings_js = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")
    app_js = (_JS_DIR / "app.js").read_text(encoding="utf-8")
    camera_settings_js = (_JS_DIR / "utils/camera-settings.js").read_text(encoding="utf-8")
    capability_js = (_JS_DIR / "utils/audio-capability.js").read_text(encoding="utf-8")
    css = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((_STATIC / "css").glob("*.css"))
    )

    for element_id in (
        "setting-public-url",
        "setting-companion-app-links",
        "cs-cam-record-audio",
        "cs-cam-audio-classification",
        "cs-cam-audio-capability",
    ):
        assert f'id="{element_id}"' in html, element_id

    assert "api/settings/links" in settings_js
    assert "companion_app_links" in settings_js
    assert "record_audio" in settings_js
    assert "cs-cam-record-audio" in app_js
    assert "cs-cam-audio-classification" in app_js
    assert "cs-cam-audio-capability" in app_js
    assert "/diagnostics" in app_js
    assert "record_audio" in camera_settings_js
    assert "export function formatAudioCapability" in capability_js

    # Cache-buster contract stays at exactly three tokens; new markup reuses
    # existing styled classes only.
    assert html.count("?v=") == 3
    camera_audio_markup = html[
        html.index('id="cs-cam-record-audio"') - 200 : html.index('id="cs-cam-audio-capability"')
        + 200
    ]
    classes = set()
    for match in re.finditer(r'class="([^"]+)"', camera_audio_markup):
        classes.update(match.group(1).split())
    assert classes <= {
        "setting-group",
        "setting-label",
        "form-input",
        "setting-desc",
        "cam-notif-status",
    }
    for name in classes:
        assert re.search(rf"\.{re.escape(name)}(?![\w-])", css), name


def test_audio_capability_dom_harness_builds_toggles_and_formats_capability(
    tmp_path: Path,
) -> None:
    """TR-24: Node harness proves tri-state mapping and honest capability formatting."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the audio capability helper harness")
    harness = _REPO / "tests" / "js" / "audio_capability_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
