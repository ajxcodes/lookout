"""Unit tests for self-contained Ring provider driver."""

import stat
from pathlib import Path

import pytest
from auth_test_helpers import RING_ISSUED_TOKEN, FakeRingIssuer

from lookout.config.schema import LookoutConfig, RingConfig
from lookout.providers.ring.driver import RingProviderDriver
from lookout.providers.ring.sync import sync_ring_environment


def test_ring_driver_auth_and_2fa_verification() -> None:
    """Real RINGTOKEN comes from the injected issuer; no mock literal remains."""
    issuer = FakeRingIssuer()
    driver = RingProviderDriver(token_issuer=issuer)
    auth_res = driver.authenticate({"email": "user@ring.com", "password": "secure-password"})
    assert auth_res.status == "2fa_required"
    assert auth_res.session_id is not None
    assert auth_res.phone == "***-***-1234"
    assert issuer.begin_calls == 1
    assert issuer.last_email == "user@ring.com"

    verify_res = driver.verify_2fa(auth_res.session_id, "654321")
    assert verify_res.status == "authenticated"
    assert verify_res.refresh_token == RING_ISSUED_TOKEN
    assert verify_res.auth_token == RING_ISSUED_TOKEN
    assert "mock" not in str(verify_res.refresh_token)
    assert verify_res.email == "user@ring.com"
    assert issuer.complete_calls == 1


def test_ring_driver_environment_sync(tmp_path: Path) -> None:
    """Ring sidecar environment file remains owner-only."""
    driver = RingProviderDriver()
    config = LookoutConfig(
        ring=RingConfig(
            email="user@ring.com",
            refresh_token="real-ring-token",
        )
    )
    synced = driver.sync_environment(config, tmp_path)
    assert len(synced) == 1
    env_path = synced[0]
    assert env_path.is_file() and "RINGTOKEN=real-ring-token" in env_path.read_text()
    assert "MQTTHOST=localhost" in env_path.read_text()
    assert (env_path.stat().st_mode & 0o777) == 0o600


def test_ring_sidecar_write_is_atomic_and_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TR-28: replacement is atomic, owner-only, and leaves no temp file."""
    config = LookoutConfig(
        ring=RingConfig(
            email="user@ring.com",
            refresh_token="real-ring-token",
        )
    )
    synced = sync_ring_environment(config, tmp_path)
    assert len(synced) == 1
    env_path = synced[0]
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    previous = env_path.read_bytes()

    config.ring.refresh_token = "rotated-ring-token"

    def fail_replace(*args: object, **kwargs: object) -> None:
        raise OSError("synthetic replace failure")

    monkeypatch.setattr("lookout.providers.config_io.os.replace", fail_replace)
    with pytest.raises(OSError, match="synthetic replace failure"):
        sync_ring_environment(config, tmp_path)

    assert env_path.read_bytes() == previous
    assert list(tmp_path.glob(".*.tmp")) == []
