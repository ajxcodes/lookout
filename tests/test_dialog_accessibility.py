"""TR-4…TR-9: dialog accessibility, keyboard navigation and reduced motion.

The source contracts run alongside the headless DOM harness so the markup, the
shared dialog module and the real viewer modules are verified together.
"""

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
APP = JS_DIR / "app.js"
MODAL = JS_DIR / "components" / "settings-modal.js"
GRID = JS_DIR / "components" / "live-grid.js"
SWITCHER = JS_DIR / "components" / "switcher.js"
CAMERAS_MENU = JS_DIR / "components" / "cameras-menu.js"
HARNESS = REPO_ROOT / "tests" / "js" / "dialog_a11y_dom_check.mjs"

DIALOGS = (
    ("settings-modal", "settings-modal-title"),
    ("camera-settings-modal", "camera-settings-modal-title"),
    ("add-camera-modal", "add-camera-modal-title"),
)

_DISPLAY_ASSIGNMENT = re.compile(r"\.style\.display\s*=(?!=)")


def _tag(html: str, anchor: str) -> str:
    start = html.index(anchor)
    return html[start : html.index(">", start)]


def _block(source: str, marker: str) -> str:
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[brace : index + 1]
    raise AssertionError(f"unterminated block: {marker}")


def test_headless_dialog_harness_passes(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the dialog accessibility harness")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS: dialog accessibility DOM harness" in proc.stdout


def test_dialogs_have_names_hidden_state_and_labelled_close_buttons() -> None:
    html = INDEX.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")

    for dialog_id, title_id in DIALOGS:
        assert f'id="{title_id}"' in html, dialog_id
        tag = _tag(html, f'id="{dialog_id}"')
        assert f'aria-labelledby="{title_id}"' in tag, dialog_id
        assert "hidden" in tag and "inert" in tag, dialog_id

    for close_id in (
        "modal-close-btn",
        "camera-settings-modal-close",
        "add-camera-modal-close",
    ):
        close_tag = _tag(html, f'id="{close_id}"')
        match = re.search(r'aria-label="([^"]+)"', close_tag)
        assert match is not None, close_id
        assert match.group(1).strip(), close_id

    assert ".modal-backdrop[hidden]" in css


def test_settings_modal_uses_shared_dialog_primitives_without_changing_pinned_literals() -> None:
    src = MODAL.read_text(encoding="utf-8")

    assert (
        'import { dialogFocusableElements, trapTabKey } from "../utils/dialog-controller.js";'
        in src
    )

    focusable = _block(src, "  _getFocusableElements() {")
    assert "dialogFocusableElements(this.modal)" in focusable

    trap = _block(src, "  _trapFocus(event) {")
    assert re.search(r"const first = focusables\[0\]", trap)
    assert re.search(r"const last = focusables\[focusables\.length - 1\]", trap)
    assert "event.shiftKey" in trap
    assert "trapTabKey(event, this.modal" in trap

    open_body = _block(src, "  async open() {")
    assert 'this.modal.classList.add("open")' in open_body
    assert "this.modal.hidden = false" in open_body
    assert "this.modal.inert = false" in open_body
    assert "_focusFirst()" in open_body
    assert open_body.index("_focusFirst()") > open_body.index('classList.add("open")')

    close_body = _block(src, "  close() {")
    assert "this._lastFocused" in close_body
    assert "isConnected" in close_body
    assert ".focus()" in close_body
    assert "this.modal.hidden = true" in close_body
    assert "this.modal.inert = true" in close_body

    assert len(_DISPLAY_ASSIGNMENT.findall(src)) == 15


def test_camera_and_add_dialogs_use_the_shared_controller() -> None:
    app = APP.read_text(encoding="utf-8")

    assert "this.cameraSettingsDialog = new DialogController({" in app
    assert "dialog: this.cameraSettingsModal," in app
    assert "initialFocus: this.csCamName," in app
    assert "this.addCameraDialog = new DialogController({" in app
    assert "dialog: this.addCameraModal," in app
    assert "initialFocus: this.addCamName," in app

    open_camera = _block(app, "  openCameraSettings(cam) {")
    assert 'this.cameraSettingsModal.style.display = "flex"' in open_camera
    assert 'this.cameraSettingsModal.classList.add("open")' in open_camera
    assert "this.cameraSettingsDialog.open()" in open_camera
    assert open_camera.index('classList.add("open")') < open_camera.index(
        "this.cameraSettingsDialog.open()"
    )

    close_camera = _block(app, "  closeCameraSettings() {")
    assert "this.cameraSettingsDialog.close()" in close_camera

    open_add = _block(app, "  openAddCameraModal() {")
    assert 'this.addCameraModal.style.display = "flex"' in open_add
    assert 'this.addCameraModal.classList.add("open")' in open_add
    assert "this.addCameraDialog.open()" in open_add
    assert "this.addCamName.focus()" not in open_add
    assert open_add.index('classList.add("open")') < open_add.index("this.addCameraDialog.open()")

    close_add = _block(app, "  closeAddCameraModal() {")
    assert "this.addCameraDialog.close()" in close_add

    assert len(_DISPLAY_ASSIGNMENT.findall(app)) == 46


def test_separator_hardware_label_and_pause_name_are_truthful() -> None:
    html = INDEX.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")

    handle = _tag(html, 'id="events-resize-handle"')
    assert 'role="separator"' in handle
    assert 'aria-valuemin="280"' in handle
    assert 'aria-valuemax="900"' in handle
    assert re.search(r'aria-valuenow="\d+"', handle)
    assert 'aria-valuetext="' in handle

    width = _block(app, "const setPanelWidth = (px) =>")
    assert "clampPanelWidth(px)" in width
    assert "aria-valuenow" in width
    assert "aria-valuetext" in width
    assert width.index("--events-panel-width") < width.index("aria-valuenow")

    assert 'for="setting-hardware-profile"' in html
    assert 'aria-label="Pause Live"' in html
    assert 'paused ? "Resume Live" : "Pause Live"' in app
    assert 'btn.dataset.icon = paused ? "▶" : "⏸";' in app


def test_grid_tile_enter_opens_and_space_still_pauses() -> None:
    grid = GRID.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")

    assert 'event.key === "Enter"' in grid
    assert "event.target !== tile" in grid
    assert "event.preventDefault()" in grid
    assert "this.onFocusCamera(cam)" in grid

    label = re.search(r'tile\.setAttribute\("aria-label", `([^`]*)`\)', grid)
    assert label is not None
    assert "Enter" in label.group(1) and "Space" in label.group(1)

    space = _block(app, "  _handleSpaceKey(event) {")
    assert 'event.code !== "Space"' in space
    assert "tile.dataset.cameraId" in space
    assert "toggleCameraPaused" in space
    assert "togglePlayerPaused" in space


def test_media_badges_keep_their_text_in_the_accessibility_tree() -> None:
    timeline = (JS_DIR / "components" / "timeline.js").read_text(encoding="utf-8")
    player = (JS_DIR / "components" / "event-player.js").read_text(encoding="utf-8")

    assert (
        '<span class="media-badge media-badge-snapshot">'
        '<span aria-hidden="true">📸</span> Snapshot</span>'
    ) in timeline
    assert (
        '<span class="media-badge media-badge-video">'
        '<span aria-hidden="true">▶</span> ${clipSeconds}s</span>'
    ) in timeline
    assert (
        '<span class="snapshot-badge"><span aria-hidden="true">📸</span> Snapshot</span>'
    ) in player

    # A bare role-less span cannot carry an accessible name, so an aria-label
    # there would silently drop the badge text from the accessibility tree.
    for source in (timeline, player):
        assert 'aria-label="Snapshot"' not in source
    assert 'aria-label="${clipSeconds}s clip"' not in timeline


def test_reduced_motion_and_decorative_glyphs_are_marked() -> None:
    css = CSS.read_text(encoding="utf-8")
    html = INDEX.read_text(encoding="utf-8")
    grid = GRID.read_text(encoding="utf-8")

    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "animation-duration" in css
    assert "transition-duration" in css
    assert "scroll-behavior: auto" in css

    assert '<span aria-hidden="true">' in html
    assert "Pause Live</button>" in html
    assert grid.count('setAttribute("aria-hidden", "true")') >= 2
    assert 'setAttribute("aria-hidden", "true")' in SWITCHER.read_text(encoding="utf-8")
    assert 'setAttribute("aria-hidden", "true")' in CAMERAS_MENU.read_text(encoding="utf-8")
