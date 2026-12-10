"""TR-3: the real timeline card renders typed, humanized, accessible markup."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"


def test_event_card_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/event_card_dom_check.mjs"), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout
