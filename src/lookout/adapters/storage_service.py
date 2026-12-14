"""Storage service: telemetry reporting, quota monitoring, and FIFO looping retention daemon."""

import asyncio
import contextlib
import logging
import os
import shutil
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.audit import AuditLogger
from lookout.config.schema import ContinuousRecordingConfig, StorageConfig
from lookout.domain.models import CameraEvent, EvictionResult, StorageStatus
from lookout.domain.storage import (
    GIB_BYTES,
    CameraStorageLimits,
    CameraStorageUsage,
    MediaClassUsage,
    summarize_usage,
)
from lookout.media_inventory import (
    iter_export_records,
    scan_continuous,
    scan_event_refs,
    scan_exports,
)
from lookout.media_paths import media_path_candidates, unlink_contained
from lookout.ports.egress import MediaArchivalPort, StorageServicePort

logger = logging.getLogger(__name__)

_USAGE_CACHE_SECONDS = 5.0


class NoOpMediaArchivalAdapter(MediaArchivalPort):
    """Default pass-through implementation of MediaArchivalPort."""

    async def on_pre_evict(self, event: CameraEvent, file_paths: list[Path]) -> None:
        """No-op pre-eviction hook."""
        return None


class StorageService(StorageServicePort):
    """Storage telemetry, volume capacity monitoring, and two-tier FIFO looping retention daemon."""

    def __init__(
        self,
        config: StorageConfig,
        repository: Any,
        audit_logger: AuditLogger | None = None,
        archival_adapter: MediaArchivalPort | None = None,
        continuous_config: Any | None = None,
        cameras: Sequence[Any] = (),
        **kwargs: Any,
    ) -> None:
        self.config = config
        self.repository = repository
        self.audit_logger = audit_logger
        self.archival_adapter = archival_adapter or NoOpMediaArchivalAdapter()
        if continuous_config is None:
            continuous_config = kwargs.get("continuous_recording_config")
        if continuous_config is None:
            continuous_config = ContinuousRecordingConfig()
        self.continuous_config = continuous_config
        self.cameras: list[Any] = list(cameras)
        self._task: asyncio.Task[None] | None = None
        self._running: bool = False
        self._camera_states: dict[str, dict[str, Any]] = {}
        self._usage_cache: dict[str, tuple[float, CameraStorageUsage]] = {}

    def refresh_cameras(self, cameras: Sequence[Any]) -> None:
        """Replace the configured camera list used for per-camera limits."""
        self.cameras = list(cameras or [])
        self.invalidate_camera_usage()

    def invalidate_camera_usage(self, camera_id: str | None = None) -> None:
        """Drop cached usage for one camera (or all cameras)."""
        if camera_id is None:
            self._usage_cache.clear()
        else:
            self._usage_cache.pop(camera_id, None)

    def camera_quota_state(self, camera_id: str) -> dict[str, Any]:
        """Return the last cached quota-enforcement state for one camera."""
        return dict(self._camera_states.get(camera_id) or {})

    def _camera_config(self, camera_id: str) -> Any | None:
        for camera in self.cameras:
            if str(getattr(camera, "id", "")) == camera_id:
                return camera
        return None

    def effective_camera_limits(self, camera_id: str) -> CameraStorageLimits:
        """Merge a camera's retention override with the global values."""
        retention = getattr(self._camera_config(camera_id), "retention", None)
        global_days = int(getattr(self.continuous_config, "retention_days", 1) or 1)
        global_hours = int(getattr(self.continuous_config, "export_retention_hours", 24) or 24)
        overridden: list[str] = []
        days = global_days
        hours = global_hours
        max_gb: float | None = None
        max_segments: int | None = None
        max_exports: int | None = None
        max_event_clips: int | None = None
        if retention is not None:
            if retention.continuous_retention_days is not None:
                days = int(retention.continuous_retention_days)
                overridden.append("continuous_retention_days")
            if retention.export_retention_hours is not None:
                hours = int(retention.export_retention_hours)
                overridden.append("export_retention_hours")
            if retention.max_storage_gb is not None:
                max_gb = float(retention.max_storage_gb)
                overridden.append("max_storage_gb")
            if retention.max_segments is not None:
                max_segments = int(retention.max_segments)
                overridden.append("max_segments")
            if retention.max_exports is not None:
                max_exports = int(retention.max_exports)
                overridden.append("max_exports")
            if retention.max_event_clips is not None:
                max_event_clips = int(retention.max_event_clips)
                overridden.append("max_event_clips")
        return CameraStorageLimits(
            continuous_retention_days=days,
            export_retention_hours=hours,
            max_storage_gb=max_gb,
            max_segments=max_segments,
            max_exports=max_exports,
            max_event_clips=max_event_clips,
            overridden=tuple(overridden),
        )

    def _camera_ids(self) -> list[str]:
        ids: list[str] = []
        for camera in self.cameras:
            camera_id = str(getattr(camera, "id", "") or "")
            if camera_id and camera_id not in ids:
                ids.append(camera_id)
        continuous = Path(self.config.base_path) / "continuous"
        if continuous.is_dir():
            try:
                for entry in sorted(continuous.iterdir()):
                    if entry.is_dir() and entry.name not in ids:
                        ids.append(entry.name)
            except OSError:
                pass
        return ids

    def _camera_name(self, camera_id: str) -> str:
        camera = self._camera_config(camera_id)
        name = getattr(camera, "name", None) if camera is not None else None
        return str(name or camera_id)

    async def _build_camera_usage(
        self,
        camera_id: str,
        now: datetime,
        exports: dict[str, MediaClassUsage],
    ) -> CameraStorageUsage:
        base = Path(self.config.base_path)
        try:
            continuous = scan_continuous(base, camera_id, now=now)
        except Exception as exc:  # noqa: BLE001 - one camera must not break the endpoint
            logger.warning("Continuous storage scan failed for %s: %s", camera_id, exc)
            continuous = MediaClassUsage()
        event_usage = MediaClassUsage()
        repository = self.repository
        lister = getattr(repository, "list_camera_media_references", None)
        if callable(lister):
            try:
                references = lister(camera_id)
                if hasattr(references, "__await__"):
                    references = await references
                event_usage = scan_event_refs(base, references)
            except Exception as exc:  # noqa: BLE001 - event media is best effort
                logger.warning("Event media scan failed for %s: %s", camera_id, exc)
        classes = {
            "continuous": continuous,
            "exports": exports.get(camera_id, MediaClassUsage()),
            "event_clips": event_usage,
        }
        limits = self.effective_camera_limits(camera_id)
        quota_bytes = (
            int(limits.max_storage_gb * GIB_BYTES) if limits.max_storage_gb is not None else None
        )
        state = self._camera_states.get(camera_id, {})
        extra = tuple(state.get("over_quota_classes") or ()) if state.get("over_quota") else ()
        usage = summarize_usage(
            classes,
            limits,
            camera_id=camera_id,
            camera_name=self._camera_name(camera_id),
            now=now,
            quota_bytes=quota_bytes,
            extra_over_quota_classes=extra,
        )
        return usage

    def get_unattributed_exports(self) -> dict[str, int]:
        """Return legacy export count/bytes without a durable manifest."""
        _exports, unattributed = scan_exports(Path(self.config.base_path))
        return unattributed

    async def get_camera_usage(
        self, camera_id: str, now: datetime | None = None
    ) -> CameraStorageUsage | None:
        """Return one camera's inventory, or ``None`` when it has never existed."""
        moment = now or datetime.now(UTC)
        cached = self._usage_cache.get(camera_id)
        if cached is not None and time.time() - cached[0] < _USAGE_CACHE_SECONDS:
            return cached[1]
        if camera_id not in self._camera_ids():
            return None
        exports, _unattributed = scan_exports(Path(self.config.base_path))
        usage = await self._build_camera_usage(camera_id, moment, exports)
        self._usage_cache[camera_id] = (time.time(), usage)
        return usage

    async def get_camera_usages(self, now: datetime | None = None) -> list[CameraStorageUsage]:
        """Return every configured/observed camera's inventory."""
        moment = now or datetime.now(UTC)
        exports, _unattributed = scan_exports(Path(self.config.base_path))
        usages: list[CameraStorageUsage] = []
        for camera_id in self._camera_ids():
            cached = self._usage_cache.get(camera_id)
            if cached is not None and time.time() - cached[0] < _USAGE_CACHE_SECONDS:
                usages.append(cached[1])
                continue
            usage = await self._build_camera_usage(camera_id, moment, exports)
            self._usage_cache[camera_id] = (time.time(), usage)
            usages.append(usage)
        return usages

    def _quota_files(self, root: Path) -> list[Path]:
        if not root.is_dir():
            return []
        try:
            return [path for path in root.rglob("*") if path.is_file()]
        except OSError:
            return []

    def _delete_quota_path(self, base: Path, path: Path) -> tuple[int, bool]:
        try:
            relative = path.relative_to(base).as_posix()
        except ValueError:
            return 0, False
        try:
            size = path.stat().st_size
        except OSError:
            return 0, False
        removed, _reason = unlink_contained(base, relative)
        return (size, True) if removed else (0, False)

    def enforce_camera_quota(self, camera_id: str, now: datetime | None = None) -> dict[str, Any]:
        """Filesystem-only per-camera quota enforcement; never touches event media."""
        moment = now or datetime.now(UTC)
        timestamp = moment.timestamp()
        base = Path(self.config.base_path)
        camera_root = base / "continuous" / camera_id
        limits = self.effective_camera_limits(camera_id)
        segment_seconds = max(1, int(getattr(self.continuous_config, "segment_seconds", 60) or 60))
        deleted_files = 0
        bytes_freed = 0

        files = self._quota_files(camera_root)
        protected: set[Path] = set()
        if files:
            newest = max(files, key=lambda path: self._mtime(path))
            protected.add(newest)
            for path in files:
                if timestamp - self._mtime(path) < 2 * segment_seconds:
                    protected.add(path)

        expired_cutoff = timestamp - float(limits.continuous_retention_days) * 86400.0
        for path in sorted(files, key=self._mtime):
            if path in protected:
                continue
            if self._mtime(path) >= expired_cutoff:
                continue
            size, removed = self._delete_quota_path(base, path)
            if removed:
                deleted_files += 1
                bytes_freed += size
        files = self._quota_files(camera_root)

        if limits.max_segments is not None:
            while len(files) > limits.max_segments:
                eligible = [path for path in files if path not in protected]
                if not eligible:
                    break
                victim = min(eligible, key=self._mtime)
                size, removed = self._delete_quota_path(base, victim)
                if not removed:
                    break
                deleted_files += 1
                bytes_freed += size
                files.remove(victim)

        exports_root = base / "exports"
        export_records = [
            record for record in iter_export_records(exports_root) if record.camera_id == camera_id
        ]
        export_records.sort(key=lambda record: (record.start, record.export_id))
        export_bytes = 0
        for record in export_records:
            try:
                export_bytes += record.path.stat().st_size
            except OSError:
                continue

        def _delete_export(record: Any) -> bool:
            nonlocal deleted_files, bytes_freed, export_bytes
            try:
                size = record.path.stat().st_size
            except OSError:
                return False
            removed, _reason = unlink_contained(base, f"exports/{record.export_id}.mp4")
            if not removed:
                return False
            unlink_contained(base, f"exports/{record.export_id}.json")
            deleted_files += 1
            bytes_freed += size
            export_bytes = max(0, export_bytes - size)
            return True

        if limits.max_exports is not None:
            while len(export_records) > limits.max_exports:
                if not _delete_export(export_records.pop(0)):
                    break

        if limits.max_storage_gb is not None:
            cap_bytes = int(limits.max_storage_gb * GIB_BYTES)
            continuous_bytes = sum(self._file_size(path) for path in files)
            while export_records and continuous_bytes + export_bytes > cap_bytes:
                if not _delete_export(export_records.pop(0)):
                    break
            while continuous_bytes + export_bytes > cap_bytes:
                eligible = [path for path in files if path not in protected]
                if not eligible:
                    break
                victim = min(eligible, key=self._mtime)
                size, removed = self._delete_quota_path(base, victim)
                if not removed:
                    break
                deleted_files += 1
                bytes_freed += size
                continuous_bytes = max(0, continuous_bytes - size)
                files.remove(victim)

        continuous_count = len(files)
        continuous_bytes = sum(self._file_size(path) for path in files)
        over_quota_classes: list[str] = []
        if limits.max_segments is not None and continuous_count > limits.max_segments:
            over_quota_classes.append("continuous")
        if limits.max_exports is not None and len(export_records) > limits.max_exports:
            over_quota_classes.append("exports")
        if limits.max_storage_gb is not None and continuous_bytes + export_bytes > int(
            limits.max_storage_gb * GIB_BYTES
        ):
            if continuous_bytes > 0:
                over_quota_classes.append("continuous")
            if export_bytes > 0:
                over_quota_classes.append("exports")
        over_quota = bool(over_quota_classes)
        protected_only = bool(protected) and any(cls == "continuous" for cls in over_quota_classes)
        if over_quota:
            reason = "protected_only" if protected_only else "quota_met"
        else:
            reason = "quota_met"
        state = {
            "over_quota": over_quota,
            "over_quota_classes": over_quota_classes,
            "deleted_files": deleted_files,
            "bytes_freed": bytes_freed,
            "reason": reason,
            "checked_at": moment.isoformat(),
        }
        self._camera_states[camera_id] = state
        self.invalidate_camera_usage(camera_id)
        return state

    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime_ns / 1_000_000_000
        except OSError:
            return 0.0

    @staticmethod
    def _file_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def get_storage_status(self) -> StorageStatus:
        """Calculate and return formatted storage metrics, quota limits, and dual-tier telemetry."""
        base_path = Path(self.config.base_path)

        # 1. Local Tier directory breakdown and total
        media_breakdown: dict[str, int] = {
            "recordings": 0,
            "snapshots": 0,
            "events": 0,
            "hls": 0,
            "continuous": 0,
            "exports": 0,
        }
        media_total = 0
        if base_path.exists():
            for sub in ("recordings", "snapshots", "events", "hls", "continuous", "exports"):
                sub_dir = base_path / sub
                if sub_dir.is_dir():
                    size = sum(f.stat().st_size for f in sub_dir.rglob("*") if f.is_file())
                    media_breakdown[sub] = size
                    media_total += size
                elif sub_dir.is_file():
                    size = sub_dir.stat().st_size
                    media_breakdown[sub] = size
                    media_total += size

        # 2. Local volume capacity
        vol_total = 0
        vol_used = 0
        vol_avail = 0
        vol_used_pct = 0.0
        try:
            stat_target = base_path if base_path.exists() else base_path.parent
            if stat_target.exists():
                disk = shutil.disk_usage(str(stat_target))
                vol_total = disk.total
                vol_used = disk.used
                vol_avail = disk.free
                vol_used_pct = round((disk.used / disk.total) * 100.0, 2) if disk.total > 0 else 0.0
        except Exception:
            pass

        max_storage_bytes = int(self.config.max_storage_gb * (1024**3))
        if vol_total > 0 and self.config.max_storage_percent:
            pct_bytes = int(vol_total * (self.config.max_storage_percent / 100.0))
            if pct_bytes < max_storage_bytes:
                max_storage_bytes = pct_bytes

        media_quota_used_pct = (
            round((media_total / max_storage_bytes) * 100.0, 2) if max_storage_bytes > 0 else 0.0
        )
        is_warning = (
            media_quota_used_pct >= self.config.warning_threshold_percent
            or vol_used_pct >= self.config.warning_threshold_percent
        )

        # 3. Archive Tier telemetry
        arch_enabled = bool(self.config.archive_enabled)
        arch_path_str = self.config.archive_path
        arch_available = False
        arch_vol_total = 0
        arch_vol_used = 0
        arch_vol_avail = 0
        arch_vol_used_pct = 0.0
        arch_media_total = 0
        arch_breakdown: dict[str, int] = {"recordings": 0, "snapshots": 0, "events": 0}
        arch_max_storage_bytes = 0
        arch_quota_used_pct = 0.0
        arch_is_warning = False

        if arch_enabled and arch_path_str:
            arch_p = Path(arch_path_str)
            if arch_p.exists():
                arch_available = os.access(str(arch_p), os.W_OK)
                try:
                    arch_disk = shutil.disk_usage(str(arch_p))
                    arch_vol_total = arch_disk.total
                    arch_vol_used = arch_disk.used
                    arch_vol_avail = arch_disk.free
                    arch_vol_used_pct = (
                        round((arch_disk.used / arch_disk.total) * 100.0, 2)
                        if arch_disk.total > 0
                        else 0.0
                    )
                except Exception:
                    pass

                for sub in ("recordings", "snapshots", "events"):
                    s_dir = arch_p / sub
                    if s_dir.is_dir():
                        size = sum(f.stat().st_size for f in s_dir.rglob("*") if f.is_file())
                        arch_breakdown[sub] = size
                        arch_media_total += size
                    elif s_dir.is_file():
                        size = s_dir.stat().st_size
                        arch_breakdown[sub] = size
                        arch_media_total += size

                if self.config.archive_max_storage_gb is not None:
                    arch_max_storage_bytes = int(self.config.archive_max_storage_gb * (1024**3))
                elif self.config.archive_max_storage_percent is not None and arch_vol_total > 0:
                    arch_max_storage_bytes = int(
                        arch_vol_total * (self.config.archive_max_storage_percent / 100.0)
                    )

                if (
                    self.config.archive_max_storage_percent is not None
                    and arch_vol_total > 0
                    and arch_max_storage_bytes > 0
                ):
                    pct_bytes = int(
                        arch_vol_total * (self.config.archive_max_storage_percent / 100.0)
                    )
                    if pct_bytes < arch_max_storage_bytes:
                        arch_max_storage_bytes = pct_bytes

                arch_quota_used_pct = (
                    round((arch_media_total / arch_max_storage_bytes) * 100.0, 2)
                    if arch_max_storage_bytes > 0
                    else 0.0
                )
                arch_is_warning = (
                    arch_quota_used_pct >= self.config.warning_threshold_percent
                    if arch_max_storage_bytes > 0
                    else False
                ) or (
                    arch_vol_used_pct >= (self.config.archive_max_storage_percent or 90.0)
                    if arch_vol_total > 0
                    else False
                )

        # 4. Runway estimation
        remaining = max_storage_bytes - media_total
        if remaining <= 0:
            runway = 0.0
        else:
            rate = max(media_total / 24.0, 50 * 1024 * 1024)
            runway = round(remaining / rate, 1)

        return StorageStatus(
            volume_total_bytes=vol_total,
            volume_used_bytes=vol_used,
            volume_available_bytes=vol_avail,
            volume_used_percent=vol_used_pct,
            media_total_bytes=media_total,
            media_breakdown=media_breakdown,
            storage_root=str(base_path.expanduser().resolve()),
            max_storage_bytes=max_storage_bytes,
            max_storage_gb=self.config.max_storage_gb,
            max_storage_percent=self.config.max_storage_percent,
            media_quota_used_percent=media_quota_used_pct,
            warning_threshold_percent=self.config.warning_threshold_percent,
            is_warning=is_warning,
            retention_mode=self.config.retention_mode,
            preserve_bookmarked=self.config.preserve_bookmarked,
            cleanup_interval_seconds=self.config.cleanup_interval_seconds,
            retention_runway_hours=runway,
            archive_enabled=arch_enabled,
            archive_path=arch_path_str,
            archive_available=arch_available,
            archive_volume_total_bytes=arch_vol_total,
            archive_volume_used_bytes=arch_vol_used,
            archive_volume_available_bytes=arch_vol_avail,
            archive_volume_used_percent=arch_vol_used_pct,
            archive_media_total_bytes=arch_media_total,
            archive_media_breakdown=arch_breakdown,
            archive_max_storage_bytes=arch_max_storage_bytes,
            archive_max_storage_gb=self.config.archive_max_storage_gb,
            archive_max_storage_percent=self.config.archive_max_storage_percent,
            archive_quota_used_percent=arch_quota_used_pct,
            archive_is_warning=arch_is_warning,
        )

    async def execute_fifo_eviction(self, target_bytes: int | None = None) -> EvictionResult:
        """Execute two-tier FIFO eviction down to safe buffer across local and archive storage."""
        export_result = await self.sweep_exports()
        status = self.get_storage_status()

        files_migrated = 0
        bytes_migrated = 0
        files_deleted = 0
        bytes_freed = 0
        events_pruned = 0

        # --- Stage 1: Hot Tier (Local) Overflow Handling ---
        needed_to_reclaim = 0
        if target_bytes is not None:
            needed_to_reclaim = target_bytes
        else:
            effective_local_quota = status.max_storage_bytes
            if (
                status.media_total_bytes > effective_local_quota
                or status.volume_used_percent > self.config.max_storage_percent
            ):
                target_local = int(
                    effective_local_quota * (self.config.low_watermark_percent / 100.0)
                )
                needed_to_reclaim = max(0, status.media_total_bytes - target_local)

        reclaimed_local = 0
        if needed_to_reclaim > 0:
            candidates: list[dict[str, Any]] = []
            if hasattr(self.repository, "get_eviction_candidates"):
                candidates = await self.repository.get_eviction_candidates(
                    limit=200,
                    preserve_bookmarked=self.config.preserve_bookmarked,
                    retention_mode=self.config.retention_mode,
                    tier="local",
                )

            loc_base = Path(self.config.base_path).resolve()
            arch_base = (
                Path(self.config.archive_path).resolve()
                if (self.config.archive_enabled and self.config.archive_path)
                else None
            )

            for cand in candidates:
                if reclaimed_local >= needed_to_reclaim:
                    break

                event: CameraEvent = cand.get("event", cand)
                # Find physical files for this event
                files_found: list[Path] = []
                seen_files: set[Path] = set()
                event_metadata = (
                    event.metadata if isinstance(getattr(event, "metadata", None), dict) else {}
                )
                gif_uri = getattr(event, "gif_url", None) or event_metadata.get("gif_uri")
                media_refs = [event.media_uri, event.snapshot_uri]
                if isinstance(gif_uri, str) and gif_uri:
                    media_refs.append(gif_uri)
                for p_str in media_refs:
                    for candidate in media_path_candidates(p_str, loc_base):
                        if not candidate.is_file():
                            continue
                        resolved = candidate.resolve()
                        if resolved not in seen_files:
                            seen_files.add(resolved)
                            files_found.append(candidate)
                        break

                if self.config.archive_enabled and arch_base and status.archive_available:
                    # Migrate to warm archive tier
                    event_moved_bytes = 0
                    event_migrated_files = 0
                    new_media_uri = None
                    new_snap_uri = None
                    new_gif_uri = None
                    moved_files: set[Path] = set()

                    for p_str, kind in [
                        (event.media_uri, "media"),
                        (event.snapshot_uri, "snapshot"),
                        (gif_uri, "gif"),
                    ]:
                        p = next(
                            (
                                candidate
                                for candidate in media_path_candidates(p_str, loc_base)
                                if candidate.is_file()
                            ),
                            None,
                        )
                        if p is None:
                            continue
                        resolved = p.resolve()
                        if resolved in moved_files:
                            continue
                        moved_files.add(resolved)
                        try:
                            rel = resolved.relative_to(loc_base)
                        except ValueError:
                            if kind == "snapshot":
                                sub = "snapshots"
                            elif kind == "gif":
                                sub = "events"
                            else:
                                sub = "recordings"
                            rel = Path(sub) / p.name
                        dest = arch_base / rel
                        try:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            f_size = p.stat().st_size
                            shutil.move(str(p), str(dest))
                            event_moved_bytes += f_size
                            event_migrated_files += 1
                            files_migrated += 1
                            bytes_migrated += f_size
                            if kind == "snapshot":
                                new_snap_uri = str(dest)
                            elif kind == "gif":
                                new_gif_uri = str(dest)
                            else:
                                new_media_uri = str(dest)
                        except (OSError, shutil.Error) as err:
                            logger.warning(
                                "Failed to migrate media file %s to archive destination %s: %s",
                                p,
                                dest,
                                err,
                            )

                    if (
                        not new_media_uri
                        and event.media_uri
                        and (event_migrated_files > 0 or not files_found)
                    ):
                        archive_rel: Path | None = None
                        try:
                            archive_rel = Path(event.media_uri).relative_to(loc_base)
                        except Exception:
                            for candidate in media_path_candidates(event.media_uri, loc_base):
                                try:
                                    archive_rel = candidate.relative_to(loc_base)
                                    break
                                except ValueError:
                                    continue
                        if archive_rel is None:
                            archive_rel = Path("recordings") / Path(event.media_uri).name
                        new_media_uri = str(arch_base / archive_rel)

                    if event_migrated_files > 0 or (
                        not files_found and (new_media_uri or new_snap_uri or new_gif_uri)
                    ):
                        if hasattr(self.repository, "migrate_event_media"):
                            await self.repository.migrate_event_media(
                                event_id=event.id,
                                new_media_uri=new_media_uri,
                                new_snapshot_uri=new_snap_uri,
                                new_gif_uri=new_gif_uri,
                                new_tier="archive",
                            )
                        reclaimed_local += event_moved_bytes
                        events_pruned += 1
                else:
                    # Permanent eviction: call archival extension hook and unlink
                    await self.archival_adapter.on_pre_evict(event, files_found)
                    event_deleted = 0
                    event_freed = 0
                    for f in files_found:
                        try:
                            f_size = f.stat().st_size
                            f.unlink(missing_ok=True)
                            event_freed += f_size
                            files_deleted += 1
                            event_deleted += 1
                            bytes_freed += f_size
                        except OSError as err:
                            logger.warning(
                                "Failed to delete media file %s during eviction: %s",
                                f,
                                err,
                            )

                    if event_deleted > 0 or not files_found:
                        if hasattr(self.repository, "nullify_media_references"):
                            await self.repository.nullify_media_references(
                                event.id,
                                tombstone_metadata={"media_purged": True, "purged_from": "local"},
                            )
                        reclaimed_local += event_freed
                        events_pruned += 1

        # --- Stage 2: Archive Tier Quota Enforcement & Remote Full Handling ---
        if self.config.archive_enabled and self.config.archive_path:
            arch_quota = status.archive_max_storage_bytes
            current_archive_bytes = status.archive_media_total_bytes + bytes_migrated
            if arch_quota > 0 and (
                current_archive_bytes > arch_quota
                or status.archive_volume_used_percent
                > (self.config.archive_max_storage_percent or 90.0)
            ):
                target_archive = int(arch_quota * (self.config.low_watermark_percent / 100.0))
                archive_root = Path(self.config.archive_path).resolve()
                arch_candidates: list[dict[str, Any]] = []
                if hasattr(self.repository, "get_eviction_candidates"):
                    arch_candidates = await self.repository.get_eviction_candidates(
                        limit=200,
                        preserve_bookmarked=self.config.preserve_bookmarked,
                        retention_mode=self.config.retention_mode,
                        tier="archive",
                    )

                for cand in arch_candidates:
                    if current_archive_bytes <= target_archive:
                        break

                    event = cand.get("event", cand)
                    files_to_purge: list[Path] = []
                    seen_purge: set[Path] = set()
                    event_metadata = (
                        event.metadata if isinstance(getattr(event, "metadata", None), dict) else {}
                    )
                    gif_uri = getattr(event, "gif_url", None) or event_metadata.get("gif_uri")
                    purge_refs = [event.media_uri, event.snapshot_uri]
                    if isinstance(gif_uri, str) and gif_uri:
                        purge_refs.append(gif_uri)
                    for p_str in purge_refs:
                        for candidate in media_path_candidates(p_str, archive_root):
                            if not candidate.is_file():
                                continue
                            resolved = candidate.resolve()
                            if resolved not in seen_purge:
                                seen_purge.add(resolved)
                                files_to_purge.append(candidate)
                            break

                    await self.archival_adapter.on_pre_evict(event, files_to_purge)
                    event_deleted = 0
                    event_freed = 0
                    for f in files_to_purge:
                        try:
                            f_size = f.stat().st_size
                            f.unlink(missing_ok=True)
                            event_freed += f_size
                            files_deleted += 1
                            event_deleted += 1
                            bytes_freed += f_size
                        except OSError as err:
                            logger.warning(
                                "Failed to delete archive media file %s during eviction: %s",
                                f,
                                err,
                            )

                    if event_deleted > 0 or not files_to_purge:
                        if hasattr(self.repository, "nullify_media_references"):
                            await self.repository.nullify_media_references(
                                event.id,
                                tombstone_metadata={"media_purged": True, "purged_from": "archive"},
                            )
                        current_archive_bytes -= event_freed
                        events_pruned += 1

        # Audit logging
        if files_migrated > 0 and self.audit_logger:
            await self.audit_logger.log(
                action="storage_fifo_migration",
                entity_type="storage",
                details={"files_migrated": files_migrated, "bytes_migrated": bytes_migrated},
            )
        if files_deleted > 0 and self.audit_logger:
            await self.audit_logger.log(
                action="storage_fifo_purge",
                entity_type="storage",
                details={
                    "files_deleted": files_deleted,
                    "bytes_freed": bytes_freed,
                    "events_pruned": events_pruned,
                },
            )

        return EvictionResult(
            files_migrated=files_migrated,
            bytes_migrated=bytes_migrated,
            files_deleted=files_deleted,
            bytes_freed=bytes_freed,
            events_pruned=events_pruned,
            exports_deleted=export_result.exports_deleted,
        )

    def _continuous_retention_cutoff(self) -> float:
        """Return the mtime cutoff for continuous segment retention."""
        import time

        retention_days = getattr(self.continuous_config, "retention_days", 1) or 1
        return time.time() - float(retention_days) * 86400.0

    def _continuous_low_watermark(
        self, target_bytes: Any, effective_quota: int, status: Any
    ) -> int:
        """Compute the low-watermark byte threshold for continuous sweeping."""
        eq = effective_quota
        if target_bytes is not None:
            try:
                tb = int(target_bytes)
                if tb > 1024:
                    eq = tb
            except (TypeError, ValueError):
                pass

        if target_bytes is not None:
            try:
                tb = int(target_bytes)
                if 0 < tb <= 1024:
                    current_total = getattr(status, "media_total_bytes", None)
                    if current_total is None:
                        current_total = self.get_storage_status().media_total_bytes
                    return max(0, int(current_total) - tb)
            except (TypeError, ValueError):
                pass

        return int(eq * (self.config.low_watermark_percent / 100.0))

    async def sweep_continuous(self, target_bytes: Any = None) -> Any:
        """Delete oldest continuous segments first under quota/disk pressure."""
        from lookout.domain.models import EvictionResult

        result = EvictionResult()
        base_path = Path(self.config.base_path)
        cont = base_path / "continuous"
        if not cont.exists():
            return result

        configured = {
            str(getattr(camera, "id", "") or "")
            for camera in self.cameras
            if getattr(camera, "id", None)
        }
        for camera_id in sorted(configured):
            state = self.enforce_camera_quota(camera_id)
            result.files_deleted += int(state.get("deleted_files") or 0)
            result.bytes_freed += int(state.get("bytes_freed") or 0)

        cutoff = self._continuous_retention_cutoff()

        files = [p for p in cont.rglob("*") if p.is_file() and not p.is_symlink()]
        # 1. Delete expired by retention for camera directories without a
        #    configured override (configured cameras are handled above).
        for p in list(files):
            try:
                relative = p.relative_to(cont).parts
            except ValueError:
                continue
            if relative and relative[0] in configured:
                continue
            if p.is_symlink():
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    sz = p.stat().st_size
                    p.unlink(missing_ok=True)
                    result.files_deleted += 1
                    result.bytes_freed += sz
                    files.remove(p)
            except OSError:
                pass

        with contextlib.suppress(Exception):
            for d in sorted(cont.rglob("*"), reverse=True):
                if d.is_dir() and not d.is_symlink():
                    with contextlib.suppress(OSError):
                        d.rmdir()

        files = [p for p in cont.rglob("*") if p.is_file() and not p.is_symlink()]

        status = self.get_storage_status()
        effective_quota = status.max_storage_bytes
        low_watermark = self._continuous_low_watermark(target_bytes, effective_quota, status)

        files_sorted = sorted(files, key=lambda p: p.stat().st_mtime if p.exists() else 0)
        for p in files_sorted:
            if not p.exists() or p.is_symlink():
                continue
            current_total = self.get_storage_status().media_total_bytes
            if current_total <= low_watermark:
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                result.files_deleted += 1
                result.bytes_freed += sz
            except OSError:
                pass

        with contextlib.suppress(Exception):
            for d in sorted(cont.rglob("*"), reverse=True):
                if d.is_dir() and not d.is_symlink():
                    with contextlib.suppress(OSError):
                        d.rmdir()

        return result

    async def sweep_exports(self) -> Any:
        """Delete expired finished exports and stale partial/temp artifacts."""
        import time

        from lookout.domain.models import EvictionResult

        result = EvictionResult()
        base = Path(self.config.base_path)
        exports = base / "exports"
        if not exports.is_dir():
            return result
        now = time.time()
        orphan_cutoff = now - 3600.0
        try:
            entries = [entry for entry in exports.iterdir() if entry.is_file()]
        except OSError:
            return result

        records = iter_export_records(exports)
        known = {record.export_id for record in records}
        for entry in entries:
            name = entry.name
            is_orphan = name.endswith(".part") or name.endswith(".tmp")
            if is_orphan:
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if mtime >= orphan_cutoff:
                    continue
                removed, _ = unlink_contained(base, f"exports/{name}")
                if removed:
                    result.exports_deleted += 1
                continue
            if name.endswith(".json"):
                export_id = entry.stem
                if export_id not in known:
                    unlink_contained(base, f"exports/{name}")
                continue
            if entry.suffix != ".mp4":
                continue
            export_id = entry.stem
            if export_id in known:
                # Manifest-backed exports are handled per camera below.
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            # Legacy unattributed exports fall back to the global mtime rule.
            retention_hours = float(
                getattr(self.continuous_config, "export_retention_hours", 24) or 24
            )
            if mtime >= now - retention_hours * 3600.0:
                continue
            removed, _ = unlink_contained(base, f"exports/{name}")
            if removed:
                result.exports_deleted += 1

        by_camera: dict[str, list[Any]] = {}
        for record in records:
            by_camera.setdefault(record.camera_id, []).append(record)
        for camera_id, camera_records in by_camera.items():
            limits = self.effective_camera_limits(camera_id)
            camera_records.sort(key=lambda record: (record.start, record.export_id))
            cutoff = now - float(limits.export_retention_hours) * 3600.0
            survivors: list[Any] = []
            for record in camera_records:
                try:
                    mtime = record.path.stat().st_mtime
                except OSError:
                    unlink_contained(base, f"exports/{record.export_id}.json")
                    continue
                if mtime >= cutoff:
                    survivors.append(record)
                    continue
                if self._remove_export(base, record):
                    result.exports_deleted += 1

            if limits.max_exports is not None:
                while len(survivors) > limits.max_exports:
                    record = survivors.pop(0)
                    if self._remove_export(base, record):
                        result.exports_deleted += 1
                    else:
                        break

            if limits.max_storage_gb is not None:
                cap_bytes = int(limits.max_storage_gb * GIB_BYTES)
                continuous = Path(base) / "continuous" / camera_id
                continuous_bytes = sum(
                    self._file_size(path) for path in self._quota_files(continuous)
                )
                export_bytes = sum(self._file_size(record.path) for record in survivors)
                while survivors and continuous_bytes + export_bytes > cap_bytes:
                    record = survivors.pop(0)
                    size = self._file_size(record.path)
                    if self._remove_export(base, record):
                        result.exports_deleted += 1
                        export_bytes = max(0, export_bytes - size)
                    else:
                        break

        self.invalidate_camera_usage()
        return result

    @staticmethod
    def _remove_export(base: Path, record: Any) -> bool:
        removed, _ = unlink_contained(base, f"exports/{record.export_id}.mp4")
        if removed:
            unlink_contained(base, f"exports/{record.export_id}.json")
        return removed

    async def execute_continuous_sweep(self, target_bytes: Any = None) -> Any:
        return await self.sweep_continuous(target_bytes)

    async def sweep_continuous_storage(self, target_bytes: Any = None) -> Any:
        return await self.sweep_continuous(target_bytes)

    async def execute_continuous_eviction(self, target_bytes: Any = None) -> Any:
        return await self.sweep_continuous(target_bytes)

    async def _run_loop(self) -> None:
        """Periodic background audit loop checking quotas and running eviction."""
        while self._running:
            try:
                await self.execute_fifo_eviction()
            except Exception as exc:
                logger.warning("Error during periodic storage eviction: %s", exc)
            try:
                await self.sweep_exports()
            except Exception as exc:
                logger.warning("Error during periodic export retention sweep: %s", exc)
            try:
                await self.sweep_continuous()
            except Exception as exc:
                logger.warning("Error during periodic continuous retention sweep: %s", exc)
            try:
                await asyncio.sleep(self.config.cleanup_interval_seconds)
            except asyncio.CancelledError:
                break

    def start(self) -> None:
        """Start the background audit loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop the background audit loop gracefully."""
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
