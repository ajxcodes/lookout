"""UI presentation tests for the read-only SD coverage lane (#72)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lookout.adapters.web.helpers import build_camera_card_data
from lookout.config.schema import CameraConfig

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"
_SCRUBBER = _JS_DIR / "components" / "scrubber.js"
_APP = _JS_DIR / "app.js"
_CSS = Path(__file__).parents[1] / "src/lookout/adapters/web/static/css/viewer.css"


def _camera(**overrides: object) -> CameraConfig:
    data: dict[str, object] = {
        "id": "cam1",
        "name": "Cam 1",
        "stream_url": "rtsp://localhost/cam1",
    }
    data.update(overrides)
    return CameraConfig(**data)


def _load_body() -> str:
    app = _APP.read_text(encoding="utf-8")
    return app.split("async loadSdCoverage(cam)", 1)[1].split("\n  hideSdCoverage", 1)[0]


def _method_body(start_marker: str, end_marker: str) -> str:
    app = _APP.read_text(encoding="utf-8")
    return app.split(start_marker, 1)[1].split(end_marker, 1)[0]


def test_scrubber_exposes_read_only_coverage_lane() -> None:
    scrubber = _SCRUBBER.read_text(encoding="utf-8")
    css = _CSS.read_text(encoding="utf-8")

    assert "setCoverage(coverage)" in scrubber
    assert "sd-coverage-lane" in scrubber
    assert "sd-coverage-segment" in scrubber
    assert ".sd-coverage-segment" in css
    assert "pointer-events: none" in css
    assert "setEvents(events, opts = {})" in scrubber


def test_coverage_lane_hidden_until_supported() -> None:
    body = _load_body()

    assert body.index("hideSdCoverage()") < body.index("fetch(")
    assert body.index("hideSdCoverage()") < body.index("if (!data || !data.supported)")
    assert body.index("cam.sd_coverage_enabled !== true") < body.index("fetch(")


def test_coverage_fetch_is_get_only() -> None:
    body = _load_body()
    scrubber = _SCRUBBER.read_text(encoding="utf-8").lower()

    assert "/sd_coverage" in body
    for verb in ("POST", "PUT", "PATCH", "DELETE"):
        assert verb not in body
    for verb in ("playback", "download", "seek"):
        assert verb not in scrubber


def test_focus_and_grid_toggle_coverage_lane() -> None:
    focus_body = _method_body("switchToFocus(cam = null", "async playEvent")
    grid_body = _method_body("switchToGrid() {", "switchToFocus(")

    assert "loadSdCoverage(" in focus_body
    assert "hideSdCoverage()" in grid_body


def test_coverage_bucket_math_matches_timeline() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the coverage bucket-math harness")
    harness = Path(__file__).parent / "js" / "sd_coverage_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.startswith("COVERAGE_RESULT=")]
    assert lines, proc.stdout
    result = json.loads(lines[0][len("COVERAGE_RESULT=") :])

    assert result["buckets"] == 24
    assert result["first"] == 1
    assert result["second"] == 0
    assert result["half"] == 0.5
    assert result["seconds"] == 3600
    assert result["duration"] == "2 h 15 m"
    assert result["zero"] == "No recordings"


def test_camera_card_exposes_sd_coverage_flag() -> None:
    assert build_camera_card_data(_camera(sd_coverage_enabled=True))["sd_coverage_enabled"] is True
    assert build_camera_card_data(_camera())["sd_coverage_enabled"] is False
