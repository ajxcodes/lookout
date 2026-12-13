"""Operator story-correction domain overlay and repository contracts (#290)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.sqlite.repository import SqliteEventRepository
from lookout.domain.models import CameraEvent, EventCategory, ThreatLevel
from lookout.domain.story import STORY_ACTION_KEYS
from lookout.domain.story_corrections import (
    StoryCorrectionError,
    StoryCorrectionKind,
    StoryCorrectionRecord,
    apply_story_corrections,
    assert_within_story_span,
    summarize_correction_counts,
    validate_expected_action,
)
from lookout.ports.egress import StoryCorrectionPort

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _story() -> dict:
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


def _event(event_id: str = "evt-1", camera_id: str = "cam-1") -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id=camera_id,
        timestamp=START,
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="Person at the porch",
        metadata={"story": _story()},
    )


def _false_record(**overrides: object) -> StoryCorrectionRecord:
    values = {
        "event_id": "evt-1",
        "camera_id": "cam-1",
        "kind": StoryCorrectionKind.FALSE,
        "action": "enters",
        "at": START + timedelta(seconds=1),
        "track_id": "trk-1",
        "entity": "person",
        "action_index": 0,
        "note": "model invented this",
        "reviewer": "operator",
    }
    values.update(overrides)
    return StoryCorrectionRecord(**values)  # type: ignore[arg-type]


def _missed_record(**overrides: object) -> StoryCorrectionRecord:
    values = {
        "event_id": "evt-1",
        "camera_id": "cam-1",
        "kind": StoryCorrectionKind.MISSED,
        "action": "approaches",
        "expected_action": "approaches",
        "at": START + timedelta(seconds=7),
        "entity": "person",
        "reviewer": "operator",
    }
    values.update(overrides)
    return StoryCorrectionRecord(**values)  # type: ignore[arg-type]


def test_false_correction_marks_action_without_rewriting_story() -> None:
    story = _story()
    original = json.loads(json.dumps(story))

    projected = apply_story_corrections(story, [_false_record()])

    assert story == original
    marked = projected["timeline"][0]
    assert marked["correction"]["kind"] == "false"
    assert marked["action"] == "enters"
    assert marked["entity"] == "person"
    assert marked["track_id"] == "trk-1"
    assert marked["correction"]["note"] == "model invented this"
    assert "correction" not in projected["timeline"][1]


def test_undo_false_correction_restores_unmarked_story() -> None:
    story = _story()
    projected = apply_story_corrections(story, [_false_record()])
    restored = apply_story_corrections(story, [])

    assert "correction" not in restored["timeline"][0]
    assert [row["at"] for row in restored["timeline"]] == [
        row["at"] for row in projected["timeline"]
    ]
    assert restored == story


def test_missed_correction_appends_expected_action_without_a_track() -> None:
    story = _story()
    projected = apply_story_corrections(story, [_missed_record()])

    synthetic = [row for row in projected["timeline"] if row["action"] == "approaches"]
    assert len(synthetic) == 1
    assert synthetic[0]["track_id"] == ""
    assert synthetic[0]["at"] == (START + timedelta(seconds=7)).isoformat()
    assert synthetic[0]["correction"]["kind"] == "missed"
    assert projected["tracks"] == story["tracks"]
    assert story["timeline"][-1]["action"] == "leaves"


def test_missed_overlay_sort_tolerates_malformed_timestamps() -> None:
    story = _story()
    story["timeline"].insert(
        0,
        {"action": "enters", "entity": "person", "track_id": "trk-2"},  # no `at`
    )
    story["timeline"].append(
        {"at": "not-a-timestamp", "action": "pauses", "entity": "person", "track_id": "trk-3"}
    )
    original = json.loads(json.dumps(story))

    projected = apply_story_corrections(story, [_missed_record()])

    assert story == original
    assert len(projected["timeline"]) == 5
    assert [row["action"] for row in projected["timeline"][:3]] == [
        "enters",
        "leaves",
        "approaches",
    ]
    malformed = [row for row in projected["timeline"] if row.get("at") in (None, "not-a-timestamp")]
    assert [row["action"] for row in malformed] == ["enters", "pauses"]
    parsed = [
        row
        for row in projected["timeline"]
        if row.get("action") in {"enters", "leaves"} and row.get("track_id") == "trk-1"
    ]
    assert [row["action"] for row in parsed] == ["enters", "leaves"]


def test_invalid_expected_action_and_timestamp_are_rejected() -> None:
    with pytest.raises(StoryCorrectionError):
        validate_expected_action("teleports")

    with pytest.raises(StoryCorrectionError):
        assert_within_story_span(_story(), START + timedelta(seconds=30))

    assert validate_expected_action("approaches") == "approaches"
    assert set(STORY_ACTION_KEYS) >= {"enters", "approaches", "leaves"}


def test_correction_counts_group_by_camera_and_action() -> None:
    records = [
        _false_record(),
        _false_record(at=START + timedelta(seconds=4), action="leaves", action_index=1),
        _missed_record(),
        _missed_record(camera_id="cam-2", action="enters", at=START + timedelta(seconds=2)),
    ]

    counts = summarize_correction_counts(records)

    assert [
        (row.camera_id, row.action, row.false_count, row.missed_count, row.total) for row in counts
    ] == [
        ("cam-1", "approaches", 0, 1, 1),
        ("cam-1", "enters", 1, 0, 1),
        ("cam-1", "leaves", 1, 0, 1),
        ("cam-2", "enters", 0, 1, 1),
    ]


def test_sqlite_corrections_persist_across_reopen(tmp_path) -> None:
    db_path = tmp_path / "corrections.db"
    record = _false_record()

    async def _write() -> None:
        repo = SqliteEventRepository(db_path=db_path)
        await repo.save(_event())
        await repo.save_story_correction(record)
        repo.close()

    asyncio.run(_write())
    repo = SqliteEventRepository(db_path=db_path)
    try:
        stored = asyncio.run(repo.get_story_correction(record.id))
    finally:
        repo.close()

    assert stored is not None
    assert stored.to_dict() == record.to_dict()


def test_deleting_event_keeps_corrections_for_audit(tmp_path) -> None:
    db_path = tmp_path / "audit.db"
    repo = SqliteEventRepository(db_path=db_path)
    other = _event(event_id="evt-2", camera_id="cam-2")

    async def _run() -> tuple[bool, list[StoryCorrectionRecord], list[StoryCorrectionRecord]]:
        await repo.save(_event())
        await repo.save(other)
        await repo.save_story_correction(_false_record())
        await repo.save_story_correction(_false_record(event_id="evt-2", camera_id="cam-2"))
        deleted = await repo.delete("evt-1")
        return (
            deleted,
            await repo.list_story_corrections(event_id="evt-1", limit=None),
            await repo.list_story_corrections(limit=None),
        )

    try:
        deleted, evt1_records, all_records = asyncio.run(_run())
    finally:
        repo.close()

    assert deleted is True
    assert [record.event_id for record in evt1_records] == ["evt-1"]
    assert {record.event_id for record in all_records} == {"evt-1", "evt-2"}


def test_corrected_only_query_selects_events_with_corrections(tmp_path) -> None:
    sqlite_repo = SqliteEventRepository(db_path=tmp_path / "only.db")
    memory_repo = InMemoryEventRepository()

    async def _run(repo: object) -> tuple[list[str], int, bool]:
        await repo.save(_event())  # type: ignore[attr-defined]
        await repo.save(_event(event_id="evt-2", camera_id="cam-2"))  # type: ignore[attr-defined]
        await repo.save_story_correction(_false_record())  # type: ignore[attr-defined]
        found = await repo.find(corrected_only=True)  # type: ignore[attr-defined]
        total = await repo.count(corrected_only=True)  # type: ignore[attr-defined]
        return [event.id for event in found], total, isinstance(repo, StoryCorrectionPort)

    try:
        sqlite_ids, sqlite_total, sqlite_port = asyncio.run(_run(sqlite_repo))
    finally:
        sqlite_repo.close()
    memory_ids, memory_total, memory_port = asyncio.run(_run(memory_repo))

    assert sqlite_ids == memory_ids == ["evt-1"]
    assert sqlite_total == memory_total == 1
    assert sqlite_port and memory_port
