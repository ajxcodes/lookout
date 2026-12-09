"""Headless UI coverage for the redesigned native discovery panel."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_JS_DIR = Path(__file__).parents[1] / "src/lookout/adapters/web/static/js"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the native discovery UX test")
    harness = Path(__file__).parent / "js" / "native_discovery_ux_check.mjs"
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


def test_discovery_panel_starts_with_adopt_disabled_and_select_all_unchecked(
    tmp_path: Path,
) -> None:
    result = _run_harness(tmp_path)
    assert (
        result["initial"]["adoptDisabled"] is True
        and result["initial"]["selectAllChecked"] is False
        and result["initial"]["state"] == "idle"
    )


def test_select_all_and_per_device_selection_update_adopt_state(tmp_path: Path) -> None:
    result = _run_harness(tmp_path)
    assert (
        result["selection"]["adoptDisabled"] is False
        and result["selection"]["selectAllIndeterminate"] is True
        and result["selectAll"]["allChecked"] is True
        and result["selectAll"]["count"] == 2
    )


def test_loading_empty_error_and_success_states_are_rendered(tmp_path: Path) -> None:
    result = _run_harness(tmp_path)
    assert (
        result["loading"]["state"] == "loading"
        and result["empty"]["state"] == "empty"
        and result["error"]["state"] == "error"
        and result["adopted"]["state"] == "success"
        and "Native ingestion enabled" in result["adopted"]["text"]
    )


def test_restart_required_adoption_keeps_the_explicit_instruction(tmp_path: Path) -> None:
    result = _run_harness(tmp_path)
    assert "Restart Lookout to activate native ingestion" in result["restart"]["text"]
