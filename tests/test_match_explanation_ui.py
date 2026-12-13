"""Match-explanation player wiring, headless harness, and phone-safe CSS (#294)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
_INDEX = ROOT / "src/lookout/adapters/web/static/index.html"
_VIEWER_CSS = ROOT / "src/lookout/adapters/web/static/css/viewer.css"
_PLAYER = _JS_DIR / "components" / "event-player.js"
_RENDERER = _JS_DIR / "utils" / "match-explanation.js"
_SETTINGS = _JS_DIR / "components" / "settings-modal.js"
_APP = _JS_DIR / "app.js"

_CLASSES = (
    "match-explanation",
    "match-explanation-title",
    "match-explanation-box",
    "match-explanation-rejected",
    "match-explanation-photo",
    "match-explanation-facts",
    "match-explanation-verdict",
    "match-explanation-detail",
    "match-explanation-warning",
    "match-explanation-reason",
    "match-explanation-candidates",
    "match-explanation-actions",
    "match-explanation-action",
)


def _run_harness(name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", str(ROOT / "tests/js" / name), str(_JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


# TR-17 / AC2-AC3 — the renderer's matched/unknown/absent contracts.
def test_match_explanation_dom_harness() -> None:
    result = _run_harness("match_explanation_dom_check.mjs")
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-18 / AC3 — the AI details card and story panel both render the explanation.
def test_event_and_story_detail_render_explanation() -> None:
    js = _PLAYER.read_text(encoding="utf-8")
    html = _INDEX.read_text(encoding="utf-8")
    app = _APP.read_text(encoding="utf-8")

    assert 'from "../utils/match-explanation.js"' in js
    assert "renderMatchExplanation" in js
    assert "ai-details-match-explanation" in js
    assert "player-story-match-explanation" in js
    assert "match_explanation" in js
    assert html.count('id="ai-details-match-explanation"') == 1
    assert html.count('id="player-story-match-explanation"') == 1
    assert html.count('id="ai-details-match-explanation" aria-label="Match explanation"') == 1
    assert html.count('id="player-story-match-explanation" aria-label="Match explanation"') == 1
    assert "onOpenCatalog" in app
    assert "openEntity" in app


# TR-19 / AC3 — every class is styled, the phone block stacks, and controls are native.
def test_match_explanation_is_phone_width_safe_and_keyboard_reachable() -> None:
    css = _VIEWER_CSS.read_text(encoding="utf-8")
    renderer = _RENDERER.read_text(encoding="utf-8")
    settings = _SETTINGS.read_text(encoding="utf-8")

    for name in _CLASSES:
        assert f".{name}" in css, name

    phone_blocks = re.findall(r"@media \(max-width: 640px\) \{(.*?)\n\}", css, re.S)
    matching = [block for block in phone_blocks if ".match-explanation-box" in block]
    assert matching, "the 640px phone block must stack the explanation"
    phone = matching[0]
    assert "flex-direction: column" in phone
    assert ".match-explanation-photo" in phone

    assert 'document.createElement("img")' in renderer
    assert 'document.createElement("button")' in renderer
    assert 'document.createElement("a")' in renderer
    assert 'button.type = "button"' in renderer
    assert 'setAttribute("aria-label"' in renderer
    assert "img.alt =" in renderer
    assert 'innerHTML = ""' in renderer
    assert "tabindex" not in renderer.lower()
    assert ".style." not in renderer

    # The catalog link is intercepted by the player but still navigates on its
    # own, so the same control works with and without JavaScript wiring.
    assert "?open=settings&section=entity-catalog&entity=" in renderer
    assert "async openEntity(entityId)" in settings
    assert ".entity-edit" in settings
