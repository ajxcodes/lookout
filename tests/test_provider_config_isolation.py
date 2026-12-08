"""Regression coverage for section-scoped provider credential persistence (#140).

Rotating or logging out one provider must never rewrite the other provider's
top-level section, and credentials that exist only on disk must be carried back
onto the live configuration rather than nulled.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from auth_test_helpers import (
    FakeRingIssuer,
    FakeWyzeIssuer,
    ReachableNativeAdapter,
    inject_fake_issuers,
    make_client,
)

from lookout.adapters.ring_native import decode_ring_token, encode_ring_token
from lookout.config.schema import CameraConfig, LookoutConfig, RingConfig, WyzeConfig
from lookout.providers.config_io import (
    ConfigWriteError,
    atomic_write_config,
    merge_missing_provider_credentials,
)

_ORIGINAL_RING = encode_ring_token(
    {"rt": "old-ring-rt", "hid": "hid-1", "pnc": {"token": "pnc-token"}}
)
_ROTATED_RING = encode_ring_token({"rt": "rotated-ring-rt", "hid": "hid-2"})
_WYZE_ROTATE = {
    "email": "wyze@example.com",
    "password": "pw",
    "code": "654321",
}
_RING_ROTATE = {
    "email": "ring@example.com",
    "password": "pw",
    "code": "654321",
}


def _section_block(text: str, key: str) -> str:
    blocks: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines(keepends=True):
        if line[:1] and not line[0].isspace() and line[0] not in "#-" and ":" in line:
            current = line.split(":", 1)[0]
            blocks[current] = line
        elif current is not None:
            blocks[current] += line
    return blocks[key]


def _disk_config() -> LookoutConfig:
    """A complete config carrying secrets for both providers plus a camera."""
    return LookoutConfig(
        wyze=WyzeConfig(
            email="wyze@example.com",
            password="wyze-password",
            auth_token="wyze-old-access",
            refresh_token="wyze-old-refresh",
            user_id="wyze-account-id",
        ),
        ring=RingConfig(
            email="ring@example.com",
            auth_token="ring-auth-token",
            refresh_token="ring-refresh-token",
        ),
        cameras=[
            CameraConfig(
                id="front-door",
                name="Front Door",
                stream_url="rtsp://camera/front",
            )
        ],
    )


def _seed(
    tmp_path: Path,
    live: LookoutConfig,
    disk: LookoutConfig,
) -> tuple[object, object, Path, str]:
    """Create the app with ``live`` and seed ``config.yaml`` from ``disk``."""
    client, app, path = make_client(tmp_path, live, with_config_file=True)
    path.write_text(
        yaml.safe_dump(disk.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    return client, app, path, before


def test_rotate_wyze_preserves_ring_section_byte_for_byte(tmp_path: Path) -> None:
    disk = _disk_config()
    live = disk.model_copy(deep=True)
    live.ring = RingConfig()
    inject_fake_issuers(wyze=FakeWyzeIssuer())
    client, app, path, before = _seed(tmp_path, live, disk)

    response = client.post("/api/auth/wyze/rotate", json=_WYZE_ROTATE)
    assert response.json()["status"] == "authenticated", response.text

    after = path.read_text(encoding="utf-8")
    assert _section_block(after, "ring") == _section_block(before, "ring")
    assert app.state.config.ring.refresh_token == "ring-refresh-token"


def test_rotate_ring_preserves_wyze_section_byte_for_byte(tmp_path: Path) -> None:
    disk = _disk_config()
    live = disk.model_copy(deep=True)
    live.wyze = WyzeConfig()
    inject_fake_issuers(ring=FakeRingIssuer(token=_ROTATED_RING))
    client, app, path, before = _seed(tmp_path, live, disk)

    response = client.post("/api/auth/ring/rotate", json=_RING_ROTATE)
    assert response.json()["status"] == "authenticated", response.text

    after = path.read_text(encoding="utf-8")
    doc = yaml.safe_load(after)
    assert _section_block(after, "wyze") == _section_block(before, "wyze")
    assert doc["wyze"]["refresh_token"] == "wyze-old-refresh"


def test_keyless_rotate_hydrates_developer_keys_from_disk(tmp_path: Path) -> None:
    """TR-14 (AC1): a keyless rotate reuses a developer pair that exists only on disk."""
    issuer = FakeWyzeIssuer()
    inject_fake_issuers(wyze=issuer)
    disk = LookoutConfig(
        wyze=WyzeConfig(
            email="wyze@example.com",
            password="pw",
            auth_token="disk-token",
            key_id="api-id-123",
            api_key="api-key-456",
        )
    )
    live = LookoutConfig(wyze=WyzeConfig(email="wyze@example.com", password="pw"))
    client, _app, _path, _before = _seed(tmp_path, live, disk)

    response = client.post(
        "/api/auth/wyze/rotate",
        json={"email": "wyze@example.com", "password": "pw"},
    )
    assert response.status_code == 200, response.text
    assert issuer.last_key_id == "api-id-123"
    assert issuer.last_api_key == "api-key-456"


def test_rotation_leaves_non_target_sections_and_fields_untouched(tmp_path: Path) -> None:
    disk = _disk_config()
    inject_fake_issuers(wyze=FakeWyzeIssuer())
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)
    before_doc = yaml.safe_load(before)

    response = client.post("/api/auth/wyze/rotate", json=_WYZE_ROTATE)
    assert response.json()["status"] == "authenticated", response.text

    after_doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert {k: v for k, v in after_doc.items() if k != "wyze"} == {
        k: v for k, v in before_doc.items() if k != "wyze"
    }
    assert after_doc["wyze"]["user_id"] == "wyze-account-id"


def test_logout_clears_one_provider_and_preserves_cameras_and_other_provider(
    tmp_path: Path,
) -> None:
    disk = _disk_config()
    live = disk.model_copy(deep=True)
    live.ring = RingConfig()
    inject_fake_issuers()
    client, app, path, before = _seed(tmp_path, live, disk)

    response = client.post("/api/auth/wyze/logout", json={})
    assert response.json()["status"] == "logged_out", response.text

    after = path.read_text(encoding="utf-8")
    after_doc = yaml.safe_load(after)
    assert after_doc["wyze"]["auth_token"] is None
    assert _section_block(after, "ring") == _section_block(before, "ring")


def test_provider_auth_reset_clears_tokens_and_preserves_cameras(tmp_path: Path) -> None:
    disk = _disk_config()
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)
    before_doc = yaml.safe_load(before)

    response = client.post(
        "/api/system/reset/execute",
        json={"confirm": "RESET", "scope": "provider_auth"},
    )
    assert response.status_code < 300, response.text

    after_doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after_doc["cameras"] == before_doc["cameras"]
    assert after_doc["wyze"]["auth_token"] is None and after_doc["ring"]["refresh_token"] is None


def test_default_write_preserves_on_disk_secrets_missing_from_memory(
    tmp_path: Path,
) -> None:
    disk = _disk_config()
    live = disk.model_copy(deep=True)
    live.ring = RingConfig()
    client, app, path, before = _seed(tmp_path, live, disk)

    atomic_write_config(live, path)

    assert yaml.safe_load(path.read_text())["ring"]["refresh_token"] == "ring-refresh-token"


def test_section_patch_refuses_unparseable_config(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("not: [valid\n", encoding="utf-8")

    with pytest.raises(ConfigWriteError):
        atomic_write_config(
            LookoutConfig(),
            path,
            provider_patch={"wyze": {"auth_token": "rotated"}},
        )

    assert path.read_text() == "not: [valid\n"


def test_hydration_restores_live_provider_credentials_from_disk(tmp_path: Path) -> None:
    disk = _disk_config()
    live = disk.model_copy(deep=True)
    live.ring = RingConfig()
    client, app, path, before = _seed(tmp_path, live, disk)

    merge_missing_provider_credentials(live, path)

    assert live.ring.refresh_token == "ring-refresh-token"


def test_rotation_preserves_pnc_from_disk_when_memory_is_stale(tmp_path: Path) -> None:
    disk = _disk_config()
    disk.ring = RingConfig(
        email="ring@example.com",
        auth_token=_ORIGINAL_RING,
        refresh_token=_ORIGINAL_RING,
    )
    live = disk.model_copy(deep=True)
    live.ring = RingConfig()
    inject_fake_issuers(ring=FakeRingIssuer(token=_ROTATED_RING))
    client, app, path, before = _seed(tmp_path, live, disk)

    response = client.post("/api/auth/ring/rotate", json=_RING_ROTATE)
    assert response.json()["status"] == "authenticated", response.text

    written_refresh = yaml.safe_load(path.read_text(encoding="utf-8"))["ring"]["refresh_token"]
    assert decode_ring_token(written_refresh)["pnc"] == {"token": "pnc-token"}


def test_failed_verification_rolls_back_provider_patch(tmp_path: Path) -> None:
    disk = _disk_config()
    disk.ring = RingConfig(
        email="ring@example.com",
        auth_token=_ORIGINAL_RING,
        refresh_token=_ORIGINAL_RING,
    )
    original_refresh = _ORIGINAL_RING
    inject_fake_issuers(ring=FakeRingIssuer(token=_ROTATED_RING))
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)
    app.state.ring_native = ReachableNativeAdapter(reachable=False, provider="ring")

    response = client.post("/api/auth/ring/rotate", json=_RING_ROTATE)
    assert response.json()["status"] == "error", response.text
    assert app.state.config.ring.refresh_token == original_refresh


def test_logout_preserves_camera_block_byte_for_byte(tmp_path: Path) -> None:
    disk = _disk_config()
    inject_fake_issuers()
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)

    response = client.post("/api/auth/wyze/logout", json={})
    assert response.json()["status"] == "logged_out", response.text

    after = path.read_text(encoding="utf-8")
    assert _section_block(after, "cameras") == _section_block(before, "cameras")


def test_provider_patch_backup_is_owner_only(tmp_path: Path) -> None:
    disk = _disk_config()
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)

    backup_path = atomic_write_config(
        app.state.config,
        path,
        provider_patch={"wyze": {"auth_token": "rotated"}},
    )

    assert backup_path is not None
    assert (backup_path.stat().st_mode & 0o777) == 0o600


def test_rotation_with_unloaded_live_config_preserves_full_document(tmp_path: Path) -> None:
    disk = _disk_config()
    inject_fake_issuers(wyze=FakeWyzeIssuer())
    client, app, path, before = _seed(tmp_path, disk.model_copy(deep=True), disk)
    before_doc = yaml.safe_load(before)

    app.state.config = None
    response = client.post("/api/auth/wyze/rotate", json=_WYZE_ROTATE)
    assert response.json()["status"] == "authenticated", response.text

    after = path.read_text(encoding="utf-8")
    assert _section_block(after, "ring") == _section_block(before, "ring")
    cameras = [camera.model_dump(mode="json") for camera in app.state.config.cameras]
    assert cameras == before_doc["cameras"]
