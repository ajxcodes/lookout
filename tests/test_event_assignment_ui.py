"""Event Player review panel and notification deep-link UI contracts (#344)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from test_presentation_boundary import scan_inline_layout, token_violations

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


# TR-16
def test_event_player_review_panel_markup_and_quick_actions() -> None:
    html = _source("index.html")

    assert 'id="event-identify-btn"' in html
    assert 'id="event-false-positive-btn"' in html
    assert "Identify / Assign Entity" in html
    assert "Mark False Positive" in html
    identify_tag = html.split('id="event-identify-btn"', 1)[1].split(">", 1)[0]
    false_positive_tag = html.split('id="event-false-positive-btn"', 1)[1].split(">", 1)[0]
    assert 'type="button"' in identify_tag
    assert 'type="button"' in false_positive_tag
    assert 'aria-label="Identify / Assign Entity"' in identify_tag
    assert 'aria-label="Mark False Positive"' in false_positive_tag
    assert "hidden" in identify_tag
    assert "hidden" in false_positive_tag
    assert 'id="event-review-actions"' in html
    assert 'data-player-scope="event"' in html

    assert 'id="event-review-panel"' in html
    panel = html.split('id="event-review-panel"', 1)[1].split(">", 1)[0]
    assert 'role="region"' in panel
    assert 'aria-labelledby="event-review-title"' in panel
    assert 'tabindex="-1"' in panel
    assert "hidden" in panel
    assert 'id="event-review-title"' in html
    assert 'id="event-review-close"' in html

    assert 'id="event-assign-form"' in html
    for control in (
        "event-assign-entity",
        "event-assign-bbox",
        "event-assign-kind",
        "event-assign-reviewer",
        "event-assign-note",
    ):
        assert f'for="{control}"' in html, control
        assert f'id="{control}"' in html, control
    for kind in ("auto", "day", "night", "ir"):
        assert f'<option value="{kind}">{kind}</option>' in html, kind
    assert 'id="event-assign-submit"' in html
    assert ">Assign Entity<" in html

    assert 'id="event-false-positive-form"' in html
    assert 'for="event-false-positive-reason"' in html
    assert 'id="event-false-positive-reason"' in html
    assert 'for="event-false-positive-reviewer"' in html
    assert 'id="event-false-positive-reviewer"' in html
    assert 'id="event-false-positive-submit"' in html

    for status in ("event-assign-status", "event-false-positive-status"):
        assert f'id="{status}"' in html, status
    assert 'id="event-assign-status"' in html
    assert 'id="event-false-positive-status"' in html
    assert html.count('role="status"') >= 2
    assert html.count('aria-live="polite"') >= 2


# TR-17
def test_event_player_wires_assignment_and_false_positive_endpoints() -> None:
    player = _source("js/components/event-player.js")

    assert "event-assignment.js" in player
    assert "apiFetch" in player
    assert "this.fetchImpl" in player
    assert "/assign-entity" in player
    assert "/mark-false-positive" in player
    assert "openReviewPanel" in player
    assert "submitEntityAssignment" in player
    assert "markFalsePositive" in player
    assert "_applyEventUpdate" in player
    assert "readErrorDetail" in player
    assert "onEventUpdated" in player
    assert "onEventUpdated(this.currentEvent)" in player
    assert "/api/entities" in player
    # Presentation guard stays frozen: no new inline `.style.display` writes.
    assert scan_inline_layout(player).get("display") == 17


# TR-18
def test_deep_link_query_param_opens_review_panel() -> None:
    app = _source("js/app.js")

    assert "deepLinkWantsReview" in app
    assert "deepLinkWantsReview(search)" in app
    assert "wantsReview" in app
    assert "openReview = false" in app
    assert "openReview: wantsReview" in app
    assert app.count("openReview: wantsReview") == 2
    assert 'this.eventPlayer.openReviewPanel({ focus: "entity" })' in app
    assert app.index("this.eventPlayer.loadEvent(item)") < app.index(
        'this.eventPlayer.openReviewPanel({ focus: "entity" })'
    )
    assert "async playEvent(" in app
    assert "async _openRecordedPlayback(" in app
    assert app.count("async _openRecordedPlayback(") == 1

    node = shutil.which("node")
    if node is None:  # pragma: no cover - node is part of the project toolchain
        pytest.skip("node is not installed")
    script = (
        "import { deepLinkWantsReview } from "
        '"./src/lookout/adapters/web/static/js/utils/event-assignment.js";'
        'console.log(deepLinkWantsReview("?camera_id=cam&event_id=evt&review=1"));'
        'console.log(deepLinkWantsReview("?event_id=evt"));'
    )
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    assert lines == ["true", "false"], completed.stdout


# TR-19
def test_event_assignment_dom_harness_executes() -> None:
    node = shutil.which("node")
    if node is None:  # pragma: no cover - node is part of the project toolchain
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "tests/js/event_assignment_dom_check.mjs", "src/lookout/adapters/web/static/js"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PASS:" in completed.stdout


# TR-20
def test_event_assignment_controls_meet_phone_touch_targets() -> None:
    css = _source("css/components.css")
    phone = _media_blocks(css, "max-width: 640px")
    touch_block = next(
        (
            block
            for block in phone
            if "min-width: 44px" in block
            and "min-height: 44px" in block
            and ".event-review-action" in block
            and ".event-review-panel" in block
        ),
        None,
    )
    assert touch_block is not None, "missing the 640px event review touch-target block"
    for selector in (
        ".event-review-panel",
        ".event-review-action",
        ".event-review-close",
        ".event-review-submit",
    ):
        assert selector in touch_block, selector
    assert token_violations("components.css") == []
