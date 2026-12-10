"""TR-8…TR-11: the Live Grid auto-fits the section and contains all media.

The camera list and snapshot routes are stubbed so the layout tests do not
depend on a real media server; every other asset is served by the real app.
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from PIL import Image
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

STAGE_FLOOR_WIDTH = 279
STAGE_FLOOR_HEIGHT = 157


def _cameras(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"grid-cam-{index}",
            "name": f"Grid Cam {index}",
            "location": "Test",
            "enabled": True,
            "camera_type": "generic",
            "provider_badge": "generic",
            "stream_mode": "live_rtc",
            "ptz_enabled": False,
        }
        for index in range(1, count + 1)
    ]


def _snapshot_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1200, 800), (30, 60, 90)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _install_routes(page: Page, cameras: list[dict[str, Any]], jpeg: bytes) -> None:
    payload = json.dumps({"cameras": cameras}).encode("utf-8")

    def fulfill_cameras(route: Any) -> None:
        route.fulfill(status=200, content_type="application/json", body=payload)

    def fulfill_snapshot(route: Any) -> None:
        route.fulfill(status=200, content_type="image/jpeg", body=jpeg)

    page.route("**/api/cameras", fulfill_cameras)
    page.route("**/api/cameras/*/snapshot*", fulfill_snapshot)


def _load_grid(page: Page, base_url: str, count: int, width: int, height: int) -> dict[str, Any]:
    page.unroute_all()
    _install_routes(page, _cameras(count), _snapshot_jpeg())
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function("() => !!window.lookoutApp", timeout=30000)
    page.wait_for_selector(".camera-grid-tile", timeout=30000)
    page.wait_for_function(
        "(expected) => document.querySelectorAll('.camera-grid-tile').length === expected",
        arg=count,
        timeout=15000,
    )
    if page.evaluate("() => window.lookoutApp.viewMode") != "grid":
        page.locator("#view-grid-btn").click()
    page.wait_for_timeout(400)
    return _probe(page)


def _probe(page: Page) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const section = document.getElementById('live-grid-section');
            const grid = document.getElementById('live-grid-container');
            const tiles = [...grid.querySelectorAll('.camera-grid-tile')];
            const stages = [...grid.querySelectorAll('.tile-stage')]
                .map(el => el.getBoundingClientRect());
            const videos = [...grid.querySelectorAll('.tile-video')];
            const overlays = [...grid.querySelectorAll('.tile-overlay')];
            return {
                tiles: tiles.length,
                fit: grid.dataset.gridFit,
                cols: getComputedStyle(grid).gridTemplateColumns.split(' ').length,
                sectionScrolls: section.scrollHeight > section.clientHeight + 1,
                pageScrolls: document.documentElement.scrollHeight > window.innerHeight + 1,
                overflowX: document.documentElement.scrollWidth -
                    document.documentElement.clientWidth,
                tileHeights: tiles.map(t => +t.getBoundingClientRect().height.toFixed(1)),
                stageW: +Math.min(...stages.map(r => r.width)).toFixed(1),
                stageH: +Math.min(...stages.map(r => r.height)).toFixed(1),
                stageAspect: +Math.max(...stages.map(r => r.width / r.height)).toFixed(2),
                videoFit: [...new Set(videos.map(v => getComputedStyle(v).objectFit))],
                overlaySize: [...new Set(overlays.map(o => getComputedStyle(o).backgroundSize))],
                overlayRepeat: [...new Set(overlays.map(
                    o => getComputedStyle(o).backgroundRepeat
                ))],
            };
        }"""
    )


def test_five_cameras_fit_without_scroll_on_desktop(page: Page, standalone_base_url: str) -> None:
    for width, height in ((1273, 800), (1472, 900), (1920, 900)):
        metrics = _load_grid(page, standalone_base_url, 5, width, height)
        assert metrics["tiles"] == 5, (width, height, metrics)
        assert metrics["fit"] == "fit", (width, height, metrics)
        assert metrics["cols"] == 3, (width, height, metrics)
        assert metrics["sectionScrolls"] is False, (width, height, metrics)
        assert metrics["pageScrolls"] is False, (width, height, metrics)
        assert metrics["stageW"] >= STAGE_FLOOR_WIDTH, (width, height, metrics)
        assert metrics["stageH"] >= STAGE_FLOOR_HEIGHT, (width, height, metrics)

    metrics = _load_grid(page, standalone_base_url, 5, 1024, 900)
    assert metrics["fit"] == "scroll", metrics
    assert metrics["cols"] == 2, metrics
    assert metrics["sectionScrolls"] is True, metrics
    assert metrics["pageScrolls"] is False, metrics
    assert metrics["stageW"] >= STAGE_FLOOR_WIDTH, metrics
    assert metrics["stageH"] >= STAGE_FLOOR_HEIGHT, metrics


