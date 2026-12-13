"""Story-correction API contracts (#290): false, missed, undo, filters, no rewrite."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _story() -> dict[str, Any]:
    return {
        "version": 1,
        "summary": "A person entered and left.",
        "timeline": [
            {
                "at": (START + timedelta(seconds=1)).isoformat(),
                "action": "enters",
                "entity": "person",
                "zone_id": "porch",
                "confidence": 0.9,
                "track_id": "trk-1",
                "related_track_id": None,
            },
            {
                "at": (START + timedelta(seconds=4)).isoformat(),
                "action": "leaves",
                "entity": "person",
                "zone_id": None,
                "confidence": 0.8,
                "track_id": "trk-1",
                "related_track_id": None,
            },
        ],
        "tracks": [{"track_id": "trk-1", "entity": "person", "label": "person"}],
        "window": {
            "start": START.isoformat(),
            "end": (START + timedelta(seconds=10)).isoformat(),
            "duration_seconds": 10.0,
        },
        "backend": "onnx",
        "frames_analyzed": 10,
    }


def _event(
    event_id: str = "evt-1",
    camera_id: str = "cam-1",
    *,
    story: dict[str, Any] | None = None,
) -> CameraEvent:
    metadata: dict[str, Any] = {}
    if story is not None:
        metadata["story"] = story
    return CameraEvent(
        id=event_id,
        camera_id=camera_id,
        timestamp=START,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Person at the porch",
        metadata=metadata,
    )


def _repo() -> InMemoryEventRepository:
    repo = InMemoryEventRepository()
    asyncio.run(repo.save(_event(story=_story())))
    asyncio.run(repo.save(_event("evt-2", "cam-2", story=_story())))
    return repo


def _client(tmp_path) -> tuple[TestClient, InMemoryEventRepository]:
    repo = _repo()
    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=str(tmp_path / "lookout.db"),
        )
    )
    app = create_app(config=config, repository=repo)
    return TestClient(app), repo


def _false_body(index: int = 0, **overrides: Any) -> dict[str, Any]:
    story = _story()
    entry = story["timeline"][index]
    body = {
        "kind": "false",
        "action": entry["action"],
        "at": entry["at"],
        "track_id": entry["track_id"],
        "entity": entry["entity"],
        "action_index": index,
        "note": "model invented this",
        "reviewer": "operator",
    }
    body.update(overrides)
    return body


def test_false_correction_post_returns_overlaid_story_and_record(tmp_path) -> None:
    client, repo = _client(tmp_path)
    with client:
        response = client.post("/api/events/evt-1/story-corrections", json=_false_body())

    assert response.status_code == 200, response.text
    payload = response.json()
    correction = payload["correction"]
    assert correction["kind"] == "false"
    assert correction["event_id"] == "evt-1"
    assert correction["camera_id"] == "cam-1"
    assert correction["action"] == "enters"
    assert correction["track_id"] == "trk-1"
    assert correction["at"] == (START + timedelta(seconds=1)).isoformat()
    assert correction["reviewer"] == "operator"
    assert correction["note"] == "model invented this"
    assert payload["story"]["timeline"][0]["correction"]["kind"] == "false"
    assert [record.id for record in asyncio.run(repo.list_story_corrections(limit=None))] == [
        correction["id"]
    ]


def test_missed_correction_post_records_expected_action_and_no_track(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    body = {
        "kind": "missed",
        "expected_action": "approaches",
        "at": (START + timedelta(seconds=7)).isoformat(),
        "note": "walked up the path",
        "reviewer": "operator",
    }
    with client:
        response = client.post("/api/events/evt-1/story-corrections", json=body)
        outside = client.post(
            "/api/events/evt-1/story-corrections",
            json={**body, "at": (START + timedelta(seconds=40)).isoformat()},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    correction = payload["correction"]
    assert correction["kind"] == "missed"
    assert correction["expected_action"] == "approaches"
    assert correction["action"] == "approaches"
    assert correction["track_id"] == ""
    assert correction["at"] == (START + timedelta(seconds=7)).isoformat()
    synthetic = [row for row in payload["story"]["timeline"] if row["action"] == "approaches"]
    assert len(synthetic) == 1
    assert synthetic[0]["track_id"] == ""
    assert payload["story"]["tracks"] == _story()["tracks"]
    assert outside.status_code == 400


def test_duplicate_false_correction_returns_409(tmp_path) -> None:
    client, repo = _client(tmp_path)
    with client:
        first = client.post("/api/events/evt-1/story-corrections", json=_false_body())
        duplicate = client.post("/api/events/evt-1/story-corrections", json=_false_body())

    assert first.status_code == 200, first.text
    assert duplicate.status_code == 409
    records = asyncio.run(repo.list_story_corrections(limit=None))
    assert len(records) == 1
    assert records[0].id == first.json()["correction"]["id"]


def test_delete_correction_undoes_overlay(tmp_path) -> None:
    client, repo = _client(tmp_path)
    before = json.dumps(asyncio.run(repo.get_by_id("evt-1")).metadata["story"], sort_keys=True)
    with client:
        created = client.post("/api/events/evt-1/story-corrections", json=_false_body())
        correction_id = created.json()["correction"]["id"]
        deleted = client.delete(f"/api/story-corrections/{correction_id}")
        fetched = client.get("/api/events/evt-1")

    assert deleted.status_code == 200, deleted.text
    deleted_payload = deleted.json()
    assert deleted_payload["deleted"] is True
    assert deleted_payload["story"]["timeline"][0].get("correction") is None
    assert "correction" not in fetched.json()["story"]["timeline"][0]
    after = json.dumps(asyncio.run(repo.get_by_id("evt-1")).metadata["story"], sort_keys=True)
    assert after == before


def test_false_after_missed_reorder_marks_the_requested_stored_action(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    with client:
        missed = client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "approaches",
                "at": (START + timedelta(seconds=2.5)).isoformat(),
            },
        )
        assert missed.status_code == 200, missed.text
        projected = client.get("/api/events/evt-1").json()["story"]["timeline"]
        leaves = next(
            row for row in projected if row["action"] == "leaves" and row["track_id"] == "trk-1"
        )
        projected_index = projected.index(leaves)
        assert projected_index == 2  # the missed row sorted in before leaves
        assert leaves["stored_index"] == 1  # the row's true stored position

        # The player sends the projected position, which no longer addresses the
        # same stored entry; the server must fall back to action/at/track.
        marked = client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "false",
                "action": leaves["action"],
                "at": leaves["at"],
                "track_id": leaves["track_id"],
                "entity": leaves["entity"],
                "action_index": projected_index,
            },
        )

    assert marked.status_code == 200, marked.text
    correction = marked.json()["correction"]
    assert correction["action"] == "leaves"
    assert correction["action_index"] == 1
    assert correction["at"] == (START + timedelta(seconds=4)).isoformat()
    marked_rows = marked.json()["story"]["timeline"]
    leaves_row = next(row for row in marked_rows if row["action"] == "leaves")
    assert leaves_row["correction"]["kind"] == "false"


def test_false_after_missed_same_action_marks_the_stored_row(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    with client:
        missed = client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "enters",
                "at": START.isoformat(),
            },
        )
        assert missed.status_code == 200, missed.text
        projected = client.get("/api/events/evt-1").json()["story"]["timeline"]
        assert [row["action"] for row in projected] == ["enters", "enters", "leaves"]
        stored_enters = next(
            row for row in projected if row["action"] == "enters" and row["track_id"] == "trk-1"
        )
        projected_index = projected.index(stored_enters)
        assert projected_index == 1  # the missed enters row sorted first
        assert stored_enters["stored_index"] == 0

        marked = client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "false",
                "action": "enters",
                "at": stored_enters["at"],
                "track_id": stored_enters["track_id"],
                "entity": stored_enters["entity"],
                "action_index": projected_index,
            },
        )

    assert marked.status_code == 200, marked.text
    correction = marked.json()["correction"]
    assert correction["action"] == "enters"
    assert correction["action_index"] == 0
    assert correction["at"] == (START + timedelta(seconds=1)).isoformat()
    rows = marked.json()["story"]["timeline"]
    stored_rows = [row for row in rows if row["action"] == "enters" and row["track_id"] == "trk-1"]
    synthetic_rows = [row for row in rows if row["action"] == "enters" and row["track_id"] == ""]
    assert stored_rows[0]["correction"]["kind"] == "false"
    assert synthetic_rows[0]["correction"]["kind"] == "missed"


def test_false_after_clamp_drop_marks_the_correct_stored_row(tmp_path) -> None:
    client, repo = _client(tmp_path)
    event = repo._events["evt-1"]
    event.metadata["clip_started_at"] = (START + timedelta(seconds=2)).isoformat()
    event.metadata["clip_duration_seconds"] = 10.0
    with client:
        projected = client.get("/api/events/evt-1").json()["story"]["timeline"]
        assert [row["action"] for row in projected] == ["leaves"]
        leaves = projected[0]

        # The post-clamp projection index (0) does not address the stored row
        # (1); the server must fall back to action/at/track.
        marked = client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "false",
                "action": leaves["action"],
                "at": leaves["at"],
                "track_id": leaves["track_id"],
                "entity": leaves["entity"],
                "action_index": 0,
            },
        )

    assert marked.status_code == 200, marked.text
    correction = marked.json()["correction"]
    assert correction["action"] == "leaves"
    assert correction["action_index"] == 1
    assert correction["at"] == (START + timedelta(seconds=4)).isoformat()
    rows = marked.json()["story"]["timeline"]
    assert [row["action"] for row in rows] == ["leaves"]
    assert rows[0]["correction"]["kind"] == "false"


def test_correction_endpoints_honor_optional_api_key(tmp_path) -> None:
    client, repo = _client(tmp_path)
    client.app.state.api_key = "secret"
    headers = {"X-API-Key": "secret"}
    with client:
        unauthorized_create = client.post("/api/events/evt-1/story-corrections", json=_false_body())
        created = client.post(
            "/api/events/evt-1/story-corrections", json=_false_body(), headers=headers
        )
        unauthorized_read = client.get("/api/story-corrections")
        read = client.get("/api/story-corrections", headers=headers)
        correction_id = created.json()["correction"]["id"]
        unauthorized_undo = client.delete(f"/api/story-corrections/{correction_id}")
        undone = client.delete(f"/api/story-corrections/{correction_id}", headers=headers)

    assert unauthorized_create.status_code == 401
    assert created.status_code == 200, created.text
    assert unauthorized_read.status_code == 401
    assert read.status_code == 200
    assert [row["id"] for row in read.json()["corrections"]] == [correction_id]
    assert unauthorized_undo.status_code == 401
    assert undone.status_code == 200, undone.text
    assert asyncio.run(repo.list_story_corrections(limit=None)) == []


def test_correction_list_filters_by_camera_action_kind_and_event(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    with client:
        client.post("/api/events/evt-1/story-corrections", json=_false_body())
        client.post(
            "/api/events/evt-2/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "approaches",
                "at": (START + timedelta(seconds=7)).isoformat(),
                "reviewer": "operator",
            },
        )
        all_rows = client.get("/api/story-corrections").json()
        camera_rows = client.get("/api/story-corrections?camera_id=cam-2").json()
        action_rows = client.get("/api/story-corrections?action=enters").json()
        kind_rows = client.get("/api/story-corrections?kind=missed").json()
        event_rows = client.get("/api/story-corrections?event_id=evt-1").json()
        paged = client.get("/api/story-corrections?limit=1&offset=1").json()

    assert all_rows["total"] == 2
    assert [row["camera_id"] for row in camera_rows["corrections"]] == ["cam-2"]
    assert [row["action"] for row in action_rows["corrections"]] == ["enters"]
    assert [row["kind"] for row in kind_rows["corrections"]] == ["missed"]
    assert [row["event_id"] for row in event_rows["corrections"]] == ["evt-1"]
    assert paged["total"] == 2
    assert len(paged["corrections"]) == 1


def test_summary_counts_are_per_camera_and_action(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    with client:
        client.post("/api/events/evt-1/story-corrections", json=_false_body())
        client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "approaches",
                "at": (START + timedelta(seconds=7)).isoformat(),
            },
        )
        client.post(
            "/api/events/evt-2/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "approaches",
                "at": (START + timedelta(seconds=7)).isoformat(),
            },
        )
        summary = client.get("/api/story-corrections/summary").json()
        camera_summary = client.get("/api/story-corrections/summary?camera_id=cam-1").json()

    counts = {(row["camera_id"], row["action"]): row for row in summary["counts"]}
    assert counts[("cam-1", "enters")]["false_count"] == 1
    assert counts[("cam-1", "approaches")]["missed_count"] == 1
    assert counts[("cam-2", "approaches")]["missed_count"] == 1
    assert {row["camera_id"] for row in camera_summary["counts"]} == {"cam-1"}


def test_corrected_only_filter_applies_to_list_counts_and_histogram(tmp_path) -> None:
    client, _repo_instance = _client(tmp_path)
    window = {
        "start_time": (START - timedelta(hours=1)).isoformat(),
        "end_time": (START + timedelta(hours=1)).isoformat(),
    }
    with client:
        default_list = client.get("/api/events").json()
        default_counts = client.get("/api/events/counts").json()
        client.post("/api/events/evt-1/story-corrections", json=_false_body())
        corrected_list = client.get("/api/events?corrected_only=true").json()
        corrected_counts = client.get("/api/events/counts?corrected_only=true").json()
        corrected_histogram = client.get(
            "/api/events/histogram",
            params={**window, "corrected_only": "true", "buckets": 4},
        ).json()
        default_histogram = client.get(
            "/api/events/histogram", params={**window, "buckets": 4}
        ).json()

    assert [row["id"] for row in default_list["events"]] == ["evt-2", "evt-1"]
    assert [row["id"] for row in corrected_list["events"]] == ["evt-1"]
    assert corrected_list["total"] == 1
    assert default_counts["scope_total"] == 2
    assert corrected_counts["scope_total"] == 1
    assert corrected_histogram["total"] == 1
    assert default_histogram["total"] == 2


def test_reads_never_rewrite_stored_story_or_event_row(tmp_path) -> None:
    client, repo = _client(tmp_path)
    original_story = _story()
    before = json.dumps(original_story, sort_keys=True)
    with client:
        created = client.post("/api/events/evt-1/story-corrections", json=_false_body())
        client.post(
            "/api/events/evt-1/story-corrections",
            json={
                "kind": "missed",
                "expected_action": "approaches",
                "at": (START + timedelta(seconds=7)).isoformat(),
            },
        )
        read = client.get("/api/events/evt-1").json()
        correction_id = created.json()["correction"]["id"]
        client.delete(f"/api/story-corrections/{correction_id}")

    stored = asyncio.run(repo.get_by_id("evt-1"))
    assert stored is not None
    assert json.dumps(stored.metadata["story"], sort_keys=True) == before
    assert stored.summary == "Person at the porch"
    assert stored.category == EventCategory.UNKNOWN_VISITOR
    assert stored.threat_level == ThreatLevel.LOW
    overlay_rows = [
        row
        for row in read["story"]["timeline"]
        if row.get("correction") or row["action"] == "approaches"
    ]
    assert len(overlay_rows) == 2
    assert read["metadata"]["story"] == read["story"]
