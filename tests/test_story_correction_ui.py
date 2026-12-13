"""Story-correction UI contracts (#290): labels, live status, phone targets, vocab."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lookout.domain.story import STORY_ACTION_KEYS

ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/lookout/adapters/web/static"


def _source(relative: str) -> str:
    return (STATIC / relative).read_text(encoding="utf-8")


def _media_blocks(css: str, condition: str) -> list[str]:
    blocks: list[str] = []
    marker = f"@media ({condition})"
    position = 0
    while True:
        index = css.find(marker, position)
        if index == -1:
            break
        brace = css.find("{", index)
        depth = 0
        end = brace
        for cursor in range(brace, len(css)):
            if css[cursor] == "{":
                depth += 1
            elif css[cursor] == "}":
                depth -= 1
                if depth == 0:
                    end = cursor
                    break
        blocks.append(css[brace + 1 : end])
        position = end + 1
    return blocks


def test_story_correction_markup_is_labelled_and_live() -> None:
    index = _source("index.html")
    player = _source("js/components/event-player.js")
    story = _source("js/components/story.js")
    timeline = _source("js/components/timeline.js")

    assert 'id="player-story-correction-form"' in index
    assert 'id="player-story-correction-status"' in index
    assert 'role="status"' in index
    assert 'aria-live="polite"' in index
    assert 'class="player-story-correction-fieldset"' in index
    assert '<legend class="player-story-correction-legend">' in index
    for control in (
        "player-story-expected-action",
        "player-story-offset",
        "player-story-note",
        "player-story-reviewer",
    ):
        assert f'for="{control}"' in index, control
        assert f'id="{control}"' in index, control
    assert 'id="player-story-corrections-list"' in index
    for action in STORY_ACTION_KEYS:
        assert f'<option value="{action}">{action}</option>' in index, action
    assert 'id="corrected-only-toggle"' in index
    assert 'id="story-corrections-list"' in index
    assert 'id="story-corrections-summary"' in index

    assert "_populateCorrectionActions" in player
    assert "CORRECTION_ACTIONS" in player
    assert "reportMissedAction" in player
    assert "markActionFalse" in player
    assert "undoStoryCorrection" in player
    assert "player-story-false" in story
    assert "player-story-undo" in story
    assert "ai-story-correction-badge" in story
    assert "event-story-badge" in timeline


def test_correction_requests_use_api_key_aware_fetch() -> None:
    player = _source("js/components/event-player.js")
    settings = _source("js/components/settings-modal.js")

    # The correction endpoints are optional-API-key guarded, so every browser
    # call must go through apiFetch (which attaches the key and retries once).
    assert "apiFetch(" in player
    assert "fetch(resolveUrl(`/api/story-corrections" not in player
    assert "apiFetch(`/api/story-corrections/summary" in settings
    assert "apiFetch(`/api/story-corrections?" in settings
    assert "fetch(resolveUrl(`/api/story-corrections" not in settings


def test_story_correction_dom_harness_executes() -> None:
    node = shutil.which("node")
    if node is None:  # pragma: no cover - node is part of the project toolchain
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "tests/js/story_correction_dom_check.mjs", "src/lookout/adapters/web/static/js"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PASS:" in completed.stdout


def test_correction_controls_meet_phone_touch_targets() -> None:
    css = _source("css/components.css")
    phone = _media_blocks(css, "max-width: 640px")

    touch_block = next(
        (block for block in phone if "min-width: 44px" in block and "min-height: 44px" in block),
        None,
    )
    assert touch_block is not None, "missing the 640px correction touch-target block"
    for selector in (
        ".player-story-false",
        ".player-story-undo",
        ".player-story-correction-submit",
        ".story-correction-undo",
    ):
        assert selector in touch_block, selector
    assert "flex-direction: column" in touch_block
    assert ".player-story-correction-fieldset" in touch_block or any(
        "flex-direction: column" in block and ".player-story-correction-fieldset" in block
        for block in phone
    )


def test_action_vocabulary_matches_between_python_and_javascript() -> None:
    source = _source("js/utils/story-corrections.js")
    block = re.search(r"export const CORRECTION_ACTIONS\s*=\s*\[(.*?)\];", source, re.S)
    assert block is not None
    javascript_actions = tuple(re.findall(r'"([a-z_]+)"', block.group(1)))
    assert javascript_actions == STORY_ACTION_KEYS
