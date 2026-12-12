"""TR-1…TR-5: Settings surfaces the running Lookout version from /api/health."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
INDEX = STATIC / "index.html"
VIEWER_CSS = STATIC / "css" / "viewer.css"
SETTINGS_MODAL = JS_DIR / "components" / "settings-modal.js"
PACKAGE_JSON = REPO_ROOT / "package.json"
HARNESS = REPO_ROOT / "tests" / "js" / "settings_version_dom_check.mjs"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the settings version DOM test")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("DOM_RESULT="):
            return json.loads(line[len("DOM_RESULT=") :])
    raise AssertionError(f"DOM harness produced no result: {proc.stdout} {proc.stderr}")


def test_settings_header_version_renders_from_health_payload(tmp_path: Path) -> None:
    """TR-1 (AC1): the header and Hardware row render the API version."""
    rendered = _run_harness(tmp_path)
    known = rendered["known"]

    assert known["label"] == "Version 9.9.9"
    assert known["value"] == "9.9.9"
    assert known["labelState"] == "known"
    assert known["valueState"] == "known"
    assert known["fetchCalls"] == ["api/health"]


def test_settings_version_reads_unhealthy_health_payload(tmp_path: Path) -> None:
    """TR-2 (AC1): a 503 health body still carries and renders the version."""
    rendered = _run_harness(tmp_path)
    unhealthy = rendered["unhealthy"]

    assert unhealthy["label"] == "Version 9.9.9"
    assert unhealthy["value"] == "9.9.9"
    assert unhealthy["labelState"] == "known"
    assert unhealthy["valueState"] == "known"


def test_settings_version_falls_back_when_health_unavailable(tmp_path: Path) -> None:
    """TR-3 (AC3): a rejecting health fetch degrades to unknown without throwing."""
    rendered = _run_harness(tmp_path)
    unavailable = rendered["unavailable"]

    assert unavailable["label"] == "Version unknown"
    assert unavailable["value"] == "unknown"
    assert unavailable["labelState"] == "unknown"
    assert unavailable["valueState"] == "unknown"
    assert unavailable["fetchCalls"] == ["api/health"]


def test_settings_version_falls_back_when_payload_omits_version(tmp_path: Path) -> None:
    """TR-4 (AC3): an omitted or non-string version degrades to unknown."""
    rendered = _run_harness(tmp_path)

    for scenario in ("omitted", "nonstring"):
        result = rendered[scenario]
        assert result["label"] == "Version unknown", scenario
        assert result["value"] == "unknown", scenario
        assert result["labelState"] == "unknown", scenario
        assert result["valueState"] == "unknown", scenario


def test_settings_version_markup_and_css_bind_both_surfaces() -> None:
    """TR-5 (AC1/AC2): markup, CSS, and open() wiring bind both surfaces; no literal."""
    html = INDEX.read_text(encoding="utf-8")
    src = SETTINGS_MODAL.read_text(encoding="utf-8")
    css = VIEWER_CSS.read_text(encoding="utf-8")

    assert 'id="settings-version"' in html
    assert 'id="settings-version-value"' in html

    open_body = re.search(r"async open\(\)\s*\{([\s\S]*?)\n  \}", src)
    assert open_body is not None
    assert "void this.loadVersion();" in open_body.group(1)

    version_rule = re.search(r"(?m)^\.settings-version\s*\{([^}]*)\}", css)
    assert version_rule is not None
    assert "text-overflow: ellipsis" in version_rule.group(1)

    package_version = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["version"]
    assert package_version not in src
