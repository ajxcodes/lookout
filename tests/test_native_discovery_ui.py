"""Headless UI coverage for the shared native discovery/adoption component."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
_JS_DIR = _STATIC / "js"


def _run_harness(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the native discovery DOM test")
    harness = Path(__file__).parent / "js" / "native_discovery_dom_check.mjs"
    proc = subprocess.run(
        [node, str(harness), str(_JS_DIR)],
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


def test_native_discovery_panel_lists_devices_and_adopts_selected(tmp_path: Path) -> None:
    """TR-17: the panel renders discovered devices and posts the selected ids."""
    rendered = _run_harness(tmp_path)

    assert rendered["catalog"][0]["name"] == "Front Door"
    assert rendered["catalog"][0]["status"] == "Online"
    assert rendered["adoptBody"] == {
        "provider": "ring",
        "device_ids": ["ring-dev-1"],
        "enabled": True,
    }
    assert "Native ingestion enabled" in rendered["adoptStatus"]


def test_native_discovery_panel_reports_restart_required(tmp_path: Path) -> None:
    """TR-18: a restart-required adoption shows the explicit instruction."""
    rendered = _run_harness(tmp_path)

    assert "Restart Lookout to activate native ingestion" in rendered["restartStatus"]


def test_merge_adopted_cameras_is_idempotent_and_keeps_legacy(tmp_path: Path) -> None:
    """TR-19: the draft merge upserts by native identity and keeps legacy cameras."""
    rendered = _run_harness(tmp_path)

    assert [camera["id"] for camera in rendered["mergedOnce"]] == ["front-porch", "front-door"]
    assert rendered["mergedTwice"] == rendered["mergedOnce"]


def test_both_surfaces_mount_the_shared_native_discovery_panel() -> None:
    """TR-20: both surfaces mount the shared panel exactly once."""
    setup_wizard = (_JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    settings_modal = (_JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")
    setup_html = (_STATIC / "setup.html").read_text(encoding="utf-8")
    index_html = (_STATIC / "index.html").read_text(encoding="utf-8")

    assert "NativeDiscoveryPanel" in setup_wizard
    assert "NativeDiscoveryPanel" in settings_modal
    assert setup_html.count('id="native-discovery-panel"') == 1
    assert index_html.count('id="native-discovery-panel"') == 1
