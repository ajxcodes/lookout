"""Unit tests for the atomic config-store adapter."""

from pathlib import Path

import yaml

from lookout.adapters.config_store import AtomicConfigStore
from lookout.config.schema import CameraConfig, LookoutConfig
from lookout.ports.egress import ConfigStorePort


def _config() -> LookoutConfig:
    return LookoutConfig(
        cameras=[CameraConfig(id="cam1", name="Cam 1", stream_url="rtsp://localhost:8554/cam1")]
    )


def test_atomic_config_store_persists_model(tmp_path: Path) -> None:
    """TR-210: the adapter rewrites an existing config file with the model."""
    path = tmp_path / "config.yaml"
    path.write_text("{}\n", encoding="utf-8")
    AtomicConfigStore(path).save(_config())
    assert yaml.safe_load(path.read_text())["cameras"][0]["id"] == "cam1"


def test_atomic_config_store_implements_the_port(tmp_path: Path) -> None:
    assert isinstance(AtomicConfigStore(tmp_path / "config.yaml"), ConfigStorePort)


def test_atomic_config_store_is_a_noop_without_a_model_or_path(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("{}\n", encoding="utf-8")
    AtomicConfigStore(path).save(None)
    AtomicConfigStore(None).save(_config())
    assert yaml.safe_load(path.read_text()) == {}


def test_atomic_config_store_does_not_create_a_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"
    AtomicConfigStore(path).save(_config())
    assert not path.exists()
