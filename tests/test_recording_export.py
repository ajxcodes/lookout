"""TR-17…TR-22: bounded, read-only continuous range export."""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from lookout.adapters.recording_export import ExportError, RecordingExporter
from lookout.domain.recordings import SegmentSpan


def _span(base: Path, name: str, start: datetime, seconds: int, size: int = 64) -> SegmentSpan:
    relative = f"continuous/cam1/{name}"
    path = base / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return SegmentSpan(
        camera_id="cam1",
        path=relative,
        media_uri=f"/media/{relative}",
        start=start,
        end=start + timedelta(seconds=seconds),
        duration=float(seconds),
        size=size,
        mtime=start.timestamp(),
    )


def _probe(
    duration: float,
    codec: str = "h264",
    size: tuple[int, int] = (160, 120),
    audio: bool = False,
):
    def probe(_path: Path) -> dict[str, object]:
        streams: list[dict[str, object]] = [
            {"codec_type": "video", "codec_name": codec, "width": size[0], "height": size[1]}
        ]
        if audio:
            streams.append({"codec_type": "audio", "codec_name": "aac"})
        return {"format": {"duration": str(duration)}, "streams": streams}

    return probe


def _exporter(base: Path, **kwargs: object) -> RecordingExporter:
    exports = base / "exports"
    defaults: dict[str, object] = {
        "base_path": base,
        "exports_dir": exports,
        "max_range_seconds": 3600,
        "max_bytes": 1024 * 1024,
        "max_threads": 2,
        "temp_dir": base / "scratch",
    }
    defaults.update(kwargs)
    return RecordingExporter(**defaults)  # type: ignore[arg-type]


def _capture_run(commands: list[list[str]], lists: list[str], create_output: bool = True):
    async def run(command: list[str]) -> None:
        commands.append(list(command))
        list_path = Path(command[command.index("-i") + 1])
        lists.append(list_path.read_text(encoding="utf-8"))
        if create_output:
            Path(command[-1]).write_bytes(b"export-bytes")

    return run


def _base_time() -> datetime:
    return datetime(2026, 12, 11, 10, 0).astimezone()


async def test_export_spans_segments_and_clips_to_requested_boundaries(tmp_path: Path) -> None:
    base = _base_time()
    spans = [
        _span(tmp_path, "2026-12-11_10-00-00.mp4", base, 60),
        _span(tmp_path, "2026-12-11_10-01-00.mp4", base + timedelta(minutes=1), 60),
        _span(tmp_path, "2026-12-11_10-02-00.mp4", base + timedelta(minutes=2), 60),
    ]
    commands: list[list[str]] = []
    lists: list[str] = []
    exporter = _exporter(tmp_path, probe=_probe(60.0), run=_capture_run(commands, lists))

    start = base + timedelta(seconds=30)
    end = base + timedelta(seconds=135)
    result = await exporter.export("cam1", spans, start, end)

    assert result.path == tmp_path / "exports" / f"{result.path.stem}.mp4"
    assert result.path.is_file()
    assert not list((tmp_path / "exports").glob("*.part.mp4"))
    assert lists and all(
        name in lists[0] for name in ("_10-00-00.mp4", "_10-01-00.mp4", "_10-02-00.mp4")
    )
    command = commands[0]
    assert command[command.index("-ss") + 1] == "30.0"
    assert command[command.index("-t") + 1] == "105.0"


async def test_export_leaves_source_segments_unchanged(tmp_path: Path) -> None:
    base = _base_time()
    spans = [
        _span(tmp_path, "2026-12-11_10-00-00.mp4", base, 60),
        _span(tmp_path, "2026-12-11_10-01-00.mp4", base + timedelta(minutes=1), 60),
    ]
    before = {span.path: (tmp_path / span.path).stat() for span in spans}
    exporter = _exporter(tmp_path, probe=_probe(60.0), run=_capture_run([], []))
    await exporter.export("cam1", spans, base + timedelta(seconds=10), base + timedelta(seconds=90))
    for span in spans:
        stat = (tmp_path / span.path).stat()
        assert (stat.st_size, stat.st_mtime_ns) == (
            before[span.path].st_size,
            before[span.path].st_mtime_ns,
        )


async def test_export_reencodes_only_when_signatures_differ(tmp_path: Path) -> None:
    base = _base_time()
    spans = [
        _span(tmp_path, "2026-12-11_10-00-00.mp4", base, 60),
        _span(tmp_path, "2026-12-11_10-01-00.mp4", base + timedelta(minutes=1), 60),
    ]
    same_commands: list[list[str]] = []
    await _exporter(tmp_path, probe=_probe(60.0), run=_capture_run(same_commands, [])).export(
        "cam1", spans, base, base + timedelta(seconds=90)
    )
    assert "-c" in same_commands[0] and "copy" in same_commands[0]
    assert "libx264" not in same_commands[0]

    different_commands: list[list[str]] = []

    def mixed_probe(path: Path) -> dict[str, object]:
        if path.name.endswith("_10-00-00.mp4"):
            return _probe(60.0)(path)
        return _probe(60.0, codec="hevc", size=(320, 240), audio=True)(path)

    await _exporter(tmp_path, probe=mixed_probe, run=_capture_run(different_commands, [])).export(
        "cam1", spans, base, base + timedelta(seconds=90)
    )
    command = different_commands[0]
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-c:a") + 1] == "aac"


async def test_export_rejects_uncovered_range_with_409(tmp_path: Path) -> None:
    base = _base_time()
    spans = [
        _span(tmp_path, "2026-12-11_10-00-00.mp4", base, 20),
        _span(tmp_path, "2026-12-11_10-00-30.mp4", base + timedelta(seconds=30), 20),
    ]

    def probe(path: Path) -> dict[str, object]:
        return _probe(20.0)(path)

    exporter = _exporter(tmp_path, probe=probe, run=_capture_run([], []))
    with pytest.raises(ExportError) as excinfo:
        await exporter.export("cam1", spans, base, base + timedelta(seconds=50))
    assert excinfo.value.status_code == 409
    assert "10:00:20" in excinfo.value.detail and "10:00:30" in excinfo.value.detail


async def test_export_cleans_temp_and_partial_files_on_failure(tmp_path: Path) -> None:
    base = _base_time()
    spans = [_span(tmp_path, "2026-12-11_10-00-00.mp4", base, 60)]
    scratch = tmp_path / "scratch"

    async def failing_run(_command: list[str]) -> None:
        raise ExportError(503, "ffmpeg failed")

    exporter = _exporter(tmp_path, probe=_probe(60.0), run=failing_run, temp_dir=scratch)
    with pytest.raises(ExportError):
        await exporter.export(
            "cam1", spans, base + timedelta(seconds=10), base + timedelta(seconds=50)
        )
    assert not list((tmp_path / "exports").glob("*.part.mp4"))
    assert not list((tmp_path / "exports").glob("*.tmp"))
    assert not scratch.exists()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are required",
)
async def test_real_ffmpeg_export_matches_requested_duration(tmp_path: Path) -> None:
    base = _base_time()
    spans = []
    for offset in (0, 2, 4):
        name = f"2026-12-11_10-00-{offset:02d}.mp4"
        path = tmp_path / "continuous" / "cam1" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x120:rate=10",
                "-t",
                "2",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                str(path),
            ],
            check=True,
        )
        spans.append(
            SegmentSpan(
                camera_id="cam1",
                path=f"continuous/cam1/{name}",
                media_uri=f"/media/continuous/cam1/{name}",
                start=base + timedelta(seconds=offset),
                end=base + timedelta(seconds=offset + 2),
                duration=2.0,
                size=path.stat().st_size,
                mtime=os.path.getmtime(path),
            )
        )

    exporter = _exporter(tmp_path, max_range_seconds=60, temp_dir=tmp_path / "scratch")
    result = await exporter.export(
        "cam1", spans, base + timedelta(seconds=1), base + timedelta(seconds=5)
    )
    probed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(result.path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert abs(float(probed.stdout.strip()) - 4.0) <= 1.0
