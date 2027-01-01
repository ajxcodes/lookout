"""Reference-photo re-identification for saved pets and vehicles (issue #259)."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pydantic import ValidationError

from lookout.adapters.entity_matcher import EntityCatalogMatcher
from lookout.adapters.light_ml import LightMLObjectDetector
from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.photo_recognition import (
    _NIGHT_LUMA_MAX,
    PhotoRecognitionAdapter,
    _is_achromatic,
    _mean_luma,
    _mean_saturation,
)
from lookout.adapters.sqlite.members import HouseholdMember, HouseholdMembersRepository
from lookout.adapters.web.app import create_app
from lookout.adapters.web.routes.entities import hydrate_entity_matcher_from_members
from lookout.config.schema import (
    EntityMatchingConfig,
    LookoutConfig,
    PetConfig,
    StorageConfig,
    VehicleConfig,
)
from lookout.domain.models import BoundingBox, EventCategory
from lookout.domain.service import EventProcessingService
from lookout.domain.story import TimedFrame, build_tracks, summarize_story

CAR_BOX = BoundingBox("car", 0.92, 0.05, 0.05, 0.55, 0.55)
DOG_BOX = BoundingBox("dog", 0.92, 0.05, 0.05, 0.55, 0.55)
PERSON_BOX = BoundingBox("person", 0.92, 0.05, 0.05, 0.55, 0.55)


def _png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _render_vehicle(body: tuple[int, int, int], accent: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 80, 200, 165], fill=body)
    draw.rectangle([65, 92, 155, 128], fill=accent)
    draw.ellipse([45, 150, 85, 190], fill=(25, 25, 25))
    draw.ellipse([140, 150, 180, 190], fill=(25, 25, 25))
    return image


def _render_pet(
    body: tuple[int, int, int],
    accent: tuple[int, int, int],
    layout: str = "corgi",
) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    if layout == "corgi":
        draw.ellipse([35, 105, 185, 190], fill=body)
        draw.ellipse([55, 50, 125, 120], fill=body)
        draw.polygon([(62, 60), (78, 26), (96, 56)], fill=accent)
        draw.polygon([(92, 56), (112, 26), (120, 62)], fill=accent)
        draw.ellipse([155, 120, 190, 160], fill=accent)
    elif layout == "hound":
        draw.ellipse([15, 95, 205, 205], fill=body)
        draw.ellipse([70, 45, 130, 115], fill=body)
        draw.ellipse([45, 55, 75, 110], fill=accent)
        draw.ellipse([125, 55, 155, 110], fill=accent)
        draw.rectangle([185, 115, 210, 150], fill=accent)
    else:
        draw.rectangle([45, 100, 175, 185], fill=body)
        draw.rectangle([65, 30, 135, 100], fill=body)
        draw.polygon([(65, 40), (78, 5), (95, 38)], fill=accent)
        draw.polygon([(105, 38), (122, 5), (135, 40)], fill=accent)
        draw.ellipse([140, 130, 180, 170], fill=accent)
    return image


SILVER = _render_vehicle((120, 128, 140), (40, 70, 130))
RED = _render_vehicle((180, 30, 30), (240, 220, 180))
MOCHI = _render_pet((160, 100, 45), (240, 220, 180), "corgi")
REX = _render_pet((35, 35, 35), (200, 200, 200), "hound")
THIRD_DOG = _render_pet((40, 150, 70), (250, 240, 50), "terrier")


def _frame_with(*, reference: Image.Image, box: BoundingBox = CAR_BOX) -> bytes:
    frame = Image.new("RGB", (440, 440), (245, 246, 248))
    frame.paste(reference, (int(box.x_min * 440), int(box.y_min * 440)))
    buffer = BytesIO()
    frame.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def _two_box_frame(left: Image.Image, right: Image.Image) -> bytes:
    frame = Image.new("RGB", (440, 440), (245, 246, 248))
    frame.paste(left, (0, 0))
    frame.paste(right, (220, 0))
    buffer = BytesIO()
    frame.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def _write_ref(root: Path, entity_id: str, filename: str, payload: bytes) -> str:
    target = root / "entities" / entity_id / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return f"/media/entities/{entity_id}/{filename}"


def _vehicle(entity_id: str, name: str, photo: str | None) -> VehicleConfig:
    return VehicleConfig(
        id=entity_id,
        name=name,
        color="silver",
        enrolled_photos=[photo] if photo else [],
    )


def _pet(entity_id: str, name: str, photo: str | None) -> PetConfig:
    return PetConfig(
        id=entity_id,
        name=name,
        species="dog",
        enrolled_photos=[photo] if photo else [],
    )


class _UnavailableBackend:
    name = "unavailable"
    available = False
    unavailable_reason = "no embedding model configured"

    def describe(self, _image: object) -> None:
        return None


class _SingleBoxDetector:
    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect_objects(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return list(self.boxes), 1.0


class _StubOnnx:
    available = True
    unavailable_reason = None

    def __init__(self, boxes: list[BoundingBox]) -> None:
        self.boxes = boxes

    def detect(self, _frame: bytes) -> tuple[list[BoundingBox], float]:
        return list(self.boxes), 1.0


@pytest.fixture
def test_config(tmp_path: Path) -> LookoutConfig:
    return LookoutConfig(
        system_name="Photo Test",
        storage=StorageConfig(
            base_path=str(tmp_path / "data"),
            database_path=":memory:",
        ),
    )


@pytest.fixture
def client(test_config: LookoutConfig) -> TestClient:
    with TestClient(create_app(config=test_config)) as test_client:
        yield test_client


def _create_entity(client: TestClient, entity_id: str, name: str, entity_type: str) -> None:
    response = client.post(
        "/api/entities",
        json={"id": entity_id, "name": name, "entity_type": entity_type},
    )
    assert response.status_code == 200, response.text


# TR-1 / AC5 — the policy value is exposed and bounded.
def test_entity_matching_config_exposes_photo_threshold() -> None:
    assert EntityMatchingConfig().photo_similarity_threshold == 0.85
    assert LookoutConfig().entity_matching.photo_similarity_threshold == 0.85
    with pytest.raises(ValidationError):
        EntityMatchingConfig(photo_similarity_threshold=1.1)


# TR-2 / AC1 — vehicle upload persists, is served, and reaches the repository.
@pytest.mark.asyncio
async def test_settings_upload_persists_and_serves_vehicle_photo(
    client: TestClient, tmp_path: Path
) -> None:
    _create_entity(client, "vehicle-silver", "Silver Sedan", "vehicle")
    payload = _png(SILVER)
    uploaded = client.post(
        "/api/entities/vehicle-silver/photos",
        files={"file": ("ref.png", payload, "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["path"] == "/media/entities/vehicle-silver/ref.png"

    entity = client.get("/api/entities/vehicle-silver").json()
    assert entity["enrolled_photos"] == ["/media/entities/vehicle-silver/ref.png"]
    served = client.get("/media/entities/vehicle-silver/ref.png")
    assert served.status_code == 200
    assert served.content == payload

    member = await client.app.state.members_repo.get_by_id("vehicle-silver")
    assert member is not None
    assert member.enrolled_faces == ["/media/entities/vehicle-silver/ref.png"]


# TR-3 / AC1 — pet upload and remove round-trip.
@pytest.mark.asyncio
async def test_settings_upload_and_remove_pet_photo(client: TestClient) -> None:
    _create_entity(client, "pet-mochi", "Mochi", "pet")
    payload = _png(MOCHI)
    uploaded = client.post(
        "/api/entities/pet-mochi/photos",
        files={"file": ("ref.png", payload, "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert client.get("/api/entities/pet-mochi").json()["enrolled_photos"] == [
        "/media/entities/pet-mochi/ref.png"
    ]

    removed = client.delete("/api/entities/pet-mochi/photos/ref.png")
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True
    assert client.get("/api/entities/pet-mochi").json()["enrolled_photos"] == []
    assert client.get("/media/entities/pet-mochi/ref.png").status_code == 404
    assert client.delete("/api/entities/pet-mochi/photos/ref.png").status_code == 404

    members = await client.app.state.members_repo.list_members()
    mochi = next(member for member in members if member.id == "pet-mochi")
    assert mochi.enrolled_faces == []


# TR-4 / AC2 — an enrolled photo names the same vehicle.
def test_enrolled_vehicle_photo_matches_same_vehicle(tmp_path: Path) -> None:
    photo = _write_ref(tmp_path / "data", "vehicle-silver", "ref.png", _png(SILVER))
    adapter = PhotoRecognitionAdapter(tmp_path / "data")
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", photo)],
        photo_matcher=adapter,
    )

    annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=SILVER)
    )

    assert matched == ["Silver Sedan"]
    assert vehicle_id == "vehicle-silver"
    assert annotated[0].entity_name == "Silver Sedan"


# TR-5 / AC4 — a different vehicle stays unknown.
def test_different_vehicle_photo_stays_unknown(tmp_path: Path) -> None:
    photo = _write_ref(tmp_path / "data", "vehicle-silver", "ref.png", _png(SILVER))
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", photo)],
        photo_matcher=PhotoRecognitionAdapter(tmp_path / "data"),
    )

    _annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=RED)
    )

    assert matched == []
    assert vehicle_id is None


# TR-6 / AC3 — two enrolled vehicles are distinguished per box.
def test_multiple_enrolled_vehicles_are_distinguished_by_box(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    red = _write_ref(root, "vehicle-red", "ref.png", _png(RED))
    matcher = EntityCatalogMatcher(
        vehicles=[
            _vehicle("vehicle-silver", "Silver Sedan", silver),
            _vehicle("vehicle-red", "Red Pickup", red),
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )
    left = BoundingBox("car", 0.9, 0.0, 0.0, 0.5, 0.5)
    right = BoundingBox("car", 0.9, 0.5, 0.0, 1.0, 0.5)

    annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [left, right], frame_bytes=_two_box_frame(SILVER, RED)
    )

    assert [box.entity_id for box in annotated] == ["vehicle-silver", "vehicle-red"]
    assert matched == ["Silver Sedan", "Red Pickup"]
    assert vehicle_id in {"vehicle-silver", "vehicle-red"}


# TR-7 / AC3 — identical references are ambiguous, not a guess.
def test_ambiguous_reference_photos_stay_unknown(tmp_path: Path) -> None:
    root = tmp_path / "data"
    red = _write_ref(root, "vehicle-red", "ref.png", _png(RED))
    matcher = EntityCatalogMatcher(
        vehicles=[
            _vehicle("vehicle-red", "Red Pickup", red),
            _vehicle("vehicle-red-copy", "Other Red Pickup", red),
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    _annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=RED)
    )

    assert matched == []
    assert vehicle_id is None


# TR-8 / AC3 — a score below the adapter floor is not a candidate.
def test_similarity_below_threshold_stays_unknown(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    adapter = PhotoRecognitionAdapter(root, min_similarity=0.99)
    vehicles = [_vehicle("vehicle-silver", "Silver Sedan", silver)]
    different = _frame_with(reference=RED)

    assert adapter.match_boxes([CAR_BOX], ["vehicle"], different, pets=[], vehicles=vehicles) == {}
    matcher = EntityCatalogMatcher(vehicles=vehicles, photo_matcher=adapter)
    assert matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=different)[1] == []


# TR-9 / AC3 — an unavailable model degrades to unknown.
def test_unavailable_photo_backend_resolves_unknown(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    adapter = PhotoRecognitionAdapter(root, backend=_UnavailableBackend())
    vehicles = [_vehicle("vehicle-silver", "Silver Sedan", silver)]
    matching_frame = _frame_with(reference=SILVER)

    assert adapter.available is False
    assert (
        adapter.match_boxes([CAR_BOX], ["vehicle"], matching_frame, pets=[], vehicles=vehicles)
        == {}
    )
    matcher = EntityCatalogMatcher(vehicles=vehicles, photo_matcher=adapter)
    assert matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=matching_frame)[1] == []


# TR-10 / AC3 — missing or unreadable references are skipped, never raised.
def test_missing_or_unreadable_reference_photo_resolves_unknown(tmp_path: Path) -> None:
    root = tmp_path / "data"
    unreadable = _write_ref(root, "vehicle-broken", "ref.png", b"not-an-image")
    adapter = PhotoRecognitionAdapter(root)
    frame = _frame_with(reference=SILVER)

    missing = _vehicle("vehicle-missing", "Missing", "/media/entities/vehicle-missing/none.png")
    broken = _vehicle("vehicle-broken", "Broken", unreadable)
    assert adapter.match_boxes([CAR_BOX], ["vehicle"], frame, pets=[], vehicles=[missing]) == {}
    assert adapter.match_boxes([CAR_BOX], ["vehicle"], frame, pets=[], vehicles=[broken]) == {}
    matcher = EntityCatalogMatcher(vehicles=[missing, broken], photo_matcher=adapter)
    assert matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=frame)[1] == []


# TR-11 / AC3 — an unreadable frame and a flat reference produce nothing.
def test_unreadable_frame_and_blank_reference_resolve_unknown(tmp_path: Path) -> None:
    root = tmp_path / "data"
    flat = Image.new("RGB", (220, 220), (128, 128, 128))
    flat_ref = _write_ref(root, "vehicle-flat", "ref.png", _png(flat))
    adapter = PhotoRecognitionAdapter(root)
    vehicles = [_vehicle("vehicle-flat", "Flat", flat_ref)]

    assert (
        adapter.match_boxes([CAR_BOX], ["vehicle"], b"not-an-image", pets=[], vehicles=vehicles)
        == {}
    )
    assert (
        adapter.match_boxes(
            [CAR_BOX],
            ["vehicle"],
            _frame_with(reference=flat),
            pets=[],
            vehicles=vehicles,
        )
        == {}
    )
    matcher = EntityCatalogMatcher(vehicles=vehicles, photo_matcher=adapter)
    assert (
        matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=_frame_with(reference=flat))[1]
        == []
    )


# TR-12 / AC4 — a person box is never scored against a vehicle.
def test_person_box_is_never_photo_matched_as_vehicle(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    adapter = PhotoRecognitionAdapter(root)

    assert (
        adapter.match_boxes(
            [PERSON_BOX],
            ["resident"],
            _frame_with(reference=SILVER),
            pets=[],
            vehicles=[_vehicle("vehicle-silver", "Silver Sedan", silver)],
        )
        == {}
    )


# TR-13 / AC4 — event copy follows the photo decision.
@pytest.mark.asyncio
async def test_photo_match_drives_known_vehicle_event_copy(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", silver)],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    def service() -> EventProcessingService:
        return EventProcessingService(
            repository=InMemoryEventRepository(),
            light_ml_detector=_SingleBoxDetector([CAR_BOX]),
            entity_matcher=matcher,
        )

    known = await service().ingest_raw_event(
        "cam1",
        {
            "image": _frame_with(reference=SILVER),
            "metadata": {"ai_tags": ["vehicle"]},
        },
    )
    assert known.category == EventCategory.VEHICLE
    assert known.matched_entities == ["Silver Sedan"]
    assert known.summary == "Detected Silver Sedan on camera cam1"

    unknown = await service().ingest_raw_event(
        "cam1",
        {
            "image": _frame_with(reference=RED),
            "metadata": {"ai_tags": ["vehicle"]},
        },
    )
    assert unknown.matched_entities == []
    assert unknown.summary == "Detected unknown vehicle (car) on camera cam1"


# TR-14 / AC4 — the timed story uses the same photo decision.
def test_photo_match_drives_story_narrative(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver = _write_ref(root, "vehicle-silver", "ref.png", _png(SILVER))
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", silver)],
        photo_matcher=PhotoRecognitionAdapter(root),
    )
    detector = LightMLObjectDetector(onnx=_StubOnnx([CAR_BOX]), entity_matcher=matcher)

    def story(frame: bytes) -> str:
        frames = [
            TimedFrame(datetime(2026, 1, 1, 12, 0, index, tzinfo=UTC), frame) for index in range(3)
        ]
        result = detector.analyze_timed_frames(frames)
        return summarize_story([], build_tracks(result.observations))

    known_story = story(_frame_with(reference=SILVER))
    assert "Silver Sedan the vehicle" in known_story

    unknown_story = story(_frame_with(reference=RED))
    assert "A vehicle" in unknown_story
    assert "Silver Sedan" not in unknown_story


# TR-15 / AC4 — a sole enrollment without a photo stays unknown.
def test_sole_enrollment_without_photo_stays_unknown(tmp_path: Path) -> None:
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", None)],
        photo_matcher=PhotoRecognitionAdapter(tmp_path / "data"),
    )

    _annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=SILVER)
    )

    assert matched == []
    assert vehicle_id is None


# TR-16 / AC1/AC3 — persisted pet/vehicle rows hydrate a fresh matcher.
@pytest.mark.asyncio
async def test_repo_enrollment_hydrates_matcher_after_restart(tmp_path: Path) -> None:
    repo = HouseholdMembersRepository(db_path=tmp_path / "members.db")
    await repo.save(
        HouseholdMember(
            id="vehicle-silver",
            name="Silver Sedan",
            member_type="vehicle",
            enrolled_faces=["/media/entities/vehicle-silver/ref.png"],
            attributes={"color": "silver", "emoji": "🚗"},
        )
    )
    await repo.save(
        HouseholdMember(
            id="pet-mochi",
            name="Mochi",
            member_type="pet",
            species="dog",
            enrolled_faces=["/media/entities/pet-mochi/ref.png"],
            attributes={"breed": "Corgi", "emoji": "🐶"},
        )
    )
    await repo.save(
        HouseholdMember(
            id="alvin",
            name="Alvin",
            member_type="resident",
            enrolled_faces=["/media/faces/alvin/face.png"],
        )
    )

    matcher = EntityCatalogMatcher()
    app = SimpleNamespace(
        state=SimpleNamespace(
            members_repo=repo,
            event_service=SimpleNamespace(entity_matcher=matcher),
        )
    )
    registered = await hydrate_entity_matcher_from_members(app)

    assert registered == 2
    assert [vehicle.id for vehicle in matcher.vehicles] == ["vehicle-silver"]
    assert matcher.vehicles[0].enrolled_photos == ["/media/entities/vehicle-silver/ref.png"]
    assert [pet.id for pet in matcher.pets] == ["pet-mochi"]
    assert matcher.pets[0].enrolled_photos == ["/media/entities/pet-mochi/ref.png"]
    assert matcher.residents == []


# TR-20 / AC3 — multiple pets are distinguished; a third dog stays unknown.
def test_multiple_enrolled_pets_are_distinguished_and_unknown_stays_unknown(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    mochi = _write_ref(root, "pet-mochi", "ref.png", _png(MOCHI))
    rex = _write_ref(root, "pet-rex", "ref.png", _png(REX))
    matcher = EntityCatalogMatcher(
        pets=[
            _pet("pet-mochi", "Mochi", mochi),
            _pet("pet-rex", "Rex", rex),
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )
    left = BoundingBox("dog", 0.9, 0.0, 0.0, 0.5, 0.5)
    right = BoundingBox("dog", 0.9, 0.5, 0.0, 1.0, 0.5)

    annotated, matched, _resident, pet_id, _vehicle = matcher.match_entities_for_boxes(
        [left, right], frame_bytes=_two_box_frame(MOCHI, REX)
    )
    assert [box.entity_id for box in annotated] == ["pet-mochi", "pet-rex"]
    assert matched == ["Mochi", "Rex"]
    assert pet_id in {"pet-mochi", "pet-rex"}

    _annotated, unknown_matched, _resident, unknown_pet_id, _vehicle = (
        matcher.match_entities_for_boxes([DOG_BOX], frame_bytes=_frame_with(reference=THIRD_DOG))
    )
    assert unknown_matched == []
    assert unknown_pet_id is None


# TR-1 / AC1, AC4 - achromatic IR query matches same-camera IR ref, not unrelated.
def test_achromatic_query_matches_desaturated_ir_reference_for_same_camera(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver_ir = SILVER.convert("L").convert("RGB")
    red_ir = RED.convert("L").convert("RGB")
    silver_ref = _write_ref(root, "vehicle-silver", "ref-ir.png", _png(silver_ir))
    red_ref = _write_ref(root, "vehicle-red", "ref-ir.png", _png(red_ir))
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[{"path": silver_ref, "camera_id": "backyard", "kind": "ir"}],
            ),
            VehicleConfig(
                id="vehicle-red",
                name="Red Pickup",
                enrolled_photos=[{"path": red_ref, "camera_id": "backyard", "kind": "ir"}],
            ),
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=silver_ir), camera_id="backyard"
    )

    assert matched == ["Silver Sedan"]
    assert vehicle_id == "vehicle-silver"
    assert annotated[0].entity_name == "Silver Sedan"

    _annotated, matched_other, _resident, _pet, other_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=red_ir), camera_id="backyard"
    )
    # The red IR crop should not match the silver sedan; it matches red pickup instead.
    assert "Silver Sedan" not in matched_other
    assert other_id != "vehicle-silver"


# TR-2 / AC2 - daylight colour matching is preserved when IR refs are added.
def test_color_query_still_matches_color_reference_when_ir_reference_added(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver_ir = SILVER.convert("L").convert("RGB")
    color_ref = _write_ref(root, "vehicle-silver", "ref-color.png", _png(SILVER))
    ir_ref = _write_ref(root, "vehicle-silver", "ref-ir.png", _png(silver_ir))
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[
                    {"path": color_ref, "camera_id": "front-door", "kind": "color"},
                    {"path": ir_ref, "camera_id": "backyard", "kind": "ir"},
                ],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=SILVER), camera_id="front-door"
    )

    assert matched == ["Silver Sedan"]
    assert vehicle_id == "vehicle-silver"
    assert annotated[0].entity_id == "vehicle-silver"


# TR-3 / AC3 - per-camera reference selection is honoured.
def test_per_camera_reference_selection_is_honoured(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver_ir = SILVER.convert("L").convert("RGB")
    backyard = _write_ref(root, "vehicle-silver", "backyard-ir.png", _png(silver_ir))
    front = _write_ref(root, "vehicle-silver", "front-color.png", _png(SILVER))
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[
                    {"path": backyard, "camera_id": "backyard", "kind": "ir"},
                    {"path": front, "camera_id": "front-door", "kind": "color"},
                ],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    backyard_match = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=silver_ir), camera_id="backyard"
    )
    front_miss = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=silver_ir), camera_id="front-door"
    )

    assert backyard_match[1] == ["Silver Sedan"]
    assert backyard_match[4] == "vehicle-silver"
    assert front_miss[1] == []
    assert front_miss[4] is None


# TR-4 / AC4 - different entity at night stays below threshold with explanation.
def test_different_entity_ir_crop_stays_below_threshold_with_explanation(tmp_path: Path) -> None:
    root = tmp_path / "data"
    silver_ir = SILVER.convert("L").convert("RGB")
    red_ir = RED.convert("L").convert("RGB")
    silver_ref = _write_ref(root, "vehicle-silver", "ref-ir.png", _png(silver_ir))
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[{"path": silver_ref, "camera_id": "backyard", "kind": "ir"}],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    result = matcher.match_entities_detailed(
        [CAR_BOX], frame_bytes=_frame_with(reference=red_ir), camera_id="backyard"
    )

    assert result.matched_names == []
    assert result.vehicle_id is None
    assert result.explanation is not None
    assert result.explanation.boxes
    box = result.explanation.boxes[0]
    assert box.status == "unknown"
    assert box.reason == "below_threshold"
    assert box.entity_name is None


# TR-5 - matcher forwards camera_id to photo matcher (duck-typed).
def test_matcher_forwards_camera_id_to_photo_matcher(tmp_path: Path) -> None:
    class _StubPhotoMatcher:
        min_similarity = 0.85
        available = True
        unavailable_reason = None

        def __init__(self) -> None:
            self.camera_ids: list[str | None] = []

        def match_boxes_detailed(
            self, boxes, box_types, frame_bytes, *, pets, vehicles, camera_id=None
        ):
            self.camera_ids.append(camera_id)
            return SimpleNamespace(matches={}, evaluated={})

    stub = _StubPhotoMatcher()
    matcher = EntityCatalogMatcher(
        vehicles=[_vehicle("vehicle-silver", "Silver Sedan", None)],
        photo_matcher=stub,
    )

    matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=b"not-empty", camera_id="backyard")
    matcher.match_entities_for_boxes([CAR_BOX], frame_bytes=b"not-empty")

    assert stub.camera_ids == ["backyard", None]


def _night_color(image: Image.Image) -> Image.Image:
    return image.point(lambda value: max(0, int(value * 0.12)))


def _render_truck(body: tuple[int, int, int], accent: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (220, 220), (232, 236, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle([10, 20, 90, 200], fill=body)
    draw.rectangle([100, 120, 210, 200], fill=accent)
    draw.ellipse([30, 170, 70, 210], fill=(25, 25, 25))
    draw.ellipse([150, 170, 190, 210], fill=(25, 25, 25))
    return image


# TR-5 / AC2 — documented night luminance classification.
def test_night_luma_threshold_classifies_dark_and_daylight_frames() -> None:
    night = _night_color(SILVER)
    daylight = SILVER

    assert _NIGHT_LUMA_MAX == 0.20
    assert _mean_luma(night) <= _NIGHT_LUMA_MAX
    assert _mean_saturation(night) > 0.08, "night fixture must stay chromatic"
    assert _is_achromatic(night) is True
    assert _mean_luma(daylight) > _NIGHT_LUMA_MAX
    assert _is_achromatic(daylight) is False


# TR-6 / AC2 — dark colour query matches same-camera night/IR ref at 0.85.
def test_dark_color_night_query_matches_night_reference_for_same_camera(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    night = _night_color(SILVER)
    ref_path = _write_ref(
        root,
        "vehicle-silver",
        "night.png",
        _png(night.convert("L").convert("RGB")),
    )
    adapter = PhotoRecognitionAdapter(root)
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[{"path": ref_path, "camera_id": "backyard", "kind": "night"}],
            )
        ],
        photo_matcher=adapter,
    )

    annotated, matched, _resident, _pet, vehicle_id = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=night), camera_id="backyard"
    )

    assert adapter.min_similarity == 0.85
    assert matched == ["Silver Sedan"]
    assert vehicle_id == "vehicle-silver"
    assert annotated[0].entity_name == "Silver Sedan"


# TR-7 / AC2 — unrelated night vehicle, wrong camera, and colour refs reject.
def test_dark_color_night_query_rejects_unrelated_vehicle_and_wrong_camera(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    night = _night_color(SILVER)
    other_night = _night_color(_render_truck((200, 20, 20), (20, 20, 20)))
    ref_path = _write_ref(
        root,
        "vehicle-silver",
        "night.png",
        _png(night.convert("L").convert("RGB")),
    )
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[{"path": ref_path, "camera_id": "backyard", "kind": "night"}],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )

    rejected = matcher.match_entities_detailed(
        [CAR_BOX],
        frame_bytes=_frame_with(reference=other_night),
        camera_id="backyard",
    )
    assert rejected.matched_names == []
    assert rejected.vehicle_id is None
    assert rejected.explanation is not None
    assert rejected.explanation.boxes
    assert rejected.explanation.boxes[0].reason == "below_threshold"

    wrong_camera = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=night), camera_id="front-door"
    )
    assert wrong_camera[1] == []
    assert wrong_camera[4] is None

    color_ref_path = _write_ref(root, "vehicle-color-only", "color.png", _png(night))
    color_matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-color-only",
                name="Color Only",
                enrolled_photos=[
                    {"path": color_ref_path, "camera_id": "backyard", "kind": "color"}
                ],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )
    color_miss = color_matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=night), camera_id="backyard"
    )
    assert color_miss[1] == []
    assert color_miss[4] is None


# TR-8 / AC2 — daylight colour query behavior is unchanged by night threshold.
def test_daylight_color_query_behavior_unchanged_by_night_threshold(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    night_ref_image = _night_color(SILVER).convert("L").convert("RGB")
    color_ref = _write_ref(root, "vehicle-silver", "color.png", _png(SILVER))
    night_ref = _write_ref(root, "vehicle-silver", "night.png", _png(night_ref_image))
    adapter = PhotoRecognitionAdapter(root)
    matcher = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-silver",
                name="Silver Sedan",
                enrolled_photos=[
                    {"path": color_ref, "camera_id": "front-door", "kind": "color"},
                    {"path": night_ref, "camera_id": "backyard", "kind": "night"},
                ],
            )
        ],
        photo_matcher=adapter,
    )

    matched = matcher.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=SILVER), camera_id="front-door"
    )
    assert adapter.min_similarity == 0.85
    assert matched[1] == ["Silver Sedan"]

    unrelated = matcher.match_entities_detailed(
        [CAR_BOX], frame_bytes=_frame_with(reference=RED), camera_id="front-door"
    )
    assert unrelated.matched_names == []
    assert unrelated.explanation is not None
    assert unrelated.explanation.boxes
    assert unrelated.explanation.boxes[0].reason == "below_threshold"

    night_only_path = _write_ref(root, "vehicle-night-only", "night.png", _png(night_ref_image))
    night_only = EntityCatalogMatcher(
        vehicles=[
            VehicleConfig(
                id="vehicle-night-only",
                name="Night Only",
                enrolled_photos=[
                    {"path": night_only_path, "camera_id": "front-door", "kind": "ir"}
                ],
            )
        ],
        photo_matcher=PhotoRecognitionAdapter(root),
    )
    night_miss = night_only.match_entities_for_boxes(
        [CAR_BOX], frame_bytes=_frame_with(reference=SILVER), camera_id="front-door"
    )
    assert night_miss[1] == []
    assert night_miss[4] is None


# TR-9 / AC3 — API stores/uploads/returns/deletes a structured night reference.
def test_upload_camera_scoped_night_reference_stored_and_returned_by_catalog(
    client: TestClient,
) -> None:
    _create_entity(client, "vehicle-subaru", "Subaru", "vehicle")
    night_payload = _png(_night_color(SILVER))
    legacy_payload = _png(RED)

    uploaded = client.post(
        "/api/entities/vehicle-subaru/photos",
        files={"file": ("night.png", night_payload, "image/png")},
        data={"camera_id": "backyard", "kind": "night"},
    )
    assert uploaded.status_code == 200, uploaded.text
    legacy = client.post(
        "/api/entities/vehicle-subaru/photos",
        files={"file": ("day.png", legacy_payload, "image/png")},
    )
    assert legacy.status_code == 200, legacy.text

    entity = client.get("/api/entities/vehicle-subaru")
    assert entity.status_code == 200, entity.text
    photos = entity.json()["enrolled_photos"]
    assert {
        "path": "/media/entities/vehicle-subaru/night.png",
        "camera_id": "backyard",
        "kind": "night",
    } in photos, photos
    assert "/media/entities/vehicle-subaru/day.png" in photos
    assert client.get("/media/entities/vehicle-subaru/night.png").status_code == 200
    assert client.get("/media/entities/vehicle-subaru/day.png").content == legacy_payload

    deleted = client.delete("/api/entities/vehicle-subaru/photos/night.png")
    assert deleted.status_code == 200, deleted.text
    remaining = client.get("/api/entities/vehicle-subaru").json()["enrolled_photos"]
    assert remaining == ["/media/entities/vehicle-subaru/day.png"]
    assert client.get("/media/entities/vehicle-subaru/night.png").status_code == 404
    assert client.get("/media/entities/vehicle-subaru/day.png").status_code == 200
