"""Unit and integration tests for Lookout REST API web endpoints."""

import logging
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from lookout.adapters.ai_cascade import CascadeVisionAdapter
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.web.app import create_app
from lookout.config.schema import CameraConfig, LookoutConfig, ResidentConfig, StorageConfig
from lookout.domain.models import (
    BoundingBox,
    CameraEvent,
    DetectionMetrics,
    EventCategory,
    InferenceProvenance,
    ThreatLevel,
)


@pytest.fixture
def test_config(tmp_path: Path) -> LookoutConfig:
    """Provide a validated LookoutConfig with temporary storage."""
    return LookoutConfig(
        system_name="Test Lookout",
        storage=StorageConfig(base_path=str(tmp_path / "data")),
        cameras=[
            CameraConfig(
                id="front-porch",
                name="Front Porch",
                stream_url="rtsp://localhost:8554/front_porch",
            ),
            CameraConfig(
                id="backyard",
                name="Backyard",
                stream_url="rtsp://localhost:8554/backyard",
            ),
        ],
    )


@pytest.fixture
def seeded_repo() -> InMemoryEventRepository:
    """Provide an in-memory repository seeded with test domain events."""
    repo = InMemoryEventRepository()
    now = datetime.now(UTC)

    event1 = CameraEvent(
        id="event-1",
        camera_id="front-porch",
        timestamp=now,
        category=EventCategory.COURIER_DELIVERY,
        threat_level=ThreatLevel.LOW,
        summary="Courier delivery at front porch",
        metrics=DetectionMetrics(
            confidence=0.92,
            bounding_boxes=[BoundingBox("courier", 0.92, 0.2, 0.2, 0.8, 0.8)],
            audio_decibels=-12.5,
            total_latency_ms=180.0,
        ),
        provenance=[
            InferenceProvenance(
                provider="ollama",
                model_name="moondream",
                latency_ms=150.0,
                confidence=0.92,
            )
        ],
    )

    event2 = CameraEvent(
        id="event-2",
        camera_id="backyard",
        timestamp=now,
        category=EventCategory.KNOWN_PET,
        threat_level=ThreatLevel.INFO,
        summary="Mochi roaming in backyard",
        metrics=DetectionMetrics(
            confidence=0.88,
            bounding_boxes=[BoundingBox("dog", 0.88, 0.1, 0.3, 0.5, 0.7)],
            audio_decibels=-24.0,
            total_latency_ms=90.0,
        ),
        provenance=[
            InferenceProvenance(
                provider="local_edge",
                model_name="local-edge-vision-cpu",
                latency_ms=85.0,
                confidence=0.88,
            )
        ],
    )

    repo._events["event-1"] = event1
    repo._events["event-2"] = event2
    return repo


@pytest.fixture
def client(test_config: LookoutConfig, seeded_repo: InMemoryEventRepository) -> TestClient:
    """Provide a TestClient instance with seeded repository and configuration."""
    vision = CascadeVisionAdapter()
    app = create_app(
        config=test_config,
        repository=seeded_repo,
        vision_adapter=vision,
    )
    return TestClient(app)


def test_list_events_endpoint_returns_json_list(client: TestClient) -> None:
    """TR-1: Verify GET /api/events returns list of events and total count."""
    response = client.get("/api/events")
    assert response.status_code == 200 and len(response.json()["events"]) == 2


def test_list_events_filtering_by_camera_and_category(client: TestClient) -> None:
    """TR-2: Verify GET /api/events filters correctly by camera_id."""
    response = client.get("/api/events?camera_id=front-porch")
    assert response.status_code == 200
    data = response.json()
    assert all(e["camera_id"] == "front-porch" for e in data["events"])
    assert len(data["events"]) == 1


def test_get_single_event_by_id(client: TestClient) -> None:
    """TR-3: Verify GET /api/events/{event_id} returns single event details."""
    response = client.get("/api/events/event-1")
    assert response.status_code == 200 and response.json()["id"] == "event-1"


def test_get_missing_event_returns_404(client: TestClient) -> None:
    """TR-4: Verify GET /api/events/missing returns 404 Not Found."""
    response = client.get("/api/events/non-existent-event")
    assert response.status_code == 404


