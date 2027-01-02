"""Per-camera audio capability detection with bounded, cached ffprobe probes."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.audio_probe import AudioStreamProbe, probe_audio_stream
from lookout.domain.audio import explain_audio_unavailable

Clock = Callable[[], Any]


def _aware_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


class CameraAudioCapabilityDetector:
    """Inspect bounded local media candidates and cache one capability per camera."""

    def __init__(
        self,
        ffprobe_path: str = "ffprobe",
        ttl_seconds: float = 300.0,
        runner: Callable[..., Any] | None = None,
        clock: Clock | None = None,
        timeout_seconds: float = 10.0,
        max_candidates: int = 3,
    ) -> None:
        self.ffprobe_path = ffprobe_path
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._runner = runner
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.max_candidates = max(1, int(max_candidates))
        self._cache: dict[str, dict[str, Any]] = {}
        self._checked_at: dict[str, datetime] = {}
        self._lock = threading.RLock()

    def _now(self) -> datetime:
        try:
            return _aware_utc(self._clock())
        except Exception:  # noqa: BLE001 - a broken clock is best effort
            return datetime.now(UTC)

    def _probe(self, target: str) -> AudioStreamProbe:
        try:
            return probe_audio_stream(
                target,
                ffprobe_path=self.ffprobe_path,
                runner=self._runner,
                timeout_seconds=self.timeout_seconds,
            )
        except Exception:  # noqa: BLE001 - probing is best effort
            return AudioStreamProbe(False, None, "media_unprobeable")

    @staticmethod
    def _capability(
        *,
        has_audio: bool | None,
        codec: str | None,
        sample_rate: int | None,
        reason: str | None,
        source: str | None,
        last_checked: str,
    ) -> dict[str, Any]:
        explanation = explain_audio_unavailable(reason) if has_audio is not True else None
        return {
            "available": True,
            "has_audio": has_audio,
            "codec": codec,
            "sample_rate": sample_rate,
            "last_checked": last_checked,
            "reason": reason,
            "source": source,
            "cached": False,
            "explanation": explanation,
        }

    @staticmethod
    def _normalize_candidates(
        candidates: Iterable[Any], limit: int
    ) -> list[tuple[str | None, str]]:
        normalized: list[tuple[str | None, str]] = []
        for item in candidates:
            if isinstance(item, Mapping):
                source = item.get("source")
                target = item.get("target")
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                source, target = item[0], item[1]
            else:
                continue
            if target is None:
                continue
            text = str(target)
            if not text:
                continue
            normalized.append((str(source) if source is not None else None, text))
            if len(normalized) >= limit:
                break
        return normalized

    def detect(
        self,
        camera_id: Any,
        candidates: Iterable[Any] = (),
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Return the cached or freshly probed audio capability for one camera."""
        key = str(camera_id)
        now = self._now()
        with self._lock:
            cached = self._cache.get(key)
            checked_at = self._checked_at.get(key)
            if (
                not force
                and cached is not None
                and checked_at is not None
                and (now - checked_at).total_seconds() < self.ttl_seconds
            ):
                result = dict(cached)
                result["cached"] = True
                return result

        last_checked = now.isoformat()
        normalized = self._normalize_candidates(candidates, self.max_candidates)
        if not normalized:
            result = self._capability(
                has_audio=None,
                codec=None,
                sample_rate=None,
                reason="no_media",
                source=None,
                last_checked=last_checked,
            )
        else:
            measured: dict[str, Any] | None = None
            unprobeable: dict[str, Any] | None = None
            for source, target in normalized:
                probe = self._probe(target)
                if probe.has_audio:
                    measured = self._capability(
                        has_audio=True,
                        codec=probe.codec_name,
                        sample_rate=probe.sample_rate,
                        reason=None,
                        source=source,
                        last_checked=last_checked,
                    )
                    break
                if probe.reason == "no_audio_track":
                    if measured is None:
                        measured = self._capability(
                            has_audio=False,
                            codec=None,
                            sample_rate=None,
                            reason="no_audio_track",
                            source=source,
                            last_checked=last_checked,
                        )
                elif unprobeable is None:
                    unprobeable = self._capability(
                        has_audio=False,
                        codec=None,
                        sample_rate=None,
                        reason="media_unprobeable",
                        source=source,
                        last_checked=last_checked,
                    )
            result = (
                measured
                or unprobeable
                or self._capability(
                    has_audio=None,
                    codec=None,
                    sample_rate=None,
                    reason="no_media",
                    source=None,
                    last_checked=last_checked,
                )
            )

        with self._lock:
            self._cache[key] = dict(result)
            self._checked_at[key] = now
        return dict(result)

    def snapshot(self, camera_id: Any | None = None) -> Any:
        """Return a cached capability copy without ever invoking ffprobe."""
        with self._lock:
            if camera_id is None:
                return {key: {**dict(value), "cached": True} for key, value in self._cache.items()}
            cached = self._cache.get(str(camera_id))
            if cached is None:
                return None
            return {**dict(cached), "cached": True}

    def invalidate(self, camera_id: Any | None = None) -> None:
        """Clear one camera's cached capability, or every entry when ``None``."""
        with self._lock:
            if camera_id is None:
                self._cache.clear()
                self._checked_at.clear()
                return
            key = str(camera_id)
            self._cache.pop(key, None)
            self._checked_at.pop(key, None)


def resolve_camera_audio_candidates(
    camera_id: str,
    camera: Any,
    *,
    storage_base: Path | str | None,
    recorder_entry: Mapping[str, Any] | None = None,
    include_stream: bool = False,
) -> list[tuple[str, str]]:
    """Resolve bounded local audio probe candidates ordered newest clip first."""
    candidates: list[tuple[str, str]] = []
    if storage_base is not None and str(storage_base).strip():
        events_dir = Path(storage_base) / "events"
        try:
            matches = [path for path in events_dir.glob(f"{camera_id}_*.mp4") if path.is_file()]
            if matches:
                newest = max(matches, key=lambda path: path.stat().st_mtime)
                candidates.append(("clip", str(newest)))
        except OSError:
            pass
    if isinstance(recorder_entry, Mapping):
        segment = recorder_entry.get("last_segment_path")
        if isinstance(segment, str) and segment.strip():
            try:
                if Path(segment).is_file():
                    candidates.append(("segment", segment))
            except OSError:
                pass
    if include_stream and camera is not None:
        stream_url = getattr(camera, "stream_url", None)
        if isinstance(stream_url, str) and stream_url.strip():
            candidates.append(("stream", stream_url.strip()))
    return candidates


__all__ = [
    "CameraAudioCapabilityDetector",
    "resolve_camera_audio_candidates",
]
