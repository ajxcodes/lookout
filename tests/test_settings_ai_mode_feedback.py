"""TR-8/TR-9: AI-mode save failure and success inline feedback."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
JS_DIR = REPO_ROOT / "src/lookout/adapters/web/static/js"
HARNESS = REPO_ROOT / "tests" / "js" / "settings_ai_feedback_dom_check.mjs"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the AI mode feedback DOM test")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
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


def test_ai_mode_failure_reverts_and_reports_inline(tmp_path: Path) -> None:
    """TR-8 (AC6): a failed save restores the select and shows inline error."""
    rendered = _run_harness(tmp_path)
    failure = rendered["failure"]

    assert failure["value"] == "auto"
    assert "Couldn't update AI mode" in failure["feedbackText"]
    assert failure["feedbackHidden"] is False
    assert failure["isError"] is True
    assert failure["isSuccess"] is False
    assert "error" in failure["toasts"]


def test_ai_mode_success_updates_inline_state(tmp_path: Path) -> None:
    """TR-9 (AC6): success keeps the value, reports success, and notifies once."""
    rendered = _run_harness(tmp_path)
    success = rendered["success"]

    assert success["value"] == "local_only"
    assert success["storedMode"] == "local_only"
    assert success["feedbackHidden"] is False
    assert success["isSuccess"] is True
    assert success["isError"] is False
    assert success["onAiModeChangedCalls"] == 1