def test_delete_event_endpoint(client: TestClient) -> None:
    """TR-5: Verify DELETE /api/events/{event_id} removes event."""
    response = client.delete("/api/events/event-2")
    assert response.status_code == 200 and response.json()["deleted"] is True

    # Confirm deletion
    get_res = client.get("/api/events/event-2")
    assert get_res.status_code == 404


def test_list_cameras_endpoint(client: TestClient) -> None:
    """TR-6: Verify GET /api/cameras returns configured cameras."""
    response = client.get("/api/cameras")
    assert response.status_code == 200
    assert len(response.json()["cameras"]) >= 1


def test_runtime_ai_mode_get_and_post_toggle(client: TestClient) -> None:
    """TR-7: Verify GET and POST /api/settings/ai-mode dynamically switches runtime AI cascade."""
    # Check default
    res_get = client.get("/api/settings/ai-mode")
    assert res_get.status_code == 200

    # Toggle to local_only
    res_post = client.post("/api/settings/ai-mode", json={"mode": "local_only"})
    assert res_post.status_code == 200
    assert res_post.json()["active_mode"] == "local_only"

    # Verify query reflects new mode
    res_verify = client.get("/api/settings/ai-mode")
    assert res_verify.status_code == 200
    assert res_verify.json()["active_mode"] == "local_only"


def test_face_gallery_upload_and_list(client: TestClient) -> None:
    """TR-8: Verify face upload and face gallery listing."""
    file_content = b"fake-jpg-binary-content-for-testing"
    files = {"file": ("alice_test.jpg", BytesIO(file_content), "image/jpeg")}
    data = {"resident_id": "alice"}

    upload_res = client.post("/api/settings/faces/upload", files=files, data=data)
    assert upload_res.status_code == 200

    list_res = client.get("/api/settings/faces")
    assert list_res.status_code == 200
    data = list_res.json()
    assert "alice_test.jpg" in [f["filename"] for f in data["faces"]]


def test_entities_api_endpoints_crud(client: TestClient) -> None:
    """TR-23: Verify entities CRUD endpoints."""
    create_res = client.post(
        "/api/entities",
        json={
            "id": "civic-test-1",
            "name": "Silver Honda Civic",
            "entity_type": "vehicle",
            "attributes": {"color": "silver", "make": "Honda", "model": "Civic"},
        },
    )
    assert create_res.status_code == 200

    response = client.get("/api/entities")
    assert response.status_code == 200 and len(response.json()["entities"]) >= 1
    assert any(e["id"] == "civic-test-1" for e in response.json()["entities"])

    get_res = client.get("/api/entities/civic-test-1")
    assert get_res.status_code == 200
    assert get_res.json()["name"] == "Silver Honda Civic"

    del_res = client.delete("/api/entities/civic-test-1")
    assert del_res.status_code == 200


def test_entities_emoji_crud_and_update(client: TestClient) -> None:
    """TR-5 (AC1/AC2/AC7): POST/GET/upsert round trip with a settable emoji."""
    create_res = client.post(
        "/api/entities",
        json={
            "id": "pet-emoji-1",
            "name": "Mochi",
            "entity_type": "pet",
            "species": "dog",
            "emoji": "🐕",
        },
    )
    assert create_res.status_code == 200

    get_res = client.get("/api/entities/pet-emoji-1")
    assert get_res.status_code == 200
    assert get_res.json()["name"] == "Mochi"
    assert get_res.json()["emoji"] == "🐕"

    before_len = len(client.get("/api/entities").json()["entities"])

    update_res = client.post(
        "/api/entities",
        json={
            "id": "pet-emoji-1",
            "name": "Mochi Jr",
            "entity_type": "pet",
            "species": "dog",
            "emoji": "🦮",
        },
    )
    assert update_res.status_code == 200

    updated = client.get("/api/entities/pet-emoji-1").json()
    assert updated["name"] == "Mochi Jr"
    assert updated["emoji"] == "🦮"

    after = client.get("/api/entities").json()["entities"]
    assert len(after) == before_len
    assert sum(1 for e in after if e["id"] == "pet-emoji-1") == 1

    # The upsert replaces (never appends to) the in-memory and matcher stores.
    assert set(client.app.state.custom_entities) == {"pet-emoji-1"}
    matcher = client.app.state.event_service.entity_matcher
    if matcher is not None:
        assert sum(1 for p in matcher.pets if p.id == "pet-emoji-1") == 1

    del_res = client.delete("/api/entities/pet-emoji-1")
    assert del_res.status_code == 200


