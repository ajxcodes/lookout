"""Deterministic proof of the live tile / focus player state machine (#196).

The node harness renders the real `LiveGrid` and `LivePlayer` modules against a
dependency-free DOM shim, fake `RTCPeerConnection`/`WebSocket` transports and a
controllable scheduler. Every scenario here is a slice of the single
`RESULT=` JSON line the harness prints.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[1]
JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
HARNESS = ROOT / "tests/js/live_tile_state_machine_check.mjs"
GRID = JS_DIR / "components/live-grid.js"
PLAYER = JS_DIR / "components/live-player.js"
HEALTH = JS_DIR / "utils/live-health.js"

_STYLE_DISPLAY = re.compile(r"\.style\.display\s*=")

STATES = ("connecting", "live", "snapshotFallback", "unavailable")


def _fn_body(src: str, name: str) -> str:
    match = re.search(rf"(?m)^  {re.escape(name)}\([^)]*\)\s*\{{", src)
    assert match is not None, f"missing method {name}"
    brace = match.end() - 1
    depth = 0
    for index in range(brace, len(src)):
        if src[index] == "{":
            depth += 1
        elif src[index] == "}":
            depth -= 1
            if depth == 0:
                return src[brace : index + 1]
    raise AssertionError(f"unterminated function {name}")


@pytest.fixture(scope="module")
def harness_result() -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the live tile state machine harness")
    proc = subprocess.run(
        [node, str(HARNESS), str(JS_DIR)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT="):
            return json.loads(line[len("RESULT=") :])
    raise AssertionError(f"harness produced no RESULT line: {proc.stdout} {proc.stderr}")


def test_state_machine_reducer_transitions_and_retry_budget(
    harness_result: dict[str, Any],
) -> None:
    reducer = harness_result["reducer"]
    assert reducer["initialState"] == "connecting"
    assert reducer["afterLive"] == "live"
    assert reducer["firstFailure"] == "snapshotFallback"
    assert reducer["exhausted"] == "unavailable"
    assert reducer["retryDelayAfterFirst"] == 2500
    assert reducer["retryDelayWhenExhausted"] is None
    assert reducer["staleMarkLiveRejected"] is True


def test_grid_tile_never_hides_both_surfaces(harness_result: dict[str, Any]) -> None:
    table = harness_result["table"]
    assert set(table) == set(STATES)
    for state, row in table.items():
        assert row["videoHidden"] != row["overlayHidden"], state
        assert not (row["videoHidden"] and row["overlayHidden"]), state


def test_badge_text_tracks_tile_state(harness_result: dict[str, Any]) -> None:
    expected = {
        "connecting": "Connecting",
        "live": "Live",
        "snapshotFallback": "Snapshot",
        "unavailable": "Offline",
    }
    table = harness_result["table"]
    for state, label in expected.items():
        row = table[state]
        assert row["badge"] == label, state
        assert row["badgeState"] == state, state
        assert row["state"] == state, state
        expected_unavailable = "false" if state in {"connecting", "live"} else "true"
        assert row["dataLiveUnavailable"] == expected_unavailable, state


def test_ws_close_with_flowing_frames_keeps_tile_live(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["wsClose"]
    assert row["stateAfterFrames"] == "live"
    assert row["state"] == "live"
    assert row["videoHidden"] is False
    assert row["overlayHidden"] is True
    assert row["reason"] == ""
    assert row["dataLiveUnavailable"] == "false"


def test_transient_disconnect_keeps_tile_live_while_frames_flow(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["disconnect"]
    assert row["graceArmed"] is True
    assert row["state"] == "live"
    assert row["overlayHidden"] is True
    assert row["graceTimersPending"] == 0


def test_fallback_tears_down_media_and_peer_connections(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["teardown"]
    assert row["srcObjectCleared"] is True
    assert row["paused"] is True
    assert row["stoppedTracks"] == 1
    assert row["closedPeerConnections"] == 1
    assert row["closedWebSockets"] == 1
    assert row["liveTransportCount"] <= 1


def test_stale_attempt_cannot_hide_a_newer_live_tile(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["stale"]
    assert row["state"] == "live"
    assert row["videoHidden"] is False
    assert row["overlayHidden"] is True


def test_retries_are_bounded_and_retry_control_recovers(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["retry"]
    assert row["state"] == "unavailable"
    assert row["retryHidden"] is False
    assert row["retryLabel"] == "↻ Retry live"
    assert row["scheduledRetries"] is None
    assert row["afterClick"]["state"] == "connecting"
    assert row["afterClick"]["attempts"] == 1


def test_no_playable_video_falls_back_with_explicit_status(
    harness_result: dict[str, Any],
) -> None:
    row = harness_result["noFrames"]
    assert row["state"] == "snapshotFallback"
    assert row["reason"] == "no playable video within 8s"
    assert "Live unavailable — showing snapshot." in row["statusText"]
    assert row["retryHidden"] is False


def test_focus_player_shares_the_state_machine(harness_result: dict[str, Any]) -> None:
    row = harness_result["focus"]
    assert row["isLiveBeforeFrames"] is False
    assert row["badgeAfterFrames"] == "Live"
    assert row["wsCloseBeforeGraceIsLive"] is True
    assert row["bothHiddenAfterMp4Fallback"] is False
    assert row["closedPeerConnections"] == 1


def test_stale_focus_attempt_cannot_hide_a_newer_live_player(
    harness_result: dict[str, Any],
) -> None:
    """Focus analogue of TR-7: attempt 1's 15 s signalling timer is epoch-bound.

    Attempt 1 closes before the answer, the grace window falls back and the
    bounded retry brings attempt 2 live. Firing attempt 1's captured signalling
    callback afterwards must leave the player live and its track attached.
    """
    row = harness_result["focusStale"]
    assert row["staleTimerCaptured"] is True
    assert row["stateBeforeStale"] == "live"
    assert row["state"] == "live"
    assert row["isLive"] is True
    assert row["videoDisplay"] == "block"
    assert row["overlayDisplay"] == "none"
    assert row["trackStopped"] is False


def test_single_surface_writer_source_invariant() -> None:
    grid = GRID.read_text(encoding="utf-8")
    applier = _fn_body(grid, "_applyTileState")
    assert grid.count("record.video.hidden = ") == 1
    assert grid.count("record.overlay.hidden = ") == 1
    assert applier.count("record.video.hidden = ") == 1
    assert applier.count("record.overlay.hidden = ") == 1
    assert _STYLE_DISPLAY.findall(grid) == []

    player = PLAYER.read_text(encoding="utf-8")
    focus_applier = _fn_body(player, "_applyFocusState")
    assert len(_STYLE_DISPLAY.findall(player)) == 4
    assert "this.video.style.display" in focus_applier
    assert "this.overlay.style.display" in focus_applier


def test_reconnect_grace_is_shared_by_both_views() -> None:
    health = HEALTH.read_text(encoding="utf-8")
    assert "export const LIVE_RECONNECT_GRACE_MS = 4000;" in health
    assert "export const LIVE_STABLE_RESET_MS = 10000;" in health

    grid = GRID.read_text(encoding="utf-8")
    player = PLAYER.read_text(encoding="utf-8")
    assert "LIVE_RECONNECT_GRACE_MS" in grid
    assert "LIVE_RECONNECT_GRACE_MS" in player
    assert "ws.onclose" in player
    assert "startRingLive" not in grid
