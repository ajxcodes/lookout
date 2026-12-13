"""TR-10…TR-14: multi-camera sync harnesses, markup, reuse, and stylesheet."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
CSS = STATIC / "css" / "viewer.css"
REVIEW = JS_DIR / "components" / "multi-camera-review.js"
SYNC = JS_DIR / "utils" / "multi-camera-sync.js"
SYNC_HARNESS = REPO_ROOT / "tests" / "js" / "multi_camera_sync_check.mjs"
REVIEW_HARNESS = REPO_ROOT / "tests" / "js" / "multi_camera_review_check.mjs"

MULTI_CAMERA_CLASSES = (
    "multi-camera-box",
    "multi-camera-body",
    "multi-camera-setup",
    "multi-camera-picker",
    "multi-camera-option",
    "multi-camera-setup-row",
    "multi-camera-setup-status",
    "multi-camera-review",
    "multi-camera-toolbar",
    "multi-camera-clock",
    "multi-camera-scrub",
    "multi-camera-scrub-track",
    "multi-camera-scrub-playhead",
    "multi-camera-lanes",
    "multi-camera-lane",
    "multi-camera-lane-name",
    "multi-camera-lane-track",
    "multi-camera-lane-segment",
    "multi-camera-lane-status",
    "multi-camera-tabs",
    "multi-camera-tab",
    "multi-camera-panes",
    "multi-camera-pane",
    "multi-camera-pane-header",
    "multi-camera-pane-name",
    "multi-camera-pane-status",
    "multi-camera-stage",
    "multi-camera-status",
    "multi-camera-pane-meta",
    "multi-camera-pane-clock",
    "multi-camera-pane-offset",
    "multi-camera-offset",
)


def _run(harness: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the multi-camera harnesses")
    return subprocess.run(
        [node, str(harness), str(JS_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )


def _tag(html: str, anchor: str) -> str:
    start = html.index(anchor)
    return html[start : html.index(">", start)]


def test_sync_model_harness_passes() -> None:
    proc = _run(SYNC_HARNESS)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    for phrase in (
        "resolvePaneCamera",
        "planSync",
        "sourceAtTime",
        "paneCameraTime",
        "sharedRange",
        "laneModel",
        "reviewLayout",
    ):
        assert phrase in proc.stdout, phrase


def test_review_dom_harness_passes() -> None:
    proc = _run(REVIEW_HARNESS)
    assert proc.returncode == 0, proc.stderr
    assert "PASS:" in proc.stdout
    for phrase in (
        "three panes",
        "muted",
        "gap pane",
        "offset",
        "unmuted",
        "phone",
        "close",
    ):
        assert phrase in proc.stdout, phrase


def test_index_keeps_one_video_element_and_adds_the_review_dialog() -> None:
    html = INDEX.read_text(encoding="utf-8")
    assert html.count("<video ") == 1
    assert 'id="event-video"' in html

    dialog = _tag(html, 'id="multi-camera-modal"')
    assert 'role="dialog"' in dialog
    assert 'aria-modal="true"' in dialog
    assert 'aria-labelledby="multi-camera-modal-title"' in dialog
    assert "hidden" in dialog and "inert" in dialog

    scrub = _tag(html, 'id="multi-camera-scrub"')
    assert 'role="slider"' in scrub
    assert "aria-valuetext=" in scrub
    assert re.search(r'aria-label="[^"]+"', scrub)

    for control_id in (
        "multi-camera-at",
        "multi-camera-start",
        "multi-camera-play",
        "multi-camera-audio",
        "multi-camera-close",
    ):
        assert f'id="{control_id}"' in html, control_id


def test_review_reuses_the_unified_player_and_never_writes_layout_styles() -> None:
    review = REVIEW.read_text(encoding="utf-8")
    sync = SYNC.read_text(encoding="utf-8")

    assert 'from "./player-controller.js"' in review
    assert "PlayerController" in review
    assert "SEEK_KEY_STEP_SECONDS" in review
    assert "resolveUrl" in review and 'from "../utils/url.js"' in review
    assert "formatClockTime" in review and 'from "../utils/timezone.js"' in review
    assert 'setMode("event")' in review
    assert 'document.createElement("video")' in review

    assert "coverageBuckets" in sync and 'from "./coverage.js"' in sync
    assert "uncoveredRanges" in sync and 'from "./recordings.js"' in sync

    for source in (review, sync):
        assert ".style.display" not in source
        assert ".style.width" not in source
        assert ".style.left" not in source


def test_review_layout_and_state_copy_are_defined_in_css() -> None:
    css = CSS.read_text(encoding="utf-8")

    declared = set(re.findall(r"\.(multi-camera-[A-Za-z0-9-]+)", css))
    assert declared == set(MULTI_CAMERA_CLASSES)

    for count in ("2", "3", "4"):
        assert f'[data-count="{count}"]' in css, count
    assert "[data-recorded]" in css
    assert "left: var(--sync-playhead" in css
    assert re.search(
        r"@media \(max-width: 959px\) \{.*?"
        r"\.multi-camera-pane:not\(\.is-active\)\s*\{[^}]*display:\s*none",
        css,
        re.S,
    )
    assert re.search(
        r"@media \(min-width: 960px\) \{.*?\.multi-camera-tabs\s*\{[^}]*display:\s*none",
        css,
        re.S,
    )
    assert ".multi-camera-review[hidden]" in css
    assert ".multi-camera-setup[hidden]" in css
