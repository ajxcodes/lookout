"""Static contract suite for the unified player surface (#284, TR-1 to TR-6).

One media element, one control bar, one recorded entry point, one mode
boundary, one keyboard map, and deep-link helpers are pinned at source level
and through the headless PlayerController harness.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
CSS = STATIC / "css" / "viewer.css"
APP = JS_DIR / "app.js"
CONTROLLER = JS_DIR / "components" / "player-controller.js"
ZOOM = JS_DIR / "components" / "zoom-controller.js"
RECORDINGS = JS_DIR / "components" / "recordings-browser.js"
HARNESS = ROOT / "tests" / "js" / "player_controller_check.mjs"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _opening_tag(html: str, element_id: str) -> str:
    needle = f'id="{element_id}"'
    assert needle in html, f"missing id={element_id}"
    start = html.rindex("<", 0, html.index(needle))
    end = html.index(">", html.index(needle))
    return html[start : end + 1]


def _method_body(source: str, signature: str) -> str:
    start = source.index(signature)
    paren = source.index("(", start)
    depth = 0
    for index in range(paren, len(source)):
        if source[index] == "(":
            depth += 1
        elif source[index] == ")":
            depth -= 1
            if depth == 0:
                break
    brace = source.index("{", index)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace : index + 1]
    raise AssertionError(f"unterminated method {signature}")


def test_player_controller_contract_harness() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the player controller harness")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    assert "keyboard map" in proc.stdout
    assert "no Tab handling" in proc.stdout


def test_index_has_exactly_one_video_element_and_one_control_bar() -> None:
    html = _source(INDEX)

    assert html.count("<video ") == 1
    assert 'id="event-video"' in html
    assert 'id="live-video"' not in html
    video_tag = _opening_tag(html, "event-video")
    assert "controls" not in video_tag, video_tag
    assert html.count('id="player-controls"') == 1


def test_recorded_controls_are_absent_in_live_and_vice_versa() -> None:
    css = _source(CSS)
    html = _source(INDEX)

    boundary = re.search(
        r'#video-container\[data-mode="event"\] \[data-player-scope="live"\],\s*'
        r'#video-container\[data-mode="live"\] \[data-player-scope="event"\]\s*\{([^}]*)\}',
        css,
    )
    assert boundary is not None, "missing the two-way data-player-scope CSS rule"
    assert "display: none !important" in boundary.group(1)

    for element_id in (
        "live-status-badge",
        "live-duration-badge",
        "capture-snapshot-btn",
        "capture-record-btn",
        "snapshot-overlay",
    ):
        assert 'data-player-scope="live"' in _opening_tag(html, element_id), element_id

    for element_id in (
        "video-playback-controls",
        "video-download-wrap",
        "snapshot-playback-controls",
        "player-scrub",
        "player-story-btn",
    ):
        assert 'data-player-scope="event"' in _opening_tag(html, element_id), element_id


def test_seek_group_hides_and_matches_controller_resolution() -> None:
    css = _source(CSS)
    html = _source(INDEX)
    controller = _source(CONTROLLER)

    hidden_rule = re.search(r"\.player-scrub\[hidden\]\s*\{([^}]*)\}", css)
    assert hidden_rule is not None, "missing the .player-scrub[hidden] visibility rule"
    assert "display: none" in hidden_rule.group(1)

    resolution = re.search(r"export const SEEK_RESOLUTION = (\d+);", controller)
    assert resolution is not None, "missing the exported SEEK_RESOLUTION constant"
    seek = _opening_tag(html, "player-seek")
    max_attr = re.search(r'max="(\d+)"', seek)
    assert max_attr is not None, seek
    assert max_attr.group(1) == resolution.group(1), "the slider max drifted from SEEK_RESOLUTION"


def test_event_and_segment_share_one_recorded_entry_point() -> None:
    app = _source(APP)
    zoom = _source(ZOOM)

    assert app.count("async _openRecordedPlayback(") == 1
    assert "_openRecordedPlayback(" in _method_body(app, "async playEvent(")
    assert "_openRecordedPlayback(" in _method_body(app, "\n  playRecordingSegment(")
    assert 'getElementById("live-video")' not in app
    assert 'getElementById("live-video")' not in zoom


def test_player_never_traps_focus() -> None:
    controller = _source(CONTROLLER)
    html = _source(INDEX)

    assert '"Tab"' not in controller
    assert "'Tab'" not in controller

    surface = _opening_tag(html, "video-surface")
    assert 'tabindex="0"' in surface
    video = _opening_tag(html, "event-video")
    assert "tabindex" not in video

    surface_start = html.index('id="video-surface"')
    controls_start = html.index('class="focus-control-overlay"')
    inside_surface = html[surface_start:controls_start]
    assert inside_surface.count('tabindex="0"') == 1
    assert not re.search(r'tabindex="[1-9]\d*"', inside_surface)
    story = _opening_tag(html, "player-story-panel")
    assert 'tabindex="-1"' in story


def test_deep_link_and_recordings_helpers_are_wired() -> None:
    app = _source(APP)
    recordings = _source(RECORDINGS)

    assert "openRecordingDeepLink(" in app
    assert 'urlParams.get("segment")' in app
    assert "_syncPlaybackLocation(" in app
    assert "async openDay(" in recordings
    assert "selectSegmentByPath(" in recordings
