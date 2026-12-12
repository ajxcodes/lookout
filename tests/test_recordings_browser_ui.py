"""TR-23/TR-24: recordings browser DOM and pure time-math harnesses."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
JS_DIR = REPO_ROOT / "src/lookout/adapters/web/static/js"
COMPONENT = JS_DIR / "components" / "recordings-browser.js"
UTILS = JS_DIR / "utils" / "recordings.js"
HARNESS = REPO_ROOT / "tests" / "js" / "recordings_browser_check.mjs"
UTILS_HARNESS = REPO_ROOT / "tests" / "js" / "recordings_utils_check.mjs"


def _run(harness: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the recordings browser harness")
    return subprocess.run(
        [node, str(harness), str(JS_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_recordings_browser_dom_harness_passes() -> None:
    proc = _run(HARNESS)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    assert "3 segments" in proc.stdout and "1 gap" in proc.stdout


def test_recording_time_math_is_defensive() -> None:
    proc = _run(UTILS_HARNESS)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    source = UTILS.read_text(encoding="utf-8")
    for helper in (
        "normalizeSegments",
        "segmentAtTime",
        "uncoveredRanges",
        "formatBytes",
        "validateExportRange",
    ):
        assert f"export function {helper}" in source


def test_browser_exposes_stable_control_ids_and_states() -> None:
    source = COMPONENT.read_text(encoding="utf-8")
    for control_id in (
        "recordings-camera",
        "recordings-day",
        "recordings-export-start",
        "recordings-export-end",
        "recordings-export-btn",
        "recordings-export-status",
    ):
        assert control_id in source
    for copy in (
        "Continuous recording isn't supported for this camera",
        "Continuous recording is off for this camera",
        "No continuous recordings for ",
        "Couldn't load continuous recordings",
        "Preparing export…",
        "This export expired and was removed by retention",
    ):
        assert copy in source
