"""Read-only FFmpeg range-export adapter for continuous recordings.

The exporter composes covering segments with the concat demuxer, clips to the
requested boundaries, and writes a single new file under ``<base>/exports``.
Source segments are opened read-only and never mutated.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

from lookout.domain.recordings import SegmentSpan, uncovered_ranges
from lookout.media_paths import resolve_relative_media_path

ProbeFn = Callable[[Path], "dict[str, object] | Awaitable[dict[str, object]]"]
RunFn = Callable[[Sequence[str]], "Awaitable[None] | None"]


class ExportError(Exception):
    """An export failure with the HTTP status the route should surface."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class ExportResult:
    """The finished export written under ``exports_dir``."""

    path: Path
    size: int
    range_seconds: float


def _probe_duration(probed: dict[str, object]) -> float | None:
    raw = probed.get("duration")
    if raw is None:
        fmt = probed.get("format")
        if isinstance(fmt, dict):
            raw = fmt.get("duration")
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _signature(probed: dict[str, object]) -> tuple[tuple[object, ...], ...]:
    streams = probed.get("streams")
    if not isinstance(streams, list):
        return ()
    signature: list[tuple[object, ...]] = []
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        signature.append(
            (
                stream.get("codec_type"),
                stream.get("codec_name"),
                stream.get("width"),
                stream.get("height"),
            )
        )
    return tuple(sorted(signature, key=repr))


def _has_audio(probed: dict[str, object]) -> bool:
    streams = probed.get("streams")
    if not isinstance(streams, list):
        return False
    return any(
        isinstance(stream, dict) and stream.get("codec_type") == "audio" for stream in streams
    )


