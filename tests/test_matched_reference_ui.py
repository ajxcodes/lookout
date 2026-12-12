"""Matched-reference and catalog-drop UI wiring + headless harnesses (#286)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
_INDEX = ROOT / "src/lookout/adapters/web/static/index.html"
_PLAYER = _JS_DIR / "components" / "event-player.js"


def _run_harness(name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", str(ROOT / "tests/js" / name), str(_JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


# TR-16 / AC3 — no-photo and unknown states never create an <img>.
def test_matched_reference_dom_harness() -> None:
    result = _run_harness("matched_reference_dom_check.mjs")
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-17 / AC3 — both the AI details card and the story panel render references.
def test_event_and_story_detail_wire_reference_rendering() -> None:
    js = _PLAYER.read_text(encoding="utf-8")
    html = _INDEX.read_text(encoding="utf-8")

    assert "renderMatchedReferences" in js
    assert 'from "../utils/matched-reference.js"' in js
    assert "ai-details-reference" in js
    assert "player-story-reference" in js
    assert html.count('id="ai-details-reference"') == 1
    assert html.count('id="player-story-reference"') == 1


# TR-18 / AC1 — a catalog drop posts exactly one multipart resident mutation.
def test_catalog_drop_dom_harness() -> None:
    result = _run_harness("catalog_drop_dom_check.mjs")
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout
