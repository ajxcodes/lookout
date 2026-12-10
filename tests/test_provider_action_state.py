"""TR-1…TR-4: state-aware provider card actions and generic provider names."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).parents[1]
STATIC = REPO_ROOT / "src/lookout/adapters/web/static"
JS_DIR = STATIC / "js"
PROVIDERS = REPO_ROOT / "src" / "lookout" / "providers"
HARNESS = REPO_ROOT / "tests" / "js" / "provider_state_actions_dom_check.mjs"

CONNECTED_ACTIONS = ["Test", "Adopt Stream", "Rotate credentials", "Log out"]
DISCONNECTED_STATUSES = [
    "2fa_required",
    "logged_out",
    "disconnected",
    "error",
    "unknown",
    "missing",
]


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the provider action DOM test")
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


def test_disconnected_card_shows_only_connect(tmp_path: Path) -> None:
    """TR-1 (AC2): a disconnected account renders exactly one Connect action."""
    rendered = _run_harness(tmp_path)
    disconnected = rendered["disconnected"]

    assert disconnected["buttons"] == ["Connect"]
    assert disconnected["outsideMenu"] == ["Connect"]
    assert disconnected["menuButtons"] == []
    assert disconnected["hasMenu"] is False
    assert disconnected["hasConnectButton"] is True
    assert disconnected["buttonIds"] == ["btn-auth-wyze"]


def test_connected_card_shows_test_and_adopt_with_menu(tmp_path: Path) -> None:
    """TR-2 (AC1): Test/Adopt stay primary; Rotate/Log out live in More."""
    rendered = _run_harness(tmp_path)
    connected = rendered["connected"]

    assert connected["buttons"] == CONNECTED_ACTIONS
    assert connected["outsideMenu"] == ["Test", "Adopt Stream"]
    assert connected["menuButtons"] == ["Rotate credentials", "Log out"]
    assert connected["hasMenu"] is True
    assert connected["buttonIds"] == [
        "btn-test-wyze",
        "btn-adopt-wyze",
        "btn-rotate-wyze",
        "btn-logout-wyze",
    ]


def test_statuses_map_to_the_same_plan(tmp_path: Path) -> None:
    """TR-3 (AC1/AC2): connected statuses share a plan; the rest map to Connect."""
    rendered = _run_harness(tmp_path)
    plans = rendered["plans"]

    for status in ("authenticated", "pre_authenticated", "connected"):
        plan = plans[status]
        assert plan["connected"] is True
        assert plan["isConnectedHelper"] is True
        assert plan["primaryLabel"] == "Test"
        assert plan["primaryAction"] == "test"
        assert plan["secondaryLabel"] == "Adopt Stream"
        assert plan["menuLabels"] == ["Rotate credentials", "Log out"]

    for status in DISCONNECTED_STATUSES:
        plan = plans[status]
        assert plan["connected"] is False
        assert plan["isConnectedHelper"] is False
        assert plan["primaryLabel"] == "Connect"
        assert plan["primaryAction"] == "connect"
        assert plan["secondaryLabel"] is None
        assert plan["menuLabels"] == []


def test_provider_names_are_generic() -> None:
    """TR-4 (AC3): manifests expose generic names and drop device-shaped literals."""
    wyze = json.loads((PROVIDERS / "wyze" / "manifest.json").read_text(encoding="utf-8"))
    ring = json.loads((PROVIDERS / "ring" / "manifest.json").read_text(encoding="utf-8"))

    assert wyze["display_name"] == "Wyze"
    assert wyze["default_camera_name"] == "Wyze Camera"
    assert ring["display_name"] == "Ring"
    assert ring["default_camera_name"] == "Ring Camera"

    roots = [PROVIDERS, STATIC]
    legacy = ("Wyze Cam Bridge", "Ring Video Doorbell")
    hits = [
        str(path)
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".json", ".js", ".html", ".css"}
        and any(phrase in path.read_text(encoding="utf-8", errors="ignore") for phrase in legacy)
    ]
    assert hits == []