class RecordingExporter:
    """Compose a bounded range from read-only continuous segments."""

    def __init__(
        self,
        base_path: str | Path,
        exports_dir: str | Path,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        max_range_seconds: int = 21600,
        max_bytes: int = 4 * 1024**3,
        max_threads: int = 2,
        temp_dir: str | None = None,
        probe: ProbeFn | None = None,
        run: RunFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base_path = Path(base_path)
        self.exports_dir = Path(exports_dir)
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.max_range_seconds = max_range_seconds
        self.max_bytes = max_bytes
        self.max_threads = max_threads
        self.temp_dir = Path(temp_dir) if temp_dir else None
        self._probe = probe
        self._run = run
        self._clock = clock

    @property
    def available(self) -> bool:
        return shutil.which(self.ffmpeg_path) is not None

    def _resolve_source(self, span: SegmentSpan) -> Path:
        resolved = resolve_relative_media_path(self.base_path, span.path)
        if resolved is None or not resolved.is_file():
            raise ExportError(400, "segment path outside allowed directory")
        return resolved

    async def _probe_one(self, path: Path) -> dict[str, object]:
        try:
            if self._probe is not None:
                result = self._probe(path)
                if inspect.isawaitable(result):
                    result = await result
                return dict(result)
            return await asyncio.to_thread(self._default_probe, path)
        except ExportError:
            raise
        except Exception as exc:  # noqa: BLE001 - probe failure is surfaced as 503
            raise ExportError(503, f"ffprobe failed: {exc}") from exc

    def _default_probe(self, path: Path) -> dict[str, object]:
        proc = subprocess.run(
            [
                self.ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "ffprobe exited non-zero")
        return cast(dict[str, object], json.loads(proc.stdout or "{}"))

    def requires_reencode(self, signatures: Sequence[object]) -> bool:
        if not signatures:
            return True
        first = signatures[0]
        return any(signature != first for signature in signatures[1:])

    def build_concat_list(self, paths: Sequence[Path]) -> str:
        lines = []
        for path in paths:
            escaped = str(path).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        return "\n".join(lines) + "\n"

    def build_ffmpeg_command(
        self,
        list_path: Path,
        output_path: Path,
        offset: float,
        duration: float,
        reencode: bool = False,
        has_audio: bool = False,
    ) -> list[str]:
        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-ss",
            f"{offset:.1f}",
            "-t",
            f"{duration:.1f}",
        ]
        if reencode:
            command.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    "-map",
                    "0:v:0",
                ]
            )
            if has_audio:
                command.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "96k"])
            else:
                command.append("-an")
        else:
            command.extend(["-c", "copy"])
        command.extend(
            [
                "-movflags",
                "+faststart",
                "-threads",
                str(self.max_threads),
                "-y",
                str(output_path),
            ]
        )
        return command

    async def _run_process(self, command: Sequence[str]) -> None:
        preexec = (lambda: os.nice(10)) if os.name == "posix" else None
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=preexec,
        )
        try:
            _stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGTERM)
                    else:  # pragma: no cover - non-POSIX fallback
                        process.terminate()
                with contextlib.suppress(Exception):
                    await process.wait()
            raise
        if process.returncode != 0:
            detail = (stderr or b"").decode("utf-8", "replace").strip()
            raise ExportError(503, f"ffmpeg failed: {detail[:200] or 'unknown error'}")

    async def export(
        self,
        camera_id: str,
        spans: Sequence[SegmentSpan],
        start: datetime,
        end: datetime,
    ) -> ExportResult:
        range_seconds = (end - start).total_seconds()
        if range_seconds <= 0:
            raise ExportError(400, "Export end must be after start")
        if range_seconds > self.max_range_seconds:
            hours = range_seconds / 3600.0
            raise ExportError(
                400,
                f"Export range is {hours:.1f} h; the configured cap is {self.max_range_seconds} s",
            )

        total_bytes = sum(max(0, span.size) for span in spans)
        if total_bytes > self.max_bytes:
            needed_mb = total_bytes / (1024 * 1024)
            budget_mb = self.max_bytes / (1024 * 1024)
            raise ExportError(
                400,
                f"Export needs {total_bytes} bytes ({needed_mb:.1f} MB) of source "
                f"segments; the configured budget is {self.max_bytes} bytes "
                f"({budget_mb:.1f} MB)",
            )
        if not spans:
            raise ExportError(409, "Export range has no continuous recording")

        sources = [self._resolve_source(span) for span in spans]

        semaphore = asyncio.Semaphore(8)

        async def probe_source(path: Path) -> dict[str, object]:
            async with semaphore:
                return await self._probe_one(path)

        probed = await asyncio.gather(*(probe_source(path) for path in sources))
        actual_spans: list[SegmentSpan] = []
        for span, details in zip(spans, probed, strict=False):
            duration = _probe_duration(details)
            actual_end = (
                span.start + timedelta(seconds=duration) if duration is not None else span.end
            )
            actual_spans.append(
                SegmentSpan(
                    camera_id=span.camera_id,
                    path=span.path,
                    media_uri=span.media_uri,
                    start=span.start,
                    end=actual_end,
                    duration=(actual_end - span.start).total_seconds(),
                    size=span.size,
                    mtime=span.mtime,
                    in_progress=span.in_progress,
                )
            )

        holes = uncovered_ranges(actual_spans, start, end)
        if holes:
            raise ExportError(
                409,
                f"Range has no recording between {holes[0]['start']} and {holes[0]['end']}",
            )

        signatures = [_signature(details) for details in probed]
        reencode = self.requires_reencode(signatures)
        has_audio = any(_has_audio(details) for details in probed)

        self.exports_dir.mkdir(parents=True, exist_ok=True)
        export_id = os.urandom(16).hex()
        final_path = self.exports_dir / f"{export_id}.mp4"
        part_path = self.exports_dir / f"{export_id}.part.mp4"

        offset = max(0.0, (start - spans[0].start).total_seconds())
        temp_root = None
        temp_root_created = False
        if self.temp_dir is not None:
            try:
                temp_root_created = not self.temp_dir.exists()
                self.temp_dir.mkdir(parents=True, exist_ok=True)
                temp_root = str(self.temp_dir)
            except OSError:
                temp_root = None
                temp_root_created = False

        try:
            with tempfile.TemporaryDirectory(dir=temp_root) as scratch:
                list_path = Path(scratch) / "list.txt"
                list_path.write_text(self.build_concat_list(sources), encoding="utf-8")
                command = self.build_ffmpeg_command(
                    list_path,
                    part_path,
                    offset,
                    range_seconds,
                    reencode,
                    has_audio,
                )
                if self._run is not None:
                    result = self._run(command)
                    if hasattr(result, "__await__"):
                        await result  # type: ignore[misc]
                else:
                    await self._run_process(command)
            os.replace(part_path, final_path)
        finally:
            with contextlib.suppress(OSError):
                part_path.unlink()
            for leftover in self.exports_dir.glob(f"{export_id}.*.tmp"):
                with contextlib.suppress(OSError):
                    leftover.unlink()
            if temp_root_created and self.temp_dir is not None:
                with contextlib.suppress(OSError):
                    self.temp_dir.rmdir()

        return ExportResult(
            path=final_path,
            size=final_path.stat().st_size,
            range_seconds=range_seconds,
        )
