"""Unit tests for Immich gallery synchronization adapter."""

import httpx
import pytest
import respx
from httpx import Response

from lookout.adapters.face_recognition import FaceRecognitionAdapter
from lookout.adapters.immich import ImmichGalleryAdapter, ImmichSyncResult, _join_url
from lookout.config.schema import ImmichConfig


def _face_adapter_with_extractor() -> FaceRecognitionAdapter:
    return FaceRecognitionAdapter(extractor=lambda _bytes: [[1.0, 0.0]])


@pytest.mark.asyncio
@respx.mock
async def test_immich_gallery_sync_named_persons() -> None:
    """TR-23: Sync named persons and face crops with fallback to legacy endpoint."""
    respx.get("http://localhost:2283/api/people").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/person").mock(
        return_value=Response(
            200,
            json=[
                {"id": "person-1", "name": "Alice"},
                {"id": "person-2", "name": "Bob"},
            ],
        )
    )
    respx.get("http://localhost:2283/api/people/person-1/thumbnail").mock(
        return_value=Response(404)
    )
    respx.get("http://localhost:2283/api/person/person-1/thumbnail").mock(
        return_value=Response(200, content=b"alice-crop-bytes")
    )
    respx.get("http://localhost:2283/api/people/person-2/thumbnail").mock(
        return_value=Response(404)
    )
    respx.get("http://localhost:2283/api/person/person-2/thumbnail").mock(
        return_value=Response(200, content=b"bob-crop-bytes")
    )

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)
    sync_count = result.count

    assert sync_count >= 1
    assert "alice" in face_adapter.gallery
    assert "bob" in face_adapter.gallery


@pytest.mark.asyncio
@respx.mock
async def test_immich_gallery_sync_filter_include_persons() -> None:
    """TR-24: Filter synced persons against configured include_persons list."""
    respx.get("http://localhost:2283/api/people").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/person").mock(
        return_value=Response(
            200,
            json=[
                {"id": "person-1", "name": "Alice"},
                {"id": "person-2", "name": "Charlie"},
            ],
        )
    )
    respx.get("http://localhost:2283/api/people/person-1/thumbnail").mock(
        return_value=Response(404)
    )
    respx.get("http://localhost:2283/api/person/person-1/thumbnail").mock(
        return_value=Response(200, content=b"alice-crop-bytes")
    )

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(
        ImmichConfig(url="http://localhost:2283", include_persons=["Alice"])
    )
    result = await adapter.sync_gallery(face_adapter)
    synced_names = result.synced_names

    assert "alice" in synced_names
    assert "charlie" not in synced_names
    assert "charlie" not in face_adapter.gallery


@pytest.mark.asyncio
@respx.mock
async def test_immich_gallery_sync_network_failure_fallback() -> None:
    """TR-25: Network failure during sync is caught and gracefully reported as failure."""
    respx.get("http://localhost:2283/api/people").mock(
        side_effect=httpx.ConnectError("Connection to Immich host refused")
    )
    respx.get("http://localhost:2283/api/person").mock(
        side_effect=httpx.ConnectError("Connection to Immich host refused")
    )

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)
    sync_success = result.success

    assert sync_success is False
    assert adapter.sync_success is False
    assert adapter.sync_count == 0


@pytest.mark.asyncio
async def test_immich_gallery_sync_disabled_noop() -> None:
    """Verify disabled Immich adapter performs no sync operations."""
    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(enabled=False))
    result = await adapter.sync_gallery(face_adapter)

    assert result.success is True
    assert result.count == 0


def test_immich_sync_result_magic_methods_and_docstrings() -> None:
    """Verify ImmichSyncResult magic methods and presence of descriptive docstrings."""
    # Ensure docstrings exist on class and methods
    assert ImmichSyncResult.__doc__ is not None
    assert ImmichSyncResult.__bool__.__doc__ is not None
    assert ImmichSyncResult.__int__.__doc__ is not None
    assert ImmichSyncResult.__ge__.__doc__ is not None
    assert ImmichSyncResult.__iter__.__doc__ is not None

    success_result = ImmichSyncResult(
        success=True, count=3, synced_names=["alice", "bob", "charlie"]
    )
    failure_result = ImmichSyncResult(success=False, count=0, error="Network error")

    # __bool__
    assert bool(success_result) is True
    assert bool(failure_result) is False

    # __int__
    assert int(success_result) == 3
    assert int(failure_result) == 0

    # __ge__
    assert success_result >= 3
    assert success_result >= 2.5
    assert not (success_result >= 4)
    assert (success_result.__ge__("not-a-number")) is NotImplemented

    # __iter__
    success, count, names = success_result
    assert success is True
    assert count == 3
    assert names == ["alice", "bob", "charlie"]


@pytest.mark.asyncio
@respx.mock
async def test_immich_entity_ingress_people_and_pet_albums() -> None:
    """TR-20: Ingress enrolled people and pet albums from Immich API with legacy fallback."""
    respx.get("http://localhost:2283/api/people").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/person").mock(
        return_value=Response(
            200,
            json=[
                {"id": "p-alex", "name": "Alex"},
            ],
        )
    )
    respx.get("http://localhost:2283/api/people/p-alex/thumbnail").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/person/p-alex/thumbnail").mock(
        return_value=Response(200, content=b"alex-thumbnail-bytes")
    )
    respx.get("http://localhost:2283/api/tags").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/tag").mock(
        return_value=Response(200, json=[{"name": "Mochi", "type": "pet"}])
    )
    respx.get("http://localhost:2283/api/albums").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/album").mock(return_value=Response(200, json=[]))

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)

    assert "mochi" in result.synced_pets and "alex" in result.synced_names


