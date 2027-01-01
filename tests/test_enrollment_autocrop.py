"""Enrollment auto-crop sidecar tests (original thumbnail preserved)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from lookout.adapters.web.app import create_app
from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.media_paths import resolve_reference_for_recognition


def _png(color: tuple[int, int, int], size: tuple[int, int]) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


ORIGINAL = _png((30, 120, 220), (120, 120))
CROP = _png((30, 120, 220), (40, 40))


class FakeCropper:
    available = True

    def __init__(
        self,
        result: bytes | None = CROP,
        *,
        raises: bool = False,
    ) -> None:
        self.result = result
        self.raises = raises
        self.calls: list[tuple[int, str]] = []

    def crop_for_entity(self, image_bytes: bytes, entity_type: str) -> bytes | None:
        self.calls.append((len(image_bytes), entity_type))
        if self.raises:
            raise RuntimeError("cropper failed")
        return self.result


def _config(data: Path) -> LookoutConfig:
    return LookoutConfig(
        storage=StorageConfig(base_path=str(data), database_path=str(data / "lookout.db"))
    )


def test_upload_autocrop_saves_subject_crop_and_preserves_original_thumbnail(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    app = create_app(config=_config(data))
    app.state.reference_cropper = FakeCropper()
    with TestClient(app) as client:
        created = client.post(
            "/api/entities",
            json={"id": "pet-mochi", "name": "Mochi", "entity_type": "pet"},
        )
        assert created.status_code == 200, created.text
        uploaded = client.post(
            "/api/entities/pet-mochi/photos",
            files={"file": ("ref.png", ORIGINAL, "image/png")},
        )
        assert uploaded.status_code == 200, uploaded.text
        served = client.get("/media/entities/pet-mochi/ref.png")
        assert served.status_code == 200
        assert served.content == ORIGINAL

        crop_path = data / "crops" / "entities" / "pet-mochi" / "ref.png"
        assert crop_path.is_file()
        assert crop_path.read_bytes() == CROP
        assert (
            resolve_reference_for_recognition(
                data, "pet-mochi", "/media/entities/pet-mochi/ref.png"
            )
            == crop_path.resolve()
        )

        deleted = client.delete("/api/entities/pet-mochi/photos/ref.png")
        assert deleted.status_code == 200, deleted.text
        assert not crop_path.exists()
        assert client.get("/media/entities/pet-mochi/ref.png").status_code == 404


def test_autocrop_unavailable_or_no_subject_falls_back_to_original(tmp_path: Path) -> None:
    data = tmp_path / "data"
    app = create_app(config=_config(data))
    with TestClient(app) as client:
        for entity_id, cropper in (
            ("pet-none", FakeCropper(result=None)),
            ("pet-raise", FakeCropper(raises=True)),
        ):
            created = client.post(
                "/api/entities",
                json={"id": entity_id, "name": entity_id, "entity_type": "pet"},
            )
            assert created.status_code == 200, created.text
            app.state.reference_cropper = cropper
            uploaded = client.post(
                f"/api/entities/{entity_id}/photos",
                files={"file": ("ref.png", ORIGINAL, "image/png")},
            )
            assert uploaded.status_code == 200, uploaded.text
            reference = f"/media/entities/{entity_id}/ref.png"
            assert client.get(reference).status_code == 200
            assert client.get(reference).content == ORIGINAL
            assert not (data / "crops" / "entities" / entity_id / "ref.png").exists()

        # A stale sidecar is removed when a re-upload yields no crop.
        created = client.post(
            "/api/entities",
            json={"id": "pet-stale", "name": "Stale", "entity_type": "pet"},
        )
        assert created.status_code == 200, created.text
        app.state.reference_cropper = FakeCropper(result=CROP)
        first = client.post(
            "/api/entities/pet-stale/photos",
            files={"file": ("ref.png", ORIGINAL, "image/png")},
        )
        assert first.status_code == 200, first.text
        stale = data / "crops" / "entities" / "pet-stale" / "ref.png"
        assert stale.is_file()
        app.state.reference_cropper = FakeCropper(result=None)
        second = client.post(
            "/api/entities/pet-stale/photos",
            files={"file": ("ref.png", ORIGINAL, "image/png")},
        )
        assert second.status_code == 200, second.text
        assert not stale.exists()
        assert client.get("/media/entities/pet-stale/ref.png").content == ORIGINAL

        # Resident face uploads take the face-cropper path and keep the original.
        face_cropper = FakeCropper(result=CROP)
        app.state.reference_cropper = face_cropper
        face_upload = client.post(
            "/api/settings/faces/upload",
            files={"file": ("face.png", ORIGINAL, "image/png")},
            data={"resident_id": "alice"},
        )
        assert face_upload.status_code == 200, face_upload.text
        face_url = face_upload.json()["url"]
        assert client.get(face_url).status_code == 200
        assert client.get(face_url).content == ORIGINAL
        face_crop = data / "crops" / "faces" / "alice" / "face.png"
        assert face_crop.is_file()
        assert face_crop.read_bytes() == CROP
        assert face_cropper.calls
        assert face_cropper.calls[-1][1] == "resident"
