"""TR-4: the timeline and Live Grid share one six-state empty-state model."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"


def test_empty_state_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/empty_state_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout
