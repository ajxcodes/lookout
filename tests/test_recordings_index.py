"""TR-7…TR-10: continuous segment index and relative path resolution."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from lookout.adapters.recordings_index import collect_segments
from lookout.domain.recordings import parse_segment_start
from lookout.media_paths import resolve_relative_media_path


def _write(base: Path, name: str, size: int = 10, mtime: float | None = None) -> Path:
    path = base / "continuous" / "cam1" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _aware(name: str) -> datetime:
    parsed = parse_segment_start(name)
    assert parsed is not None
    return parsed


def test_collect_segments_orders_by_start_and_keeps_paths_relative(tmp_path: Path) -> None:
    for name in ("2026-12-11_10-03-00.mp4", "2026-12-11_10-00-00.mp4", "2026-12-11_10-01-00.mp4"):
        _write(tmp_path, name)

    spans = collect_segments(
        tmp_path,
        camera_id="cam1",
        day="2026-12-11",
        segment_seconds=60,
        now=datetime(2026, 12, 11, 12, 0).astimezone(),
    )

    assert [span.path for span in spans] == [
        "continuous/cam1/2026-12-11_10-00-00.mp4",
        "continuous/cam1/2026-12-11_10-01-00.mp4",
        "continuous/cam1/2026-12-11_10-03-00.mp4",
    ]
    for span in spans:
        assert span.path.startswith("continuous/cam1/")
        assert not span.path.startswith("/")
        assert span.media_uri == "/media/" + span.path


def test_collect_segments_derives_end_and_marks_in_progress(tmp_path: Path) -> None:
    first = _write(tmp_path, "2026-12-11_10-00-00.mp4")
    second = _write(tmp_path, "2026-12-11_10-01-00.mp4")
    newest = _write(tmp_path, "2026-12-11_10-03-00.mp4")
    assert first and second
    newest_start = _aware("2026-12-11_10-03-00.mp4")
    now = newest_start + timedelta(seconds=20)
    os.utime(newest, (now.timestamp(), now.timestamp()))

    spans = collect_segments(
        tmp_path,
        camera_id="cam1",
        day="2026-12-11",
        segment_seconds=60,
        now=now,
    )

    assert spans[0].end == spans[1].start
    assert spans[1].end == spans[1].start + timedelta(seconds=60)
    assert spans[-1].in_progress is True
    assert spans[-1].duration < 60


def test_collect_segments_filters_by_parsed_day_and_keeps_legacy_names(tmp_path: Path) -> None:
    legacy = tmp_path / "continuous" / "cam1" / "2026" / "11" / "19" / "12-00-00.mp4"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"x" * 10)
    _write(tmp_path, "2026-12-11_10-00-00.mp4")

    spans = collect_segments(
        tmp_path,
        camera_id="cam1",
        day="2026-11-19",
        segment_seconds=60,
        now=datetime(2026, 12, 11, 12, 0).astimezone(),
    )

    assert len(spans) == 1
    assert spans[0].path.endswith("2026/11/19/12-00-00.mp4")

    all_spans = collect_segments(
        tmp_path,
        camera_id="cam1",
        day=None,
        segment_seconds=60,
        now=datetime(2026, 12, 11, 12, 0).astimezone(),
    )
    assert any(span.path.endswith("12-00-00.mp4") for span in all_spans)


def test_resolve_relative_media_path_rejects_traversal(tmp_path: Path) -> None:
    assert resolve_relative_media_path(tmp_path, "/etc/passwd") is None
    assert resolve_relative_media_path(tmp_path, "../outside.mp4") is None
    assert (
        resolve_relative_media_path(tmp_path, "continuous/cam1/x.mp4")
        == (tmp_path / "continuous/cam1/x.mp4").resolve()
    )
