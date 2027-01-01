"""Conditional Immich adapter wiring and real-embedding sync tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import respx
from httpx import Response

import lookout.adapters.immich as immich_module
from lookout.adapters.face_recognition import FaceRecognitionAdapter
from lookout.adapters.immich import ImmichGalleryAdapter
from lookout.adapters.web.app import _build_immich_gallery_adapter, create_app
from lookout.config.schema import ImmichConfig, LookoutConfig, StorageConfig


def _immich_config(**overrides: Any) -> LookoutConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "url": "http://immich.local",
        "api_key": "test-key",
    }
    values.update(overrides)
    return LookoutConfig(immich=ImmichConfig(**values))


def _app_config(tmp_path: Path, name: str, **immich_overrides: Any) -> LookoutConfig:
    data = tmp_path / name
    values: dict[str, Any] = {
        "enabled": True,
        "url": "http://immich.local",
        "api_key": "test-key",
    }
    values.update(immich_overrides)
    return LookoutConfig(
        storage=StorageConfig(base_path=str(data), database_path=str(data / "lookout.db")),
        immich=ImmichConfig(**values),
    )


def test_immich_adapter_wired_only_with_enabled_valid_url_and_api_key(tmp_path: Path) -> None:
    assert _build_immich_gallery_adapter(_immich_config(enabled=False)) is None
    assert _build_immich_gallery_adapter(_immich_config(api_key=None)) is None
    assert _build_immich_gallery_adapter(_immich_config(api_key="")) is None
    assert _build_immich_gallery_adapter(_immich_config(api_key="   ")) is None
    assert _build_immich_gallery_adapter(_immich_config(url="")) is None
    assert _build_immich_gallery_adapter(_immich_config(url="not-a-url")) is None
    assert _build_immich_gallery_adapter(_immich_config(url="ftp://immich.local")) is None
    adapter = _build_immich_gallery_adapter(_immich_config())
    assert isinstance(adapter, ImmichGalleryAdapter)

    invalid_overrides = (
        {"enabled": False},
        {"api_key": None},
        {"api_key": ""},
        {"url": "not-a-url"},
        {"url": "ftp://immich.local"},
    )
    for index, overrides in enumerate(invalid_overrides):
        app = create_app(config=_app_config(tmp_path, f"invalid-{index}", **overrides))
        assert app.state.immich_gallery is None

    with respx.mock(assert_all_called=False) as router:
        valid_app = create_app(config=_app_config(tmp_path, "valid"))
        assert isinstance(valid_app.state.immich_gallery, ImmichGalleryAdapter)
        assert len(router.calls) == 0


@respx.mock
async def test_immich_sync_requires_real_face_embeddings() -> None:
    respx.get("http://localhost:2283/api/people").mock(
        return_value=Response(200, json=[{"id": "person-1", "name": "Alice"}])
    )
    respx.get("http://localhost:2283/api/people/person-1/thumbnail").mock(
        return_value=Response(200, content=b"alice-crop-bytes")
    )
    respx.get("http://localhost:2283/api/tags").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/tag").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/albums").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/album").mock(return_value=Response(404))

    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    extracting = FaceRecognitionAdapter(extractor=lambda _bytes: [[1.0, 0.0]])
    result = await adapter.sync_gallery(extracting)
    assert result.count == 1
    assert extracting.gallery["alice"] == [[1.0, 0.0]]

    empty = FaceRecognitionAdapter(extractor=lambda _bytes: [])
    empty_result = await adapter.sync_gallery(empty)
    assert empty_result.count == 0
    assert empty.gallery == {}
    assert empty_result.synced_names == []
    assert not hasattr(immich_module, "_generate_pseudo_embedding")
