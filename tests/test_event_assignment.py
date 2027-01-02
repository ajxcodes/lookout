"""Event-to-entity assignment ("Teach from Event") and false-positive endpoint tests (#344)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from lookout.adapters.ntfy import NtfyDispatcher
from lookout.adapters.photo_recognition import (
    PhotoRecognitionAdapter,
    PillowAppearanceBackend,
    infer_reference_kind,
)
from lookout.adapters.sqlite.audit import AuditLogger
from lookout.adapters.web.app import create_app
from lookout.adapters.web.entity_catalog import catalog_record, reference_metadata
from lookout.config.schema import (
    EntityMatchingConfig,
    LookoutConfig,
    PetConfig,
    PhotoRecognitionConfig,
    StorageConfig,
)
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)

CANVAS = 440
BOX = BoundingBox("dog", 0.92, 0.05, 0.05, 0.55, 0.55)
CAR_BOX = BoundingBox("car", 0.9, 0.05, 0.05, 0.55, 0.55)
PERSON_BOX = BoundingBox("person", 0.9, 0.05, 0.05, 0.55, 0.55)


def _dog_image() -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.ellipse([35, 105, 185, 190], fill=(160, 100, 45))
    draw.ellipse([55, 50, 125, 120], fill=(160, 100, 45))
    draw.ellipse([155, 120, 190, 160], fill=(240, 220, 180))
    return image


def _other_image() -> Image.Image:
    image = Image.new("RGB", (220, 220), (30, 70, 120))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 20, 110, 110], fill=(230, 40, 40))
    draw.rectangle([120, 120, 205, 205], fill=(250, 240, 60))
    return image


def _night_image(image: Image.Image) -> Image.Image:
    return image.point(lambda value: int(value * 0.2))


def _gray_image(image: Image.Image) -> Image.Image:
    return image.convert("L").convert("RGB")


def _frame_bytes(image: Image.Image) -> bytes:
    frame = Image.new("RGB", (CANVAS, CANVAS), (245, 246, 248))
    frame.paste(image, (22, 22))
    buffer = BytesIO()
    frame.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def _make_app(data: Path, *, threshold: float = 0.85) -> TestClient:
    config = LookoutConfig(
        storage=StorageConfig(base_path=str(data), database_path=str(data / "lookout.db")),
        photo_recognition=PhotoRecognitionConfig(backend="pillow"),
        entity_matching=EntityMatchingConfig(
            min_confidence=0.6,
            ambiguity_margin=0.1,
            photo_similarity_threshold=threshold,
        ),
    )
    return TestClient(create_app(config=config))


def _enroll(
    client: TestClient,
    entity_id: str,
    name: str,
    entity_type: str = "pet",
    *,
    species: str | None = None,
) -> None:
    body: dict[str, Any] = {"id": entity_id, "name": name, "entity_type": entity_type}
    if species is not None:
        body["species"] = species
    response = client.post("/api/entities", json=body)
    assert response.status_code == 200, response.text


def _seed_event(
    client: TestClient,
    data: Path,
    *,
    event_id: str,
    camera_id: str = "backyard",
    image: Image.Image | None = None,
    boxes: list[BoundingBox] | None = None,
    summary: str = "Detected unknown pet",
    category: EventCategory = EventCategory.KNOWN_PET,
    write_frame: bool = True,
    raw_frame: bytes | None = None,
) -> CameraEvent:
    snapshot_uri: str | None = None
    if write_frame:
        snapshot = data / "snapshots" / "events" / f"{event_id}.jpg"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(
            raw_frame if raw_frame is not None else _frame_bytes(image or _dog_image())
        )
        snapshot_uri = f"/media/snapshots/events/{event_id}.jpg"
    event = CameraEvent(
        id=event_id,
        camera_id=camera_id,
        timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        category=category,
        threat_level=ThreatLevel.LOW,
        summary=summary,
        metrics=DetectionMetrics(bounding_boxes=list(boxes if boxes is not None else [BOX])),
        snapshot_uri=snapshot_uri,
    )
    client.portal.call(client.app.state.repository.save, event)
    return event


def _audit_entries(client: TestClient, action: str | None = None) -> list[dict[str, Any]]:
    return client.portal.call(lambda: client.app.state.audit_logger.query(action=action))


def _matcher_entry(client: TestClient, entity_type: str, entity_id: str) -> Any:
    matcher = client.app.state.event_service.entity_matcher
    catalog = {
        "pet": matcher.pets,
        "vehicle": matcher.vehicles,
        "resident": matcher.residents,
    }[entity_type]
    return next((entry for entry in catalog if entry.id == entity_id), None)


def _decode_size(raw: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(raw)) as image:
        return image.size


def _ref_payloads(references: Any) -> list[Any]:
    normalized: list[Any] = []
    for item in references or []:
        meta = reference_metadata(item)
        normalized.append(meta if meta is not None else str(item))
    return normalized


# TR-1
def test_assign_entity_day_crop_enrolls_reference_and_updates_event(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet", species="dog")
        _seed_event(client, data, event_id="evt-day")
        response = client.post(
            "/api/events/evt-day/assign-entity",
            json={
                "entity_id": "pet-mochi",
                "bbox_index": 0,
                "kind": "day",
                "reviewer": "operator",
            },
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ok"
        assignment = payload["assignment"]
        reference = assignment["reference"]
        assert reference["camera_id"] == "backyard"
        assert reference["kind"] == "day"
        assert reference["path"].startswith("/media/entities/pet-mochi/")
        assert reference["path"].endswith(".jpg")
        assert "event-evt-day-day-" in reference["path"]

        served = client.get(reference["path"])
        assert served.status_code == 200
        assert served.content.startswith(b"\xff\xd8")
        assert _decode_size(served.content) == (220, 220)

        event = payload["event"]
        assert "Mochi" in event["matched_entities"]
        assert event["pet_id"] == "pet-mochi"
        assert "Mochi" in event["summary"]
        box = event["metrics"]["bounding_boxes"][0]
        assert box["entity_id"] == "pet-mochi"
        assert box["entity_name"] == "Mochi"

        record = client.portal.call(lambda: catalog_record(client.app, "pet-mochi"))
        assert record is not None
        assert reference in record["enrolled_photos"]
        entry = _matcher_entry(client, "pet", "pet-mochi")
        assert entry is not None
        assert reference in _ref_payloads(entry.enrolled_photos)


# TR-2
def test_assign_entity_night_crop_tags_camera_and_night_kind(tmp_path: Path) -> None:
    data = tmp_path / "data"
    night = _night_image(_dog_image())
    assert infer_reference_kind(night) == "night"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-night", image=night)
        response = client.post(
            "/api/events/evt-night/assign-entity",
            json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "night"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        reference = payload["assignment"]["reference"]
        assert reference["camera_id"] == "backyard"
        assert reference["kind"] == "night"

        record = client.portal.call(lambda: catalog_record(client.app, "pet-mochi"))
        assert reference in (record or {}).get("enrolled_photos", [])
        entry = _matcher_entry(client, "pet", "pet-mochi")
        assert entry is not None and reference in _ref_payloads(entry.enrolled_photos)
        assert "Mochi" in payload["event"]["matched_entities"]

        matcher = client.app.state.event_service.entity_matcher
        result = matcher.match_entities_detailed(
            [BOX],
            frame_bytes=_frame_bytes(night),
            camera_id="backyard",
        )
        assert "Mochi" in result.matched_names
        assert result.pet_id == "pet-mochi"


# TR-3
def test_assign_entity_ir_crop_tags_camera_and_ir_kind(tmp_path: Path) -> None:
    data = tmp_path / "data"
    gray = _gray_image(_dog_image())
    assert infer_reference_kind(gray) == "ir"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-ir", image=gray)
        response = client.post(
            "/api/events/evt-ir/assign-entity",
            json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "ir"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        reference = payload["assignment"]["reference"]
        assert reference["camera_id"] == "backyard"
        assert reference["kind"] == "ir"

        record = client.portal.call(lambda: catalog_record(client.app, "pet-mochi"))
        assert reference in (record or {}).get("enrolled_photos", [])
        entry = _matcher_entry(client, "pet", "pet-mochi")
        assert entry is not None and reference in _ref_payloads(entry.enrolled_photos)
        assert "Mochi" in payload["event"]["matched_entities"]
        assert client.get(reference["path"]).status_code == 200


# TR-4
def test_assign_entity_infers_reference_kind_when_omitted(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        cases = [
            ("evt-infer-day", _dog_image(), None, "day"),
            ("evt-infer-night", _night_image(_dog_image()), "auto", "night"),
            ("evt-infer-ir", _gray_image(_dog_image()), "auto", "ir"),
        ]
        for event_id, image, kind, expected in cases:
            _seed_event(client, data, event_id=event_id, image=image)
            body: dict[str, Any] = {"entity_id": "pet-mochi", "bbox_index": 0}
            if kind is not None:
                body["kind"] = kind
            response = client.post(f"/api/events/{event_id}/assign-entity", json=body)
            assert response.status_code == 200, response.text
            reference = response.json()["assignment"]["reference"]
            assert reference["kind"] == expected
            assert reference["camera_id"] == "backyard"


# TR-5
def test_assign_entity_updated_reference_rematches_subsequent_events(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _enroll(client, "veh-subaru", "Subaru", "vehicle")
        day = _dog_image()
        night = _night_image(_dog_image())
        gray = _gray_image(_dog_image())
        _seed_event(client, data, event_id="evt-day", image=day)
        _seed_event(client, data, event_id="evt-night", image=night, boxes=[CAR_BOX])
        _seed_event(client, data, event_id="evt-ir", image=gray)
        assert (
            client.post(
                "/api/events/evt-day/assign-entity",
                json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "day"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/events/evt-night/assign-entity",
                json={"entity_id": "veh-subaru", "bbox_index": 0, "kind": "night"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/events/evt-ir/assign-entity",
                json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "ir"},
            ).status_code
            == 200
        )

        matcher = client.app.state.event_service.entity_matcher
        day_result = matcher.match_entities_detailed(
            [BOX], frame_bytes=_frame_bytes(day), camera_id="backyard"
        )
        assert "Mochi" in day_result.matched_names
        assert day_result.pet_id == "pet-mochi"

        night_result = matcher.match_entities_detailed(
            [CAR_BOX], frame_bytes=_frame_bytes(night), camera_id="backyard"
        )
        assert "Subaru" in night_result.matched_names
        assert night_result.vehicle_id == "veh-subaru"

        ir_result = matcher.match_entities_detailed(
            [BOX], frame_bytes=_frame_bytes(gray), camera_id="backyard"
        )
        assert "Mochi" in ir_result.matched_names

        wrong_camera = matcher.match_entities_detailed(
            [BOX], frame_bytes=_frame_bytes(day), camera_id="frontdoor"
        )
        assert "Mochi" not in wrong_camera.matched_names
        assert wrong_camera.pet_id is None

        other_result = matcher.match_entities_detailed(
            [BOX], frame_bytes=_frame_bytes(_other_image()), camera_id="backyard"
        )
        assert other_result.matched_names == []
        assert other_result.pet_id is None


# TR-6
def test_assign_entity_event_level_without_bbox_crops_whole_frame(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-full", summary="Motion at gate")
        response = client.post(
            "/api/events/evt-full/assign-entity",
            json={"entity_id": "pet-mochi", "kind": "day", "reviewer": "operator"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assignment = payload["assignment"]
        assert assignment["bbox_index"] is None
        assert assignment["bbox"] is None
        assert assignment["kind"] == "day"
        assert assignment["camera_id"] == "backyard"
        served = client.get(assignment["reference"]["path"])
        assert served.status_code == 200
        assert _decode_size(served.content) == (CANVAS, CANVAS)
        assert "Mochi" in payload["event"]["matched_entities"]
        assert "Mochi" in payload["event"]["summary"]
        entries = _audit_entries(client, "event_entity_assigned")
        assert len(entries) == 1
        assert entries[0]["entity_id"] == "evt-full"


# TR-7
def test_assign_entity_validation_errors_are_clear_and_side_effect_free(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _enroll(client, "res-alex", "Alex", "resident")
        _enroll(client, "thing-box", "Box", "thing")
        _seed_event(client, data, event_id="evt-val")
        base = "/api/events/evt-val/assign-entity"
        cases: list[tuple[str, str, dict[str, Any], int, str]] = [
            (
                "unknown_event",
                "/api/events/nope/assign-entity",
                {"entity_id": "pet-mochi"},
                404,
                "nope",
            ),
            (
                "unknown_entity",
                base,
                {"entity_id": "ghost"},
                404,
                "ghost",
            ),
            (
                "bbox_out_of_range",
                base,
                {"entity_id": "pet-mochi", "bbox_index": 3},
                400,
                "bbox_index",
            ),
            (
                "both_bbox_selectors",
                base,
                {
                    "entity_id": "pet-mochi",
                    "bbox_index": 0,
                    "bbox": {"x_min": 0.1, "y_min": 0.1, "x_max": 0.2, "y_max": 0.2},
                },
                400,
                "either",
            ),
            (
                "invalid_bbox",
                base,
                {
                    "entity_id": "pet-mochi",
                    "bbox": {"x_min": 0.8, "y_min": 0.1, "x_max": 0.2, "y_max": 0.2},
                },
                400,
                "Bounding box",
            ),
            (
                "mismatched_entity_type",
                base,
                {"entity_id": "pet-mochi", "entity_type": "resident"},
                400,
                "pet",
            ),
            (
                "unsupported_entity_type",
                base,
                {"entity_id": "thing-box"},
                400,
                "reference catalog",
            ),
            (
                "unknown_kind",
                base,
                {"entity_id": "pet-mochi", "kind": "dusk"},
                400,
                "kind",
            ),
        ]
        for label, path, body, status, needle in cases:
            response = client.post(path, json=body)
            assert response.status_code == status, (label, response.text)
            detail = str(response.json().get("detail") or "")
            assert needle.lower() in detail.lower(), (label, detail)

        assert _audit_entries(client, "event_entity_assigned") == []
        assert _audit_entries(client, "event_false_positive_marked") == []
        record = client.portal.call(lambda: catalog_record(client.app, "pet-mochi"))
        assert (record or {}).get("enrolled_photos") == []
        entry = _matcher_entry(client, "pet", "pet-mochi")
        assert entry is not None and list(entry.enrolled_photos) == []
        entity_dir = data / "entities" / "pet-mochi"
        assert not entity_dir.exists() or not any(entity_dir.iterdir())
        event = client.portal.call(client.app.state.repository.get_by_id, "evt-val")
        assert event is not None
        assert event.summary == "Detected unknown pet"
        assert event.matched_entities == []
        assert event.metrics.bounding_boxes[0].entity_id is None


# TR-8
def test_assign_entity_missing_or_corrupt_frame_returns_clear_error(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-missing", write_frame=False)
        _seed_event(client, data, event_id="evt-corrupt", raw_frame=b"not an image")
        tiny_box = BoundingBox("dog", 0.9, 0.1, 0.1, 0.11, 0.11)
        _seed_event(client, data, event_id="evt-tiny", boxes=[tiny_box])

        cases = [
            ("evt-missing", "evt-missing", "frame"),
            ("evt-corrupt", "evt-corrupt", "readable image"),
            ("evt-tiny", None, "too small"),
        ]
        for event_id, name_needle, detail_needle in cases:
            response = client.post(
                f"/api/events/{event_id}/assign-entity",
                json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "day"},
            )
            assert response.status_code == 400, (event_id, response.text)
            detail = str(response.json().get("detail") or "")
            if name_needle is not None:
                assert name_needle in detail, (event_id, detail)
            assert detail_needle in detail.lower(), (event_id, detail)
            event = client.portal.call(client.app.state.repository.get_by_id, event_id)
            assert event is not None
            assert event.summary == "Detected unknown pet"
            assert event.matched_entities == []
            assert event.metrics.bounding_boxes[0].entity_id is None

        assert _audit_entries(client, "event_entity_assigned") == []
        record = client.portal.call(lambda: catalog_record(client.app, "pet-mochi"))
        assert (record or {}).get("enrolled_photos") == []
        entry = _matcher_entry(client, "pet", "pet-mochi")
        assert entry is not None and list(entry.enrolled_photos) == []
        entity_dir = data / "entities" / "pet-mochi"
        assert not entity_dir.exists() or not any(entity_dir.iterdir())


# TR-9
def test_assign_entity_writes_assignment_audit_entry_with_who_what_when(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-audit")
        response = client.post(
            "/api/events/evt-audit/assign-entity",
            json={
                "entity_id": "pet-mochi",
                "bbox_index": 0,
                "kind": "day",
                "reviewer": "operator",
                "note": "front porch",
            },
        )
        assert response.status_code == 200, response.text
        entries = _audit_entries(client, "event_entity_assigned")
        assert len(entries) == 1
        row = entries[0]
        assert row["entity_type"] == "event"
        assert row["entity_id"] == "evt-audit"
        assert row["timestamp"]
        details = row["details"]
        assert details["event_id"] == "evt-audit"
        assert details["entity_id"] == "pet-mochi"
        assert details["entity_name"] == "Mochi"
        assert details["entity_type"] == "pet"
        assert details["camera_id"] == "backyard"
        assert details["kind"] == "day"
        assert details["reference"]["kind"] == "day"
        assert details["reviewer"] == "operator"
        assert details["who"] == "operator"
        assert details["note"] == "front porch"
        assert details["assigned_at"]


# TR-10
def test_mark_false_positive_updates_event_and_writes_audit_entry(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _e = _seed_event(client, data, event_id="evt-fp")
        assert _e.category == EventCategory.KNOWN_PET
        response = client.post(
            "/api/events/evt-fp/mark-false-positive",
            json={"reason": "spider web", "reviewer": "operator"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        event = payload["event"]
        assert event["category"] == "false_positive"
        assert event["threat_level"] == 0
        metadata = event["metadata"]["false_positive"]
        assert metadata["reason"] == "spider web"
        assert metadata["reviewer"] == "operator"
        assert payload["false_positive"]["reason"] == "spider web"
        assert payload["false_positive"]["reviewer"] == "operator"
        assert payload["false_positive"]["marked_at"]

        entries = _audit_entries(client, "event_false_positive_marked")
        assert len(entries) == 1
        row = entries[0]
        assert row["entity_type"] == "event"
        assert row["entity_id"] == "evt-fp"
        assert row["details"]["reason"] == "spider web"
        assert row["details"]["reviewer"] == "operator"
        assert row["details"]["previous_category"] == "known_pet"


# TR-11
def test_audit_entries_persist_in_sqlite_and_are_queryable_by_action(tmp_path: Path) -> None:
    data = tmp_path / "data"
    db_path = data / "lookout.db"
    with _make_app(data) as client:
        _enroll(client, "pet-mochi", "Mochi", "pet")
        _seed_event(client, data, event_id="evt-persist")
        assert (
            client.post(
                "/api/events/evt-persist/assign-entity",
                json={"entity_id": "pet-mochi", "bbox_index": 0, "kind": "day"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/events/evt-persist/mark-false-positive",
                json={"reason": "wind", "reviewer": "operator"},
            ).status_code
            == 200
        )

    fresh = AuditLogger(db_path=db_path)
    rows = asyncio.run(fresh.query())
    assigned = [row for row in rows if row["action"] == "event_entity_assigned"]
    false_positive = [row for row in rows if row["action"] == "event_false_positive_marked"]
    assert len(assigned) == 1 and len(false_positive) == 1
    assert assigned[0]["entity_id"] == "evt-persist"
    assert assigned[0]["details"]["entity_id"] == "pet-mochi"
    assert false_positive[0]["entity_id"] == "evt-persist"
    assert false_positive[0]["details"]["reason"] == "wind"


# TR-12
def test_resident_assignment_enrolls_catalog_reference_and_updates_event(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    with _make_app(data) as client:
        _enroll(client, "res-alex", "Alex", "resident")
        _seed_event(client, data, event_id="evt-res", boxes=[PERSON_BOX])
        response = client.post(
            "/api/events/evt-res/assign-entity",
            json={"entity_id": "res-alex", "bbox_index": 0, "kind": "day"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        reference = payload["assignment"]["reference"]
        event = payload["event"]
        assert event["resident_id"] == "res-alex"
        assert "Alex" in event["matched_entities"]
        assert "Alex" in event["summary"]
        assert event["pet_id"] is None
        assert event["vehicle_id"] is None
        assert assignment_has_no_foreign_id(payload)

        record = client.portal.call(lambda: catalog_record(client.app, "res-alex"))
        assert reference in (record or {}).get("enrolled_photos", [])
        config = client.app.state.config
        resident = next(r for r in config.residents if r.id == "res-alex")
        assert reference in _ref_payloads(resident.enrolled_faces)
        entry = _matcher_entry(client, "resident", "res-alex")
        assert entry is not None and reference in _ref_payloads(entry.enrolled_faces)

        listed = client.get("/api/entities/res-alex").json()
        assert reference in listed.get("enrolled_photos", [])
        entries = _audit_entries(client, "event_entity_assigned")
        assert len(entries) == 1
        assert entries[0]["details"]["entity_type"] == "resident"


def assignment_has_no_foreign_id(payload: dict[str, Any]) -> bool:
    event = payload["event"]
    return event.get("pet_id") is None and event.get("vehicle_id") is None


# TR-13
def test_day_kind_reference_is_color_eligible_and_rejected_for_ir_query(
    tmp_path: Path,
) -> None:
    media_root = tmp_path / "data"
    day_ref_dir = media_root / "entities" / "pet-day"
    day_ref_dir.mkdir(parents=True)
    day = _dog_image()
    day_ref = day_ref_dir / "day.jpg"
    gray = _gray_image(day)
    day.save(day_ref, "JPEG", quality=95)

    day_pet = PetConfig(
        id="pet-day",
        name="Day",
        species="dog",
        enrolled_photos=[
            {"path": "/media/entities/pet-day/day.jpg", "camera_id": "backyard", "kind": "day"}
        ],
    )
    adapter = PhotoRecognitionAdapter(
        media_root, min_similarity=0.85, backend=PillowAppearanceBackend()
    )
    boxes = [BoundingBox("dog", 0.9, 0.05, 0.05, 0.55, 0.55)]
    color_scores = adapter.match_boxes(
        boxes,
        ["pet"],
        _frame_bytes(day),
        pets=[day_pet],
        vehicles=[],
        camera_id="backyard",
    )
    assert color_scores and "pet-day" in color_scores[0]
    assert color_scores[0]["pet-day"] >= 0.85

    ir_scores = adapter.match_boxes(
        boxes,
        ["pet"],
        _frame_bytes(gray),
        pets=[day_pet],
        vehicles=[],
        camera_id="backyard",
    )
    assert ir_scores == {}

    # Existing color/night/IR eligibility semantics stay unchanged.
    color_ref = PetConfig(
        id="pet-color",
        name="Color",
        species="dog",
        enrolled_photos=[
            {"path": "/media/entities/pet-color/ref.jpg", "camera_id": "backyard", "kind": "color"}
        ],
    )
    color_dir = media_root / "entities" / "pet-color"
    color_dir.mkdir(parents=True)
    day.save(color_dir / "ref.jpg", "JPEG", quality=95)
    color_ok = adapter.match_boxes(
        boxes,
        ["pet"],
        _frame_bytes(day),
        pets=[color_ref],
        vehicles=[],
        camera_id="backyard",
    )
    assert "pet-color" in color_ok.get(0, {})
    assert (
        adapter.match_boxes(
            boxes,
            ["pet"],
            _frame_bytes(gray),
            pets=[color_ref],
            vehicles=[],
            camera_id="backyard",
        )
        == {}
    )

    night_ref = PetConfig(
        id="pet-night",
        name="Night",
        species="dog",
        enrolled_photos=[
            {"path": "/media/entities/pet-night/ref.jpg", "camera_id": "backyard", "kind": "night"}
        ],
    )
    night_dir = media_root / "entities" / "pet-night"
    night_dir.mkdir(parents=True)
    night = _night_image(day)
    night.save(night_dir / "ref.jpg", "JPEG", quality=95)
    assert (
        adapter.match_boxes(
            boxes,
            ["pet"],
            _frame_bytes(day),
            pets=[night_ref],
            vehicles=[],
            camera_id="backyard",
        )
        == {}
    )
    night_ok = adapter.match_boxes(
        boxes,
        ["pet"],
        _frame_bytes(night),
        pets=[night_ref],
        vehicles=[],
        camera_id="backyard",
    )
    assert "pet-night" in night_ok.get(0, {})


# TR-14
class _FakeResponse:
    status_code = 200


class _CaptureClient:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}

    async def post(
        self, url: str, *, content: str = "", headers: dict[str, str] | None = None, **kwargs: Any
    ) -> _FakeResponse:
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        return _FakeResponse()


def _ntfy_event() -> CameraEvent:
    return CameraEvent(
        id="evt-1",
        camera_id="cam1",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.HIGH,
        summary="Person detected",
        snapshot_uri="/media/smoke.jpg",
    )


def test_ntfy_query_param_event_links_deep_link_to_review_panel() -> None:
    async def _dispatch(dispatcher: NtfyDispatcher) -> _CaptureClient:
        client = _CaptureClient()
        dispatcher._client = client
        assert await dispatcher.send_notification(event=_ntfy_event(), target="default") is True
        return client

    viewer = NtfyDispatcher(
        destination="http://ntfy.local:8089/cameras",
        deep_link_base_url="https://ha.example.com/lookout/viewer",
        use_companion_app=False,
    )
    client = asyncio.run(_dispatch(viewer))
    assert "review=1" in client.headers["click"]
    assert "event_id=evt-1" in client.headers["click"]
    assert "camera_id=cam1" in client.headers["click"]
    assert "review=1" in client.headers["actions"]

    companion = NtfyDispatcher(
        destination="http://ntfy.local:8089/cameras",
        deep_link_base_url="https://ha.example.com/lookout/viewer",
        media_base_url="https://lookout.example.com",
        use_companion_app=True,
    )
    companion_client = asyncio.run(_dispatch(companion))
    assert "review=1" in companion_client.headers["click"]
    assert "camera_id=cam1" in companion_client.headers["click"]
    assert "review=1" in companion_client.headers["actions"]

    query_base = NtfyDispatcher(
        destination="http://ntfy.local:8089/cameras",
        deep_link_base_url="https://ha.example.com/viewer?foo=bar",
        use_companion_app=False,
    )
    query_client = asyncio.run(_dispatch(query_base))
    assert "review=1" in query_client.headers["click"]
    assert "camera_id=cam1" in query_client.headers["click"]

    path_mode = NtfyDispatcher(
        destination="http://ntfy.local:8089/cameras",
        deep_link_base_url="https://lookout.example.com",
        use_companion_app=False,
    )
    path_client = asyncio.run(_dispatch(path_mode))
    assert path_client.headers["click"] == "https://lookout.example.com/events/evt-1"
    assert "review=1" not in path_client.headers["actions"]
