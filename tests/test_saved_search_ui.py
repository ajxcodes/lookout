"""UI and source-contract tests for saved event searches (#292)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
APP = JS_DIR / "app.js"
CSS = STATIC / "css/viewer.css"
EVENT_SEARCH = JS_DIR / "components/event-search.js"
HARNESS = ROOT / "tests" / "js" / "saved_search_dom_check.mjs"


def _slice(source: str, start: str, end: str) -> str:
    return source[source.index(start) : source.index(end)]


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
        for index in range(brace, len(css)):
            if css[index] == "{":
                depth += 1
            elif css[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        blocks.append(css[brace + 1 : end])
        pos = end + 1
    return blocks


def test_saved_search_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(HARNESS), str(JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS: saved search DOM harness" in result.stdout


def test_viewer_wiring_restores_active_search_before_first_event_fetch() -> None:
    app = APP.read_text(encoding="utf-8")

    assert 'from "./components/saved-searches.js"' in app
    assert "this.savedSearchesBar = new SavedSearchesBar({" in app
    assert "getCurrentFilters: () => this._currentSavedSearchFilters()," in app

    start = _block(app, "  async start() {")
    assert start.index("this._restoreSavedSearchBeforeEvents()") < start.index(
        "this.fetchCameras()"
    )
    assert start.index("this.fetchCameras()") < start.index("this.fetchEvents()")
    assert "this._finalizePendingSavedSearch()" in start

    restore = _block(app, "  async _restoreSavedSearchBeforeEvents() {")
    assert "await this.savedSearchesBar.load()" in restore
    assert "getActiveSavedSearchId()" in restore
    assert "parseSavedSearchQuery" in app
    assert "hasSavedSearchParams" in app

    select = _block(app, "  _onSavedSearchSelected(search) {")
    assert "setActiveSavedSearchId(search.id)" in select
    assert "this.applySavedSearch(search)" in select

    manual = _block(app, "  _markManualFilters() {")
    assert "this.savedSearchesBar.clearActive()" in manual
    assert "setActiveSavedSearchId(null)" in manual

    apply = _block(app, "  applySavedSearch(search) {")
    assert apply.count("this.fetchEvents()") == 1
    assert "this.connectSse()" in apply
    assert apply.index("this.connectSse()") < apply.index("this.fetchEvents()")
    assert "eventSearchFiltersFromSaved" in apply
    assert "sanitizeSavedSearchCameras" in apply

    assert "applyFilters(filters, { emit = false } = {})" in EVENT_SEARCH.read_text(
        encoding="utf-8"
    )


def test_phone_block_gives_saved_search_44px_targets_and_wrapping() -> None:
    css = CSS.read_text(encoding="utf-8")
    phone = "\n".join(_media_blocks(css, "max-width: 640px"))

    controls = re.search(r"(?m)^\s*\.saved-search-controls\s*\{([^{}]*)\}", phone)
    assert controls is not None, "the phone block must style the saved-search controls"
    assert "flex-wrap: wrap" in controls.group(1)

    select = re.search(r"(?m)^\s*\.saved-search-select\s*\{([^{}]*)\}", phone)
    assert select is not None
    assert "min-height: 44px" in select.group(1)

    buttons = re.search(
        r"(?m)^\s*\.saved-search-save,\s*\.saved-search-manage\s*\{([^{}]*)\}", phone
    )
    assert buttons is not None
    assert "min-height: 44px" in buttons.group(1)

    fields = re.search(
        r"(?m)^\s*\.saved-search-name,\s*\.saved-search-share-url\s*\{([^{}]*)\}", phone
    )
    assert fields is not None
    assert "min-height: 44px" in fields.group(1)


def test_saved_search_css_is_token_only_and_keyboard_visible() -> None:
    css = CSS.read_text(encoding="utf-8")
    assert ".saved-search-select:focus-visible" in css
    assert ".saved-search-bar .btn:focus-visible" in css
    assert "outline: 2px solid var(--accent-primary)" in css
    assert ".saved-search-modal[hidden]" in css
    assert ".saved-search-error[hidden]" in css
    assert ".saved-search-share-row[hidden]" in css
