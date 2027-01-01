"""Unified entity reference catalog: drop-to-catalog, removal, and migration (#286)."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image

from lookout.adapters.web.app import create_app
from lookout.adapters.web.entity_catalog import hydrate_catalog_references
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    ThreatLevel,
)
from lookout.media_paths import reference_media_url, resolve_entity_reference


def _png(color: tuple[int, int, int]) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (24, 24), color).save(buffer, "PNG")
    return buffer.getvalue()


class _FakeFacePipeline:
    available = True
    unavailable_reason = None

    def detect_and_embed(self, image_bytes: bytes) -> list[list[float]]:
        return [[1.0, 0.0, 0.0]]


def _use_fake_face_pipeline(client: TestClient) -> None:
    adapter = client.app.state.face_recognition
    adapter._pipeline = _FakeFacePipeline()
    service_adapter = getattr(client.app.state.event_service, "face_recognition", None)
    if service_adapter is not None and service_adapter is not adapter:
        service_adapter._pipeline = _FakeFacePipeline()


def _config(tmp_path: Path) -> LookoutConfig:
    data = tmp_path / "data"
    return LookoutConfig(
        system_name="catalog-test",
        storage=StorageConfig(
            base_path=str(data),
            database_path=str(data / "lookout.db"),
        ),
    )


def _event(
    event_id: str,
    *,
    matched: list[str] | None = None,
    pet_id: str | None = None,
    box: BoundingBox | None = None,
    category: EventCategory = EventCategory.KNOWN_PET,
) -> CameraEvent:
    return CameraEvent(
        id=event_id,
        camera_id="front-porch",
        timestamp=datetime.now(UTC),
        category=category,
        threat_level=ThreatLevel.INFO,
        summary="Detected something",
        metrics=DetectionMetrics(bounding_boxes=[box] if box else []),
        matched_entities=list(matched or []),
        pet_id=pet_id,
    )


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    with TestClient(create_app(config=_config(tmp_path))) as test_client:
        yield test_client


# TR-9 / AC1 — a drop creates the resident, shows the exact image, and dedupes.
def test_drop_face_creates_resident_and_dedupes(client: TestClient) -> None:
    alice = _png((200, 30, 30))
    reference = "/media/entities/resident-alice/alice.png"

    first = client.post(
        "/api/entities/resident-alice/photos",
        files={"file": ("alice.png", alice, "image/png")},
        data={"name": "Alice", "entity_type": "resident"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["enrolled_photos"] == [reference], first.json()

    again = client.post(
        "/api/entities/resident-alice/photos",
        files={"file": ("alice.png", alice, "image/png")},
    )
    assert again.status_code == 200, again.text
    assert again.json()["enrolled_photos"] == [reference], again.json()

    entity = client.get("/api/entities/resident-alice").json()
    assert entity["enrolled_photos"] == [reference]
    assert client.get(reference).content == alice


# TR-10 / AC2 — the catalog reference is exactly the matcher's input.
def test_catalog_reference_equals_matcher_input_for_all_types(client: TestClient) -> None:
    uploads = (
        ("resident-alice", "Alice", "resident", _png((200, 30, 30)), "alice.png"),
        ("pet-mochi", "Mochi", "pet", _png((30, 200, 30)), "ref.png"),
        ("vehicle-sedan", "Sedan", "vehicle", _png((30, 30, 200)), "ref.png"),
    )
    for entity_id, name, entity_type, payload, filename in uploads:
        response = client.post(
            f"/api/entities/{entity_id}/photos",
            files={"file": (filename, payload, "image/png")},
            data={"name": name, "entity_type": entity_type},
        )
        assert response.status_code == 200, response.text

    matcher = client.app.state.event_service.entity_matcher
    expectations = {
        "resident-alice": ("resident", matcher.residents, "enrolled_faces"),
        "pet-mochi": ("pet", matcher.pets, "enrolled_photos"),
        "vehicle-sedan": ("vehicle", matcher.vehicles, "enrolled_photos"),
    }
    for entity_id, (entity_type, catalog, attribute) in expectations.items():
        entity = client.get(f"/api/entities/{entity_id}").json()
        assert entity["entity_type"] == entity_type
        references = entity["enrolled_photos"]
        assert references
        entry = next(item for item in catalog if item.id == entity_id)
        assert list(getattr(entry, attribute)) == references
        for reference in references:
            assert client.get(reference).status_code == 200


# TR-11 / AC3 — known matches show their photo; strangers and no-photo stay explicit.
def test_event_detail_shows_matched_reference_and_unknown_never_gets_one(
    client: TestClient,
) -> None:
    payload = _png((30, 200, 30))
    uploaded = client.post(
        "/api/entities/pet-mochi/photos",
        files={"file": ("ref.png", payload, "image/png")},
        data={"name": "Mochi", "entity_type": "pet"},
    )
    assert uploaded.status_code == 200, uploaded.text
    reference = "/media/entities/pet-mochi/ref.png"

    known = _event(
        "evt-known",
        matched=["Mochi"],
        pet_id="pet-mochi",
        box=BoundingBox(
            "dog",
            0.9,
            0.1,
            0.1,
            0.4,
            0.4,
            entity_id="pet-mochi",
            entity_name="Mochi",
        ),
    )
    stranger = _event(
        "evt-stranger",
        category=EventCategory.UNKNOWN_VISITOR,
    )
    no_photo = _event("evt-no-photo", matched=["Ghost"])
    for event in (known, stranger, no_photo):
        client.portal.call(client.app.state.repository.save, event)

    detail = client.get("/api/events/evt-known").json()
    assert detail["matched_references"][0]["photo"] == reference, detail

    unknown = client.get("/api/events/evt-stranger").json()
    assert unknown["matched_references"] == [], unknown

    bare = client.get("/api/events/evt-no-photo").json()
    assert bare["matched_references"][0]["photo"] is None, bare


# TR-12 / AC4 — removal updates every surface and leaves no managed file.
def test_remove_reference_updates_catalog_config_matcher_and_removes_file(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    config_path = tmp_path / "config.yaml"
    payload = _png((120, 30, 200))
    with TestClient(create_app(config=config, config_path=config_path)) as client:
        _use_fake_face_pipeline(client)
        uploaded = client.post(
            "/api/entities/resident-alice/photos",
            files={"file": ("alice.png", payload, "image/png")},
            data={"name": "Alice", "entity_type": "resident"},
        )
        assert uploaded.status_code == 200, uploaded.text
        reference = "/media/entities/resident-alice/alice.png"
        assert client.get(reference).status_code == 200

        matcher = client.app.state.event_service.entity_matcher
        face_adapter = client.app.state.event_service.face_recognition
        assert next(item for item in matcher.residents if item.id == "resident-alice")
        assert face_adapter.gallery["resident-alice"]

        removed = client.delete("/api/entities/resident-alice/photos/alice.png")
        assert removed.status_code == 200, removed.text

        assert client.get("/api/entities/resident-alice").json()["enrolled_photos"] == []
        assert client.get(reference).status_code == 404
        resident = next((item for item in matcher.residents if item.id == "resident-alice"), None)
        assert resident is not None and resident.enrolled_faces == []
        assert "resident-alice" not in face_adapter.gallery
        resident = next(item for item in config.residents if item.id == "resident-alice")
        assert resident.enrolled_faces == []

        persisted = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        resident = next(item for item in persisted["residents"] if item["id"] == "resident-alice")
        assert resident["enrolled_faces"] == []


# TR-13 / AC4 — migration preserves pre-existing face files and is idempotent.
def test_face_gallery_migration_preserves_and_is_idempotent(tmp_path: Path) -> None:
    config = _config(tmp_path)
    payload = _png((10, 220, 90))
    seeded = tmp_path / "data" / "faces" / "alice" / "face.png"
    seeded.parent.mkdir(parents=True, exist_ok=True)
    seeded.write_bytes(payload)

    with TestClient(create_app(config=config)) as client:
        reference = "/media/faces/alice/face.png"
        entity = client.get("/api/entities/alice").json()
        assert entity["enrolled_photos"] == [reference], entity
        assert client.get(reference).content == payload

        client.portal.call(hydrate_catalog_references, client.app)
        assert client.get("/api/entities/alice").json()["enrolled_photos"] == [reference]

        removed = client.delete("/api/entities/alice/photos/face.png")
        assert removed.status_code == 200, removed.text
        assert client.get("/api/entities/alice").json()["enrolled_photos"] == []
        assert client.get(reference).status_code == 404

        client.portal.call(hydrate_catalog_references, client.app)
        assert client.get("/api/entities/alice").json()["enrolled_photos"] == []


# TR-14 / AC2 — a resident upload drives the live face gallery.
def test_resident_photo_updates_face_adapter_gallery(client: TestClient) -> None:
    _use_fake_face_pipeline(client)
    response = client.post(
        "/api/entities/resident-alice/photos",
        files={"file": ("alice.png", _png((90, 90, 220)), "image/png")},
        data={"name": "Alice", "entity_type": "resident"},
    )
    assert response.status_code == 200, response.text

    adapter = client.app.state.event_service.face_recognition
    assert adapter.gallery["resident-alice"]

    removed = client.delete("/api/entities/resident-alice/photos/alice.png")
    assert removed.status_code == 200, removed.text
    assert "resident-alice" not in adapter.gallery


def test_resident_photo_abstains_without_face_model(client: TestClient) -> None:
    response = client.post(
        "/api/entities/resident-alice/photos",
        files={"file": ("alice.png", _png((90, 90, 220)), "image/png")},
        data={"name": "Alice", "entity_type": "resident"},
    )
    assert response.status_code == 200, response.text

    adapter = client.app.state.event_service.face_recognition
    assert "resident-alice" not in adapter.gallery
    assert response.json()["enrolled_photos"] == ["/media/entities/resident-alice/alice.png"]


# TR-15 / AC2 — one resolver backs both the matcher and the served media URL.
def test_shared_reference_resolver_matches_served_media_url(tmp_path: Path) -> None:
    media_root = tmp_path / "data"
    target = media_root / "entities" / "pet-1" / "ref.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"reference")

    reference = "/media/entities/pet-1/ref.png"
    assert resolve_entity_reference(media_root, "pet-1", reference) == target
    assert reference_media_url(media_root, "pet-1", reference) == reference
    assert resolve_entity_reference(media_root, "pet-1", "../secret.png") is None
    assert reference_media_url(media_root, "pet-1", "../secret.png") is None
    assert reference_media_url(media_root, "pet-1", "/media/entities/pet-1/missing.png") is None


# TR-19 / AC1 — a face-gallery upload persists into the same catalog reference.
def test_face_gallery_upload_persists_into_catalog(client: TestClient) -> None:
    payload = b"fake-png-bytes-for-upload"
    data = {"resident_id": "alice"}
    first = client.post(
        "/api/settings/faces/upload",
        files={"file": ("alice.png", BytesIO(payload), "image/png")},
        data=data,
    )
    assert first.status_code == 200, first.text
    reference = "/media/faces/alice/alice.png"

    entity = client.get("/api/entities/alice").json()
    assert entity["enrolled_photos"] == [reference], entity

    again = client.post(
        "/api/settings/faces/upload",
        files={"file": ("alice.png", BytesIO(payload), "image/png")},
        data=data,
    )
    assert again.status_code == 200, again.text
    assert client.get("/api/entities/alice").json()["enrolled_photos"] == [reference]

    matcher = client.app.state.event_service.entity_matcher
    resident = next(item for item in matcher.residents if item.id == "alice")
    assert resident.enrolled_faces == [reference]
