"""TR-16: viewer assets keep Ingress-safe URL resolution."""

import re
from pathlib import Path

STATIC = Path("src/lookout/adapters/web/static")
JS_DIR = STATIC / "js"

# A request helper called with a quoted root-relative path bypasses the URL
# layer and resolves against the browser origin instead of the injected
# <base href> ingress prefix.
_RAW_REQUEST = re.compile(r"(?:fetch|EventSource|WebSocket)\(\s*[`\"']/")
CHANGED_ASSETS = (
    STATIC / "index.html",
    STATIC / "css/tokens.css",
    STATIC / "css/primitives.css",
    STATIC / "css/components.css",
    STATIC / "css/viewer.css",
    STATIC / "setup.html",
    STATIC / "css/setup.css",
    STATIC / "js/app.js",
    STATIC / "js/components/native-discovery.js",
    STATIC / "js/components/provider-auth-card.js",
    STATIC / "js/utils/emoji.js",
    STATIC / "js/utils/camera-settings.js",
    STATIC / "js/components/settings-modal.js",
    STATIC / "js/components/scrubber.js",
    STATIC / "js/components/cameras-menu.js",
    STATIC / "js/components/switcher.js",
)


def test_viewer_keeps_ingress_safe_url_resolution() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    app = (STATIC / "js/app.js").read_text(encoding="utf-8")

    assert '<base href="/">' in html
    assert "resolveUrl(" in app
    assert 'resolveUrl("/api/events/stream")' in app

    for path in CHANGED_ASSETS:
        src = path.read_text(encoding="utf-8")
        assert "https://lookout.home.ajx.codes" not in src, str(path)
        # A hard-coded ingress path would appear as a quoted path literal;
        # example placeholder URLs in settings text are not API calls.
        assert '"/api/hassio_ingress/' not in src, str(path)


def _raw_request_calls(text: str) -> list[int]:
    """Return the 1-based line numbers of raw leading-slash request calls."""
    return [text[: match.start()].count("\n") + 1 for match in _RAW_REQUEST.finditer(text)]


def _raw_request_offenders() -> list[str]:
    """Return ``<path relative to js dir>:<line>`` for every raw request call."""
    offenders: list[str] = []
    for path in sorted(JS_DIR.rglob("*.js")):
        text = path.read_text(encoding="utf-8")
        for line in _raw_request_calls(text):
            offenders.append(f"{path.relative_to(JS_DIR).as_posix()}:{line}")
    return offenders


def test_no_raw_absolute_fetch_outside_url_layer() -> None:
    """Every API request path is produced by the resolveUrl()/apiFetch() layer."""
    assert len(_raw_request_calls('fetch("/api/cameras")')) == 1
    assert _raw_request_calls('fetch(resolveUrl("/api/cameras"))') == []
    assert _raw_request_offenders() == []