def test_list_entities_emits_emoji_for_all_sources(client: TestClient) -> None:
    """TR-9 (AC2/AC3): every listed entity exposes a resolved, non-null emoji."""
    config = client.app.state.config
    assert config is not None
    config.residents.append(ResidentConfig(id="res-config-1", name="Config Resident"))

    # Posting a pending entity with an emoji also persists it in members_repo.
    create_res = client.post(
        "/api/entities",
        json={
            "id": "member-emoji-1",
            "name": "Cat",
            "entity_type": "pet",
            "species": "cat",
            "emoji": "🐈",
        },
    )
    assert create_res.status_code == 200

    # A runtime-only custom entity carrying an explicit emoji (no member row).
    client.app.state.custom_entities["custom-emoji-1"] = {
        "id": "custom-emoji-1",
        "name": "Custom Fox",
        "entity_type": "pet",
        "species": "fox",
        "attributes": {},
        "enrolled_photos": [],
        "enrolled_faces": [],
        "emoji": "🦊",
    }

    res = client.get("/api/entities")
    assert res.status_code == 200
    entities = res.json()["entities"]
    assert entities
    assert all(e.get("emoji") for e in entities), "every entity must emit a non-null emoji"

    by_id = {e["id"]: e for e in entities}
    assert by_id["res-config-1"]["emoji"] == "👤"
    assert by_id["member-emoji-1"]["emoji"] == "🐈"
    assert by_id["custom-emoji-1"]["emoji"] == "🦊"