@pytest.mark.asyncio
@respx.mock
async def test_immich_modern_v2_v3_endpoints() -> None:
    """Verify modern Immich v2/v3 endpoints (/api/people, /api/tags, /api/albums)."""
    respx.get("http://localhost:2283/api/people").mock(
        return_value=Response(
            200,
            json=[
                {"id": "person-1", "name": "Diana"},
            ],
        )
    )
    respx.get("http://localhost:2283/api/people/person-1/thumbnail").mock(
        return_value=Response(200, content=b"diana-crop-bytes")
    )
    respx.get("http://localhost:2283/api/tags").mock(
        return_value=Response(200, json=[{"name": "Milo"}])
    )
    respx.get("http://localhost:2283/api/tag").mock(return_value=Response(404))
    respx.get("http://localhost:2283/api/albums").mock(
        return_value=Response(200, json=[{"albumName": "Bella"}])
    )
    respx.get("http://localhost:2283/api/album").mock(return_value=Response(404))

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)

    assert result.success is True
    assert result.count == 1
    assert "diana" in result.synced_names
    assert "diana" in face_adapter.gallery
    assert "milo" in result.synced_pets
    assert "bella" in result.synced_pets


@pytest.mark.asyncio
@respx.mock
async def test_immich_modern_people_with_legacy_thumbnail_fallback() -> None:
    """Verify modern people endpoint with fallback from modern to legacy thumbnail."""
    respx.get("http://localhost:2283/api/people").mock(
        return_value=Response(
            200,
            json=[
                {"id": "person-legacy-thumb", "name": "Elena"},
            ],
        )
    )
    respx.get("http://localhost:2283/api/people/person-legacy-thumb/thumbnail").mock(
        return_value=Response(404)
    )
    respx.get("http://localhost:2283/api/person/person-legacy-thumb/thumbnail").mock(
        return_value=Response(200, content=b"elena-legacy-thumb-bytes")
    )

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)

    assert result.success is True
    assert result.count == 1
    assert "elena" in result.synced_names
    assert "elena" in face_adapter.gallery


def test_immich_join_url_helper() -> None:
    """Verify _join_url cleanly handles trailing slashes, leading slashes, and subpaths."""
    assert _join_url("http://localhost:2283", "/api/people") == "http://localhost:2283/api/people"
    assert _join_url("http://localhost:2283/", "/api/people") == "http://localhost:2283/api/people"
    assert _join_url("http://localhost:2283", "api/people") == "http://localhost:2283/api/people"
    assert _join_url("http://localhost:2283/", "api/people") == "http://localhost:2283/api/people"
    assert (
        _join_url("http://localhost:2283/subpath", "/api/people")
        == "http://localhost:2283/subpath/api/people"
    )
    assert (
        _join_url("http://localhost:2283/subpath/", "/api/people")
        == "http://localhost:2283/subpath/api/people"
    )
    assert (
        _join_url("http://localhost:2283/subpath/", f"/api/people/{'p123'}/thumbnail")
        == "http://localhost:2283/subpath/api/people/p123/thumbnail"
    )
    assert _join_url("http://localhost:2283", "") == "http://localhost:2283"
    assert _join_url("http://localhost:2283/", "") == "http://localhost:2283"


@pytest.mark.asyncio
@respx.mock
async def test_immich_gallery_sync_abstains_without_face_extractor() -> None:
    """A face target without real embeddings skips the person entirely."""
    respx.get("http://localhost:2283/api/people").mock(
        return_value=Response(200, json=[{"id": "person-1", "name": "Alice"}])
    )
    respx.get("http://localhost:2283/api/people/person-1/thumbnail").mock(
        return_value=Response(200, content=b"alice-crop-bytes")
    )
    face_adapter = FaceRecognitionAdapter(
        extractor=lambda _bytes: [],
        pipeline=None,
    )
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283"))
    result = await adapter.sync_gallery(face_adapter)

    assert result.success is True
    assert result.count == 0
    assert result.synced_names == []
    assert face_adapter.gallery == {}


@pytest.mark.asyncio
@respx.mock
async def test_immich_gallery_sync_with_subpath_base_url() -> None:
    """Verify Immich synchronization respects base URLs with subpaths and trailing slashes."""
    respx.get("http://localhost:2283/immich/api/people").mock(
        return_value=Response(
            200,
            json=[{"id": "sub-1", "name": "Sam"}],
        )
    )
    respx.get("http://localhost:2283/immich/api/people/sub-1/thumbnail").mock(
        return_value=Response(200, content=b"sam-bytes")
    )
    respx.get("http://localhost:2283/immich/api/tags").mock(
        return_value=Response(200, json=[{"name": "Rex"}])
    )
    respx.get("http://localhost:2283/immich/api/tag").mock(return_value=Response(404))
    respx.get("http://localhost:2283/immich/api/albums").mock(return_value=Response(200, json=[]))
    respx.get("http://localhost:2283/immich/api/album").mock(return_value=Response(404))

    face_adapter = _face_adapter_with_extractor()
    adapter = ImmichGalleryAdapter(ImmichConfig(url="http://localhost:2283/immich/"))
    result = await adapter.sync_gallery(face_adapter)

    assert result.success is True
    assert result.count == 1
    assert "sam" in result.synced_names
    assert "rex" in result.synced_pets
