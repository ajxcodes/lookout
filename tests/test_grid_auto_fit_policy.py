"""Deterministic guards for the #200 Live Grid container-fit policy.

Two halves:

* the node harness drives the pure ``utils/grid-fit.js`` module over the
  documented 5/8/12/20-camera matrix and reports one ``RESULT=`` JSON line;
* source-level assertions pin the fitted/scroll/mobile stylesheet contract and
  the section-measuring controller in the real viewer assets.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
VIEWER_CSS = ROOT / "src/lookout/adapters/web/static/css/viewer.css"
LIVE_GRID_JS = JS_DIR / "components/live-grid.js"
HARNESS = ROOT / "tests/js/grid_fit_check.mjs"


@pytest.fixture(scope="module")
def harness_result() -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the grid fit policy harness")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return json.loads(line[len("RESULT=") :])
    raise AssertionError(f"harness produced no RESULT line: {proc.stdout} {proc.stderr}")


def _css() -> str:
    return VIEWER_CSS.read_text(encoding="utf-8")


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


def _media_blocks(css: str, condition: str) -> list[str]:
    blocks: list[str] = []
    marker = f"@media ({condition})"
    pos = 0
    while True:
        idx = css.find(marker, pos)
        if idx == -1:
            break
        brace = css.find("{", idx)
        depth = 0
        end = brace
        for i in range(brace, len(css)):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        blocks.append(css[brace + 1 : end])
        pos = end + 1
    return blocks


def _fn_body(source: str, name: str) -> str:
    match = re.search(rf"(?m)^  {re.escape(name)}\([^)]*\)\s*\{{", source)
    assert match is not None, f"missing method {name}"
    brace = match.end() - 1
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace : index + 1]
    raise AssertionError(f"unterminated function {name}")


# --- Pure policy (node harness) ---------------------------------------------


def test_harness_constants_match_the_documented_floor(harness_result: dict[str, Any]) -> None:
    constants = harness_result["constants"]
    assert constants["GRID_MIN_STAGE_WIDTH"] == 280
    assert constants["GRID_MIN_STAGE_HEIGHT"] == 158
    assert constants["GRID_MAX_STAGE_ASPECT"] == 2.4
    assert constants["GRID_MIN_STAGE_ASPECT"] == 1.0
    assert constants["GRID_TILE_CHROME_HEIGHT"] == 78
    assert constants["GRID_GAP"] == 16
    assert constants["GRID_MOBILE_BREAKPOINT"] == 960
    assert constants["GRID_PREFERRED_STAGE_ASPECT"] == pytest.approx(16 / 9)
    assert constants["GRID_DENSITY_COLUMNS"] == {
        "1-col": 1,
        "2-col": 2,
        "3-col": 3,
        "4-col": 4,
    }


def test_five_camera_fit_matrix_fits_1273_1472_1920_and_scrolls_at_1024(
    harness_result: dict[str, Any],
) -> None:
    matrix = harness_result["matrix"]
    assert matrix["5@914x562"] == {
        "columns": 3,
        "rows": 2,
        "stageWidth": 294,
        "stageHeight": 195,
        "fitted": True,
        "scrolls": False,
    }
    assert matrix["5@1110x662"] == {
        "columns": 3,
        "rows": 2,
        "stageWidth": 359,
        "stageHeight": 245,
        "fitted": True,
        "scrolls": False,
    }
    assert matrix["5@1459x662"] == {
        "columns": 3,
        "rows": 2,
        "stageWidth": 475,
        "stageHeight": 245,
        "fitted": True,
        "scrolls": False,
    }
    assert matrix["5@666x662"] == {
        "columns": 2,
        "rows": 3,
        "stageWidth": 325,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }


def test_no_1440_breakpoint_cliff_and_no_five_to_six_column_reflow(
    harness_result: dict[str, Any],
) -> None:
    matrix = harness_result["matrix"]
    assert matrix["5@1439x662"]["columns"] == 3
    assert matrix["5@1440x662"]["columns"] == 3
    assert matrix["6@1110x662"]["columns"] == 3
    assert matrix["5@1110x662"]["columns"] == 3
    assert matrix["6@1110x662"]["rows"] == 2


def test_eight_twelve_twenty_camera_matrix_fits_or_scrolls(
    harness_result: dict[str, Any],
) -> None:
    matrix = harness_result["matrix"]
    assert matrix["8@1459x662"] == {
        "columns": 4,
        "rows": 2,
        "stageWidth": 352,
        "stageHeight": 245,
        "fitted": True,
        "scrolls": False,
    }
    assert matrix["8@1110x662"]["scrolls"] is True
    assert matrix["8@1110x662"]["columns"] == 3
    assert matrix["12@914x562"] == {
        "columns": 3,
        "rows": 4,
        "stageWidth": 294,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }
    assert matrix["12@1459x662"]["columns"] == 4
    assert matrix["12@1459x662"]["scrolls"] is True
    assert matrix["20@1110x662"]["rows"] == 7
    assert matrix["20@666x662"]["rows"] == 10


def test_locked_density_columns_and_force_scroll_fallback(
    harness_result: dict[str, Any],
) -> None:
    matrix = harness_result["matrix"]
    assert matrix["5@1110x900:locked=2"] == {
        "columns": 2,
        "rows": 3,
        "stageWidth": 547,
        "stageHeight": 211,
        "fitted": True,
        "scrolls": False,
    }
    assert matrix["5@1110x662:locked=4"] == {
        "columns": 4,
        "rows": 2,
        "stageWidth": 265,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }
    assert matrix["5@1110x662:forceScroll"] == {
        "columns": 3,
        "rows": 2,
        "stageWidth": 359,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }
    # AC7 below the mobile breakpoint: a locked 2-column density with no
    # height to fill resolves to the documented 158px scrolling rows.
    assert matrix["5@358x500:locked=2:forceScroll"] == {
        "columns": 2,
        "rows": 3,
        "stageWidth": 171,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }
    assert matrix["5@0x0"] == {
        "columns": 1,
        "rows": 5,
        "stageWidth": 0,
        "stageHeight": 158,
        "fitted": False,
        "scrolls": True,
    }


# --- Stylesheet contract -----------------------------------------------------


def test_auto_fit_css_fills_the_stage_and_contains_media() -> None:
    css = _css()

    container = _rule(css, ".live-grid-container")
    assert "grid-template-rows: repeat(var(--grid-rows" in container
    assert "height: 100%" in container

    auto = _rule(css, ".live-grid-container.density-auto")
    assert "repeat(var(--grid-cols" in auto
    assert "minmax(200px, 1fr)" not in auto

    video = _rule(css, ".tile-video")
    assert "object-fit: contain" in video
    assert "position: absolute" in video

    overlay = _rule(css, ".tile-overlay")
    assert "background-size: contain" in overlay
    assert "background-repeat: no-repeat" in overlay


def test_mobile_contract_is_one_column_below_960() -> None:
    css = _css()

    mobile = "\n".join(_media_blocks(css, "max-width: 959px"))
    assert ".live-grid-container.density-auto {" in mobile
    assert "grid-template-columns: 1fr;" in mobile
    assert ".live-grid-container.density-auto .tile-stage {" in mobile
    assert "aspect-ratio: 16 / 9;" in mobile

    for block in _media_blocks(css, "max-width: 640px"):
        assert ".live-grid-container.density-auto" not in block, block

    for block in _media_blocks(css, "min-width: 1440px"):
        assert ".live-grid-container.density-auto" not in block, block


def test_live_grid_fits_from_the_section_box_without_rerendering() -> None:
    source = LIVE_GRID_JS.read_text(encoding="utf-8")

    assert 'from "../utils/grid-fit.js"' in source
    assert "ResizeObserver" in source
    assert "computeGridFit(" in source
    assert "gridFit" in source
    assert "--grid-cols" in source

    geometry = _fn_body(source, "_applyGridGeometry")
    assert "innerHTML" not in geometry

    assert source.index("this.container.parentElement") < source.index("new ResizeObserver")


def test_explicit_density_below_960_falls_back_to_scrolling_rows() -> None:
    """AC7: only Auto-Fit short-circuits to the mobile one-column layout.

    Locked densities must still be resolved by the fit policy (forced to the
    158px scrolling rows) so their tile stages never collapse to zero height.
    """
    source = LIVE_GRID_JS.read_text(encoding="utf-8")
    geometry = _fn_body(source, "_applyGridGeometry")

    assert "GRID_DENSITY_COLUMNS[this.density]" in geometry
    assert "belowMobile && locked === null" in geometry
    assert "forceScroll: belowMobile && locked !== null" in geometry
    assert 'dataset.gridFit = "single"' in geometry
