"""Pass 2 story API and viewer presentation contract."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lookout.adapters.web.serialization import serialize_event
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/lookout/adapters/web/static"

STORY = {
    "version": 1,
    "summary": "A person entered and approached the porch.",
    "timeline": [
        {
            "at": "2026-01-01T12:00:00+00:00",
            "action": "enters",
            "entity": "person",
            "zone_id": "porch",
            "confidence": 0.9,
        }
    ],
    "tracks": [],
    "window": {
        "start": "2026-01-01T11:59:55+00:00",
        "end": "2026-01-01T12:00:05+00:00",
        "duration_seconds": 10.0,
    },
    "backend": "onnx",
    "frames_analyzed": 10,
    "scene_id": "cam1:1000",
}

PASS2 = {
    "version": 1,
    "analyzed": True,
    "skip_reason": None,
    "frames": 10,
    "changed": True,
    "digest": "abc123",
    "notified_digest": "abc123",
}


def _event(metadata: dict[str, Any]) -> CameraEvent:
    return CameraEvent(
        id="evt-story",
        camera_id="cam1",
        timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.MEDIUM,
        summary="Motion detected",
        metadata=metadata,
    )


def test_story_is_exposed_by_the_events_api() -> None:
    event = _event({"story": STORY, "pass2": PASS2, "scene_id": "cam1:1000"})
    payload = serialize_event(event)
    assert payload["story"] == STORY
    assert payload["pass2"] == PASS2
    assert payload["scene_id"] == "cam1:1000"
    assert payload["corrected"] is False

    skipped = serialize_event(_event({"pass2": {"analyzed": False}}))
    assert skipped["story"] is None


def test_story_markup_and_classes_exist() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    player = (STATIC / "js/components/event-player.js").read_text(encoding="utf-8")
    timeline = (STATIC / "js/components/timeline.js").read_text(encoding="utf-8")
    components = (STATIC / "css/components.css").read_text(encoding="utf-8")

    assert 'id="ai-story-block"' in index
    assert "renderStoryInto" in player
    assert "event-story" in timeline
    for class_name in (
        "ai-story-block",
        "ai-story-summary",
        "ai-story-timeline",
        "ai-story-row",
        "ai-story-empty",
        "event-story",
        "event-story-summary",
        "event-story-list",
        "event-story-row",
    ):
        assert f".{class_name}" in components, class_name


def test_pass2_story_dom_harness_executes() -> None:
    node = shutil.which("node")
    if node is None:  # pragma: no cover - node is part of the project toolchain
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "tests/js/pass2_story_dom_check.mjs", "src/lookout/adapters/web/static/js"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PASS:" in completed.stdout
