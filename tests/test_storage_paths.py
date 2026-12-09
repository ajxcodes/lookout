"""Tests for persistent data-root and storage path resolution."""

from pathlib import Path

from lookout.config.schema import LookoutConfig, StorageConfig
from lookout.storage_paths import (
    resolve_data_root,
    resolve_lookout_storage,
    resolve_storage_paths,
)


def test_resolve_data_root_prefers_env_override(tmp_path: Path) -> None:
    """TR-6: LOOKOUT_DATA_DIR wins; blank values fall through."""
    root = tmp_path / "persist"
    missing = tmp_path / "missing-container"

    assert resolve_data_root({"LOOKOUT_DATA_DIR": str(root)}, container_root=missing) == root
    for blank in ("", "   "):
        resolved = resolve_data_root(
            {"LOOKOUT_DATA_DIR": blank},
            container_root=missing,
            local_root=Path("./data"),
        )
        assert resolved == Path("./data")


def test_resolve_data_root_detects_container_volume_and_falls_back(tmp_path: Path) -> None:
    """TR-7: an existing container root is used, otherwise local ./data."""
    container = tmp_path / "container-data"
    container.mkdir()

    assert resolve_data_root({}, container_root=container) == container
    assert resolve_data_root(
        {},
        container_root=tmp_path / "absent",
        local_root=Path("./data"),
    ) == Path("./data")


def test_resolve_storage_paths_rebases_legacy_relative_defaults(tmp_path: Path) -> None:
    """TR-8: ./data and ./data/lookout.db rebase onto the persistent root."""
    root = tmp_path / "persist"
    env = {"LOOKOUT_DATA_DIR": str(root)}

    base, database = resolve_storage_paths("./data", "./data/lookout.db", env)

    assert (base, database) == (root, str(root / "lookout.db"))


def test_resolve_storage_paths_preserves_absolute_overrides(tmp_path: Path) -> None:
    """TR-9: absolute values and :memory: are returned unchanged."""
    base = tmp_path / "absolute-base"
    database = str(tmp_path / "absolute.db")
    env = {"LOOKOUT_DATA_DIR": str(tmp_path / "persist")}

    assert resolve_storage_paths(str(base), database, env) == (base, database)
    assert resolve_storage_paths(str(base), ":memory:", env) == (base, ":memory:")


def test_resolve_lookout_storage_returns_resolved_copy_without_mutation(tmp_path: Path) -> None:
    """Resolved config is a deep copy; the caller's config is untouched."""
    root = tmp_path / "persist"
    config = LookoutConfig()
    resolved = resolve_lookout_storage(config, {"LOOKOUT_DATA_DIR": str(root)})

    assert config.storage.base_path == "./data"
    assert resolved.storage.base_path == str(root)
    assert resolved.storage.database_path == str(root / "lookout.db")
    assert str(resolved.storage.base_path) != config.storage.base_path


def test_resolve_lookout_storage_keeps_absolute_config_identity(tmp_path: Path) -> None:
    """Already-absolute configs resolve to the same object."""
    config = LookoutConfig(
        storage=StorageConfig(
            base_path=str(tmp_path),
            database_path=str(tmp_path / "lookout.db"),
        )
    )
    assert resolve_lookout_storage(config, {"LOOKOUT_DATA_DIR": str(tmp_path / "root")}) is config
