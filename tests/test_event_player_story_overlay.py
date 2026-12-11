"""Player story overlay contracts (#238, TR-4 to TR-7).

The player owns a Story disclosure whose timeline is synchronized from
``video.currentTime``; the stored media is never touched. These tests pin the
markup/ARIA contract, the wiring between the card and the player, the
story-less hide path, and the no-re-encode guarantee.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"


def _source(relative: str) -> str:
    return (STATIC / relative).read_text(encoding="utf-8")


def test_story_playback_dom_harness() -> None:
    node = shutil.which("node")
    if node is None:  # pragma: no cover - node is part of the project toolchain
        pytest.skip("node is not installed")
    result = subprocess.run(
        [
            node,
            "tests/js/event_player_story_dom_check.mjs",
            "src/lookout/adapters/web/static/js",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


def test_player_story_markup_is_an_accessible_disclosure() -> None:
    index_html = _source("index.html")

    assert 'id="player-story-panel"' in index_html
    assert 'aria-controls="player-story-panel"' in index_html
    assert 'id="player-story-btn"' in index_html
    assert 'aria-expanded="false"' in index_html
    assert 'role="region"' in index_html
    assert 'aria-labelledby="player-story-title"' in index_html
    assert 'id="player-story-title"' in index_html
    assert 'id="player-story-summary"' in index_html
    assert 'id="player-story-timeline"' in index_html
    assert 'aria-label="Story timeline"' in index_html
    assert 'id="player-story-empty"' in index_html
    assert 'id="player-story-status"' in index_html
    assert 'aria-live="polite"' in index_html
    assert 'id="player-story-close"' in index_html
    assert 'class="btn btn-sm player-story-toggle"' in index_html

    # The toggle and panel start closed so a story-less event shows nothing.
    assert 'id="player-story-btn"' in index_html
    toggle = index_html.split('id="player-story-btn"', 1)[1].split(">", 1)[0]
    assert "hidden" in toggle
    panel = index_html.split('id="player-story-panel"', 1)[1].split(">", 1)[0]
    assert "hidden" in panel


def test_event_player_owns_story_playback() -> None:
    player_source = _source("js/components/event-player.js")

    assert "renderStory" in player_source
    assert "setStoryOpen" in player_source
    assert "updateStoryPlayback" in player_source
    assert "_syncStoryPlayback" in player_source
    assert "storyFromEvent" in player_source
    assert "storyPlaybackModel" in player_source
    assert "renderStoryPlaybackInto" in player_source
    assert "syncStoryPlayback" in player_source
    assert '"timeupdate"' in player_source
    assert '"seeked"' in player_source
    assert '"Escape"' in player_source
    assert "aria-expanded" in player_source

    # Story-less events hide the toggle and close/clear the panel.
    assert "if (!story)" in player_source
    assert "this.storyButton.hidden = true" in player_source
    assert "this.storyPanel.hidden = !next" in player_source

    # The card link opens the panel and focuses it.
    app_source = _source("js/app.js")
    assert "onPlayStory" in app_source
    assert "openStory = false" in app_source
    assert "this.eventPlayer.setStoryOpen(true, { focus: true })" in app_source


def test_event_card_links_story_to_player() -> None:
    timeline_source = _source("js/components/timeline.js")

    assert ".event-story-play" in timeline_source
    assert "onPlayStory" in timeline_source
    assert "event-story-body" in timeline_source
    assert "data-story-play" in timeline_source


def test_story_overlay_does_not_burn_media() -> None:
    player_source = _source("js/components/event-player.js")
    story_source = _source("js/components/story.js")

    for source in (player_source, story_source):
        assert "captureStream" not in source
        assert "MediaRecorder" not in source
        assert "drawImage" not in source


def test_player_story_classes_are_styled() -> None:
    components = _source("css/components.css")

    for class_name in (
        "player-story-panel",
        "player-story-header",
        "player-story-title",
        "player-story-close",
        "player-story-summary",
        "player-story-timeline",
        "player-story-row",
        "player-story-row-active",
        "player-story-empty",
        "player-story-toggle",
        "event-story-play",
        "event-story-body",
    ):
        assert f".{class_name}" in components, class_name
    assert ".player-story-panel[hidden]" in components
    assert ".player-story-empty[hidden]" in components
    assert ".player-story-toggle[hidden]" in components
