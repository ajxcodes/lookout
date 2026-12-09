"""Headless UI coverage for per-device emoji selection during discovery/adoption."""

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
        pytest.skip("node is required for the native discovery emoji test")
    harness = Path(__file__).parent / "js" / "native_discovery_emoji_check.mjs"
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


def test_discovery_rows_prefill_and_send_selected_emoji_map(tmp_path: Path) -> None:
    result = _run_harness(tmp_path)
    assert (
        result["initial"] == {"front-door": "🦉", "back-yard": "", "office": ""}
        and result["placeholders"] == {"front-door": "🦉", "back-yard": "🌲", "office": "💼"}
        and result["clearedBody"]["icons"] == {"ring-dev-1": "", "ring-dev-2": "🐶"}
        and "icons" not in result["untouchedBody"]
    )
