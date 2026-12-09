"""Continuous segment retention sweeps oldest files first under pressure."""

from __future__ import annotations

import os
import time
from pathlib import Path

from lookout.adapters.memory import InMemoryEventRepository
from lookout.adapters.storage_service import StorageService
from lookout.config.schema import StorageConfig


def test_sweep_continuous_deletes_oldest_segments_under_pressure(tmp_path: Path) -> None:
    base = tmp_path / "data"
    segment_dir = base / "continuous" / "cam1"
    segment_dir.mkdir(parents=True)
    oldest = segment_dir / "old.mp4"
    newest = segment_dir / "new.mp4"
    oldest.write_bytes(b"12345")
    newest.write_bytes(b"1234")
    now = time.time()
    os.utime(oldest, (now - 100, now - 100))
    os.utime(newest, (now, now))

    service = StorageService(
        config=StorageConfig(base_path=str(base)),
        repository=InMemoryEventRepository(),
    )
    import asyncio

    asyncio.run(service.sweep_continuous(target_bytes=4))

    assert not oldest.exists()