def test_enrich_event_endpoint(client: TestClient) -> None:
    """Verify POST /api/events/{event_id}/enrich runs Pass 2 without false positives."""
    sample_frames = [
        "dog pet squatting elimination lawn",
        "dog pet squatting elimination lawn",
    ]
    response = client.post(
        "/api/events/event-2/enrich",
        json={"frames": sample_frames},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "event-2"
    # A bare box carries no pose evidence, so the event stays a known pet.
    assert data["category"] == "known_pet"
    assert data["metadata"]["sustained_elimination"] is False

    res_404 = client.post("/api/events/non-existent-event/enrich", json={"frames": []})
    assert res_404.status_code == 404


def test_enrich_event_endpoint_second_pass(client: TestClient) -> None:
    """TR-12: Verify POST /api/events/{event_id}/enrich second pass returns enriched fields."""
    sample_frames = [
        "dog pet squatting elimination lawn",
        "dog pet squatting elimination lawn",
    ]
    response = client.post(
        "/api/events/event-2/enrich",
        json={"frames": sample_frames},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "event-2"
    # Enriched fields present in body; cue-free frames never confirm elimination.
    assert "metadata" in data
    assert data["metadata"].get("sustained_elimination") is False
    assert data["category"] == "known_pet"


def test_enrich_event_endpoint_confirmed_stub_classifier(
    test_config: LookoutConfig, seeded_repo: InMemoryEventRepository
) -> None:
    """A confirmed structured stub classifier can promote the event in Pass 2."""
    from lookout.adapters.light_ml import LightMLObjectDetector, PostureResult
    from lookout.domain.service import EventProcessingService

    class ConfirmedClassifier:
        def classify_posture(self, _box, _evidence=None):
            return PostureResult(
                is_elimination=True,
                posture="squatting",
                confidence=0.9,
                telemetry={
                    "source": "keypoints",
                    "reason": "confirmed_keypoints",
                    "confirmed": True,
                },
                source="keypoints",
                reason="confirmed_keypoints",
                confirmed=True,
            )

    service = EventProcessingService(
        repository=seeded_repo,
        light_ml_detector=LightMLObjectDetector(pet_classifier=ConfirmedClassifier()),
        pet_classifier=ConfirmedClassifier(),
        config=test_config,
    )
    app = create_app(config=test_config, repository=seeded_repo, event_service=service)
    with TestClient(app) as stub_client:
        response = stub_client.post(
            "/api/events/event-2/enrich",
            json={"frames": ["dog pet f1", "dog pet f2", "dog pet f3"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["category"] == "pet_elimination"
    assert data["metadata"]["sustained_elimination"] is True


def test_entity_photo_upload_and_delete(client: TestClient) -> None:
    """Verify entity photo upload and deletion with valid extensions."""
    file_bytes = b"fake-entity-photo-content"
    files = {"file": ("corgi.png", BytesIO(file_bytes), "image/png")}

    res = client.post("/api/entities/pet-corgi/photos", files=files)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["filename"] == "corgi.png"
    assert data["path"] == "/media/entities/pet-corgi/corgi.png"

    # Delete the photo
    del_res = client.delete("/api/entities/pet-corgi/photos/corgi.png")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True

    # Deleting again returns 404
    del_404 = client.delete("/api/entities/pet-corgi/photos/corgi.png")
    assert del_404.status_code == 404


def test_entity_photo_upload_disallowed_extension(client: TestClient) -> None:
    """Verify entity photo upload rejects disallowed file extensions with 400."""
    disallowed_files = [
        ("malicious.sh", b"echo evil", "text/plain"),
        ("script.py", b"print('hack')", "text/x-python"),
        ("binary.exe", b"\x00\x01\x02", "application/octet-stream"),
        ("noextension", b"some content", "application/octet-stream"),
    ]

    for fname, content, mtype in disallowed_files:
        files = {"file": (fname, BytesIO(content), mtype)}
        res = client.post("/api/entities/pet-corgi/photos", files=files)
        assert res.status_code == 400, f"Expected 400 for {fname}, got {res.status_code}"
        assert "Unsupported file extension" in res.json()["detail"]


def test_entity_photo_upload_size_limit_exceeded(client: TestClient) -> None:
    """Verify entity photo upload rejects files exceeding 15MB with 413."""
    oversized_bytes = b"X" * (15 * 1024 * 1024 + 1024)
    files = {"file": ("giant_photo.jpg", BytesIO(oversized_bytes), "image/jpeg")}

    res = client.post("/api/entities/pet-corgi/photos", files=files)
    assert res.status_code == 413
    assert "File too large. Max size is 15MB." in res.json()["detail"]


@pytest.mark.asyncio
async def test_on_clip_ready_strips_binary_clip_frame_samples_for_sqlite_and_sse(
    tmp_path: Path,
) -> None:
    """Verify _on_clip_ready persists media_uri to SQLite even with binary clip_frame_samples."""
    from lookout.adapters.sqlite.repository import SqliteEventRepository

    db_path = tmp_path / "lookout.db"
    cfg = LookoutConfig(
        system_name="Test Lookout",
        storage=StorageConfig(base_path=str(tmp_path), database_path=str(db_path)),
        cameras=[
            CameraConfig(
                id="front-porch",
                name="Front Porch",
                stream_url="rtsp://localhost:8554/front_porch",
            ),
        ],
    )
    repo = SqliteEventRepository(db_path=str(db_path))
    app = create_app(config=cfg, repository=repo)

    svc = app.state.event_service
    evt = await svc.ingest_raw_event(
        "front-porch",
        {"metadata": {"trigger": "motion"}, "snapshot_uri": "/media/events/snap.jpg"},
    )
    evt.media_uri = f"/media/events/front-porch_{evt.id}.mp4"
    evt.metadata["clip_frame_samples"] = [b"\xff\xd8\xff\xe0fake-jpeg-bytes\xff\xd9"]

    q = await app.state.broadcast_hub.subscribe()
    await app.state.on_clip_ready(evt)

    saved = await repo.get_by_id(evt.id)
    assert saved is not None
    assert saved.media_uri == f"/media/events/front-porch_{evt.id}.mp4"
    assert "clip_frame_samples" not in saved.metadata
    assert saved.metadata.get("clip_frame_samples_count") == 1
    assert not q.empty()


def test_events_api_preserves_contract_and_exposes_abstain_reason(
    client: TestClient, seeded_repo: InMemoryEventRepository
) -> None:
    """TR-23 (AC8): abstained events keep the API contract with additive metadata."""
    seeded_repo._events["event-abstain"] = CameraEvent(
        id="event-abstain",
        camera_id="front-porch",
        timestamp=datetime.now(UTC),
        category=EventCategory.ABSTAINED,
        threat_level=ThreatLevel.INFO,
        summary="Unclassified activity on camera front-porch",
        metadata={"abstain_reason": "unmapped_label"},
    )

    response = client.get("/api/events")
    assert response.status_code == 200
    entry = next(event for event in response.json()["events"] if event["id"] == "event-abstain")
    for key in (
        "id",
        "camera_id",
        "timestamp",
        "category",
        "threat_level",
        "summary",
        "metrics",
        "provenance",
        "matched_entities",
        "metadata",
    ):
        assert key in entry
    assert entry["category"] == "abstained"
    assert entry["metadata"]["abstain_reason"] == "unmapped_label"


def test_camera_settings_patch_persists_detection_fields() -> None:
    """TR-12: detection settings PATCH persists values and clears on explicit null."""
    cfg = LookoutConfig(
        cameras=[CameraConfig(id="front-door", name="Door", stream_url="rtsp://x/front")]
    )
    app = create_app(config=cfg, repository=InMemoryEventRepository())
    client = TestClient(app)

    response = client.patch(
        "/api/cameras/front-door/settings",
        json={
            "detection_mode": "both",
            "detection_interval_seconds": 6.0,
            "detection_cooldown_seconds": 45.0,
            "detection_clip_seconds": 12.0,
            "detection_ai_enabled": False,
        },
    )
    assert response.status_code == 200, response.text
    camera = app.state.config.cameras[0]
    assert camera.detection_mode == "both"
    assert camera.detection_interval_seconds == 6.0
    assert camera.detection_cooldown_seconds == 45.0
    assert camera.detection_clip_seconds == 12.0
    assert camera.detection_ai_enabled is False

    cleared = client.patch(
        "/api/cameras/front-door/settings",
        json={
            "detection_mode": None,
            "detection_cooldown_seconds": None,
            "detection_clip_seconds": None,
        },
    )
    assert cleared.status_code == 200, cleared.text
    camera = app.state.config.cameras[0]
    assert camera.detection_mode is None
    assert camera.detection_cooldown_seconds is None
    assert camera.detection_clip_seconds is None


def test_cameras_endpoint_merges_runtime_health(client: TestClient) -> None:
    """TR-12: the camera card carries allowlisted per-camera health only."""
    client.app.state.runtime_health_snapshot = {
        "cameras": {
            "front-porch": {
                "last_event_at": "2026-12-10T06:00:00+00:00",
                "last_event_age_seconds": 300.0,
                "consecutive_failures": 2,
                "retry_after_seconds": 30.0,
                "backoff_active": True,
                "silent": False,
                "status": "degraded",
                "error": "token=SECRET",
            }
        }
    }
    response = client.get("/api/cameras")

    assert response.status_code == 200
    cards = {card["id"]: card for card in response.json()["cameras"]}
    health = cards["front-porch"]["health"]
    assert health["backoff_active"] is True
    assert health["last_event_age_seconds"] == 300.0
    assert "error" not in health
    assert "SECRET" not in str(health)


@respx.mock
def test_setup_test_ai_reports_http_error_for_4xx(client: TestClient) -> None:
    """TR-13: a 4xx provider response is an error, not a validated success."""
    route = respx.get("https://api.opencode.ai/v1/models").mock(return_value=httpx.Response(404))
    response = client.post(
        "/api/setup/test-ai",
        json={"provider": "opencode", "api_key": "test-key"},
    )

    assert route.called
    body = response.json()
    assert body["status"] == "error"
    assert "404" in body["message"]


def test_setup_test_ai_rejects_unknown_provider(client: TestClient) -> None:
    """TR-14: an unknown provider is never reported as accepted."""
    response = client.post("/api/setup/test-ai", json={"provider": "nonsense"})

    body = response.json()
    assert body["status"] == "error"
    assert "nonsense" in body["message"]


def test_setup_test_ai_probes_local_edge_model(client: TestClient) -> None:
    """TR-15: local_edge reports a missing model instead of lying; mock stays ok."""
    missing = client.post(
        "/api/setup/test-ai",
        json={"provider": "local_edge", "model": "definitely-missing-198.onnx"},
    )
    body = missing.json()
    assert body["status"] == "error"
    assert "model" in body["message"].lower()

    mock = client.post("/api/setup/test-ai", json={"provider": "mock"})
    assert mock.json()["status"] == "ok"


def _write_incompatible_config(tmp_path: Path) -> Path:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "system_name: Lookout\n"
        "future_field: true\n"
        "notification_targets:\n"
        "- name: ntfy-cameras\n"
        "  target_type: ntfy\n"
        "  destination: http://ntfy.local:8089/cameras\n",
        encoding="utf-8",
    )
    return config_path


def test_startup_load_error_logs_fields_and_health_is_degraded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """TR-8: an incompatible config yields a degraded, named health payload."""
    caplog.set_level(logging.ERROR)
    config_path = _write_incompatible_config(tmp_path)
    app = create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )
    health = TestClient(app).get("/health")

    assert health.status_code == 200
    assert health.json()["status"] == "degraded"
    assert "config_load_failed:future_field" in health.json()["reasons"]


def test_startup_load_error_log_contains_path_and_field_without_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """TR-9: the startup ERROR names the file and field without echoing values."""
    caplog.set_level(logging.ERROR)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "system_name: Lookout\nfuture_field: SECRET-VALUE\n",
        encoding="utf-8",
    )
    create_app(
        config=None,
        repository=InMemoryEventRepository(),
        config_path=config_path,
    )

    assert str(config_path) in caplog.text
    assert "future_field" in caplog.text
    assert "SECRET-VALUE" not in caplog.text


def test_health_marks_unsupported_notification_target_degraded() -> None:
    """TR-10: an enabled webhook target is visible as a degraded reason."""
    config = LookoutConfig(
        cameras=[CameraConfig(id="door", name="Door", stream_url="rtsp://example/door")],
        notification_targets=[
            {
                "name": "home-assistant-webhook",
                "target_type": "webhook",
                "destination": "http://localhost:8080/webhook",
            }
        ],
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    body = TestClient(app).get("/health").json()

    assert "notification_target_unsupported:home-assistant-webhook" in body["reasons"]
    assert body["checks"]["notifications"]["ok"] is False


def test_settings_audio_reports_unavailable_capability(tmp_path: Path) -> None:
    """TR-14 (AC3): the capability endpoint reports the missing model honestly."""
    from lookout.config.schema import AudioClassifierConfig

    config = LookoutConfig(
        storage=StorageConfig(base_path=str(tmp_path / "data")),
        audio_classifier=AudioClassifierConfig(model_path="models/yamnet.onnx"),
    )
    app = create_app(config=config, repository=InMemoryEventRepository())
    with TestClient(app) as client:
        response = client.get("/api/settings/audio")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"]["available"] is False
    assert payload["status"]["reason"] == "model_not_found"
    assert payload["config"]["model_path"] == "models/yamnet.onnx"


def test_serialize_event_does_not_fabricate_missing_snapshot_url() -> None:
    """TR-3: serializer must not invent a missing snapshot URL."""
    from lookout.adapters.web.serialization import serialize_event

    event = CameraEvent(
        id="e1",
        camera_id="backyard",
        timestamp=datetime.now(UTC),
        category=EventCategory.UNKNOWN_VISITOR,
        threat_level=ThreatLevel.LOW,
        summary="x",
        media_uri="/media/events/backyard_1.mp4",
        snapshot_uri=None,
    )

    data = serialize_event(event)

    assert data["snapshot_uri"] is None
    assert data["snapshot_url"] is None
    assert data["media_uri"] == "/media/events/backyard_1.mp4"
    assert "/media/backyard/e1.jpg" not in str(data)
