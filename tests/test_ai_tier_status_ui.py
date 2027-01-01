"""Settings UI surface tests for AI tier status, primary tier, and escalation."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).parents[1]
_STATIC = _REPO_ROOT / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"


def test_settings_ai_panel_declares_tier_status_surface() -> None:
    """TR-11: index.html, settings-modal.js, and viewer.css declare the surface."""
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")
    settings_modal = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")
    viewer_css = (_STATIC / "css/viewer.css").read_text(encoding="utf-8")

    section_start = index_html.index('id="section-ai"')
    section_end = index_html.index("</section>", section_start)
    section_ai = index_html[section_start:section_end]
    for element_id in ("ai-primary-tier", "ai-escalation-config", "ai-tier-status-list"):
        assert f'id="{element_id}"' in section_ai

    assert "renderAiTierStatus" in settings_modal
    assert "utils/ai-tier-status.js" in settings_modal
    for css_class in (
        "ai-tier-summary",
        "ai-tier-primary",
        "ai-tier-escalation",
        "ai-tier-status-list",
        "ai-tier-row",
        "ai-tier-name",
        "ai-tier-status",
    ):
        assert f".{css_class}" in viewer_css


def test_ai_tier_status_dom_harness_renders_statuses_primary_and_escalation(
    tmp_path: Path,
) -> None:
    """TR-12: the DOM harness renders primary, escalation, and all four statuses."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the AI tier status DOM surface test")
    harness = _REPO_ROOT / "tests" / "js" / "ai_tier_status_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    result: dict[str, Any] | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            result = json.loads(line[len("DOM_RESULT=") :])
            break
    assert result is not None, f"DOM harness produced no result: {proc.stdout} {proc.stderr}"
    assert result["primary"] == "local_edge"
    assert "ollama" in result["escalation"]
    for token in ("active", "not_configured", "disabled", "degraded"):
        assert token in result["rowStatuses"]
        assert any(token in status for status in result["statuses"])
        assert token in result["labels"]
