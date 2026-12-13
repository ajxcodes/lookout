"""TR-5…TR-7: System Administration tablist, panel IA, and lazy loading."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
COMPONENTS = STATIC / "css" / "components.css"
HARNESS = REPO_ROOT / "tests" / "js" / "settings_sections_dom_check.mjs"

SECTION_KEYS = [
    "appearance",
    "ai-runtime",
    "audio",
    "focus-view",
    "entity-catalog",
    "face-gallery",
    "home-assistant",
    "camera-management",
    "notifications",
    "integrations",
    "storage",
    "hardware",
    "reset",
]


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the settings sections DOM test")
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


def test_nav_is_a_sticky_tablist_with_one_panel_per_section() -> None:
    """TR-5 (AC4): thirteen tabs, thirteen panels, one initially visible panel."""
    html = INDEX.read_text(encoding="utf-8")
    css = COMPONENTS.read_text(encoding="utf-8")

    tabs = re.findall(r'<a[^>]*data-settings-tab="([^"]+)"[^>]*>', html)
    assert tabs == SECTION_KEYS
    assert html.count("data-settings-panel=") == 13
    assert 'role="tablist"' in html
    assert 'aria-label="Settings sections"' in html

    panel_tags = re.findall(
        r'<section[^>]*data-settings-panel="([^"]+)"[^>]*>',
        html,
    )
    assert panel_tags == SECTION_KEYS

    panel_open_tags = re.findall(
        r'<section[^>]*data-settings-panel="[^"]+"[^>]*>',
        html,
    )
    visible_tags = [tag for tag in panel_open_tags if " hidden" not in tag]
    assert len(visible_tags) == 1
    assert 'data-settings-panel="appearance"' in visible_tags[0]

    nav_block = re.search(r"(?m)^\.settings-nav\s*\{([^}]*)\}", css)
    assert nav_block is not None
    assert "position: sticky" in nav_block.group(1)


def test_open_loads_only_the_requested_section(tmp_path: Path) -> None:
    """TR-6 (AC5): openSection only calls the requested section loader."""
    rendered = _run_harness(tmp_path)
    opened = rendered["openSection"]

    assert opened["calls"] == ["integrations"]
    assert opened["selected"] == "true"
    assert opened["appearanceSelected"] == "false"
    assert opened["visible"] == ["integrations"]
    assert opened["active"] == "integrations"


def test_tab_activation_toggles_panels_and_loads_once(tmp_path: Path) -> None:
    """TR-7 (AC5): activation shows Loading…, hides the previous panel, loads once."""
    rendered = _run_harness(tmp_path)
    in_flight = rendered["inFlight"]
    settled = rendered["settled"]

    assert in_flight["statusText"] == "Loading…"
    assert in_flight["statusVisible"] is True
    assert in_flight["appearanceHidden"] is True
    assert in_flight["storageHidden"] is False
    assert in_flight["selected"] == "true"
    assert in_flight["appearanceSelected"] == "false"
    assert in_flight["visible"] == ["storage"]

    assert settled["storageLoads"] == 1
    assert settled["statusText"] == ""
    assert settled["visible"] == ["storage"]
    assert settled["calls"].count("storage") == 1


def test_keyboard_navigation_moves_between_tabs(tmp_path: Path) -> None:
    """ArrowRight activates the adjacent tab and keeps aria-selected truthful."""
    rendered = _run_harness(tmp_path)
    keyboard = rendered["keyboard"]
    assert keyboard["active"] == "hardware"
    assert keyboard["selected"] == "true"