def test_grid_geometry_is_independent_of_media_intrinsic_size(
    page: Page, standalone_base_url: str
) -> None:
    _load_grid(page, standalone_base_url, 5, 1472, 900)
    before = page.evaluate(
        """() => [...document.querySelectorAll('.tile-stage')]
            .slice(0, 2).map(s => +s.getBoundingClientRect().height.toFixed(1))"""
    )

    attached = page.evaluate(
        """() => {
            const tiles = [...document.querySelectorAll('.camera-grid-tile')];
            const sources = [[900, 600], [1600, 900]];
            tiles.slice(0, 2).forEach((tile, index) => {
                tile.dataset.state = 'live';
                const video = tile.querySelector('.tile-video');
                video.hidden = false;
                const canvas = document.createElement('canvas');
                canvas.width = sources[index][0];
                canvas.height = sources[index][1];
                canvas.getContext('2d').fillRect(0, 0, canvas.width, canvas.height);
                video.srcObject = canvas.captureStream(5);
                video.play().catch(() => {});
            });
            return tiles.slice(0, 2)
                .map(t => getComputedStyle(t.querySelector('.tile-video')).display);
        }"""
    )
    assert attached == ["block", "block"], attached

    page.wait_for_timeout(700)
    after = page.evaluate(
        """() => [...document.querySelectorAll('.tile-stage')]
            .slice(0, 2).map(s => +s.getBoundingClientRect().height.toFixed(1))"""
    )
    assert abs(after[0] - after[1]) <= 1, (before, after)
    assert abs(after[0] - before[0]) <= 2 and abs(after[1] - before[1]) <= 2, (before, after)


@pytest.mark.parametrize("count", [5, 8, 12, 20])
def test_media_is_contained_and_the_matrix_is_uniform(
    page: Page, standalone_base_url: str, count: int
) -> None:
    for width, height in ((1024, 900), (1273, 800), (1472, 900), (1920, 900)):
        metrics = _load_grid(page, standalone_base_url, count, width, height)
        label = (count, width, height, metrics)
        assert metrics["tiles"] == count, label
        assert metrics["fit"] in ("fit", "scroll"), label
        assert metrics["videoFit"] == ["contain"], label
        assert metrics["overlaySize"] == ["contain"], label
        assert metrics["overlayRepeat"] == ["no-repeat"], label
        assert max(metrics["tileHeights"]) - min(metrics["tileHeights"]) <= 1, label
        assert metrics["stageW"] >= STAGE_FLOOR_WIDTH, label
        assert metrics["stageH"] >= STAGE_FLOOR_HEIGHT, label
        assert metrics["overflowX"] == 0, label
        if metrics["fit"] == "fit":
            assert metrics["stageAspect"] <= 2.45, label


def test_adding_a_sixth_camera_does_not_reflow_columns(
    page: Page, standalone_base_url: str
) -> None:
    for width, height in ((1273, 800), (1472, 900), (1920, 900)):
        five = _load_grid(page, standalone_base_url, 5, width, height)
        six = _load_grid(page, standalone_base_url, 6, width, height)
        label = (width, height, five, six)
        assert five["fit"] == "fit" and six["fit"] == "fit", label
        assert five["cols"] == 3 and six["cols"] == 3, label


@pytest.mark.parametrize(("width", "height"), [(390, 844), (820, 1180)])
def test_explicit_two_column_density_keeps_a_visible_stage_below_960(
    page: Page, standalone_base_url: str, width: int, height: int
) -> None:
    """AC7: an explicit density below 960 must never collapse the tile stages.

    Before the fix the sub-960 branch dropped `--grid-rows` for every density,
    so 2-Col tiles fell back to content-sized rows and their stages measured
    0–5.5px. An explicit choice now keeps its two columns and uses the
    documented 158px scrolling rows when the section cannot height-fill.
    """
    _load_grid(page, standalone_base_url, 5, width, height)
    page.select_option("#grid-density-select", "2-col")
    page.wait_for_timeout(400)
    metrics = _probe(page)
    klass = page.evaluate("() => document.getElementById('live-grid-container').className")
    label = (width, height, klass, metrics)
    assert "density-2-col" in klass, label
    assert metrics["tiles"] == 5, label
    assert metrics["cols"] == 2, label
    assert metrics["fit"] in ("fit", "scroll"), label
    # The documented 158px stage floor: the defect produced 0–5.5px stages,
    # so anything below the floor is a regression even in scroll mode.
    assert metrics["stageH"] >= STAGE_FLOOR_HEIGHT, label
    assert metrics["overflowX"] == 0, label
