"""Storage service: telemetry reporting, quota monitoring, and FIFO looping retention daemon."""

import asyncio
import contextlib
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from lookout.adapters.sqlite.audit import AuditLogger
from lookout.config.schema import ContinuousRecordingConfig, StorageConfig
from lookout.domain.models import CameraEvent, EvictionResult, StorageStatus
from lookout.media_paths import media_path_candidates
from lookout.ports.egress import MediaArchivalPort, StorageServicePort

logger = logging.getLogger(__name__)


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
        self._task: asyncio.Task[None] | None = None
        self._running: bool = False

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
                for p_str in (event.media_uri, event.snapshot_uri):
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
                    moved_files: set[Path] = set()

                    for p_str, is_snap in [(event.media_uri, False), (event.snapshot_uri, True)]:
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
                            sub = "snapshots" if is_snap else "recordings"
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
                            if is_snap:
                                new_snap_uri = str(dest)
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
                        not files_found and (new_media_uri or new_snap_uri)
                    ):
                        if hasattr(self.repository, "migrate_event_media"):
                            await self.repository.migrate_event_media(
                                event_id=event.id,
                                new_media_uri=new_media_uri,
                                new_snapshot_uri=new_snap_uri,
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
                    for p_str in (event.media_uri, event.snapshot_uri):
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

        cutoff = self._continuous_retention_cutoff()

        files = [p for p in cont.rglob("*") if p.is_file()]
        # 1. Delete expired by retention.
        for p in list(files):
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
                if d.is_dir():
                    with contextlib.suppress(OSError):
                        d.rmdir()

        files = [p for p in cont.rglob("*") if p.is_file()]

        status = self.get_storage_status()
        effective_quota = status.max_storage_bytes
        low_watermark = self._continuous_low_watermark(target_bytes, effective_quota, status)

        files_sorted = sorted(files, key=lambda p: p.stat().st_mtime if p.exists() else 0)
        for p in files_sorted:
            if not p.exists():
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
                if d.is_dir():
                    with contextlib.suppress(OSError):
                        d.rmdir()

        return result

    async def sweep_exports(self) -> Any:
        """Delete expired finished exports and stale partial/temp artifacts."""
        import time

        from lookout.domain.models import EvictionResult

        result = EvictionResult()
        exports = Path(self.config.base_path) / "exports"
        if not exports.is_dir():
            return result
        retention_hours = float(getattr(self.continuous_config, "export_retention_hours", 24) or 24)
        now = time.time()
        retention_cutoff = now - retention_hours * 3600.0
        orphan_cutoff = now - 3600.0
        try:
            entries = [entry for entry in exports.iterdir() if entry.is_file()]
        except OSError:
            return result
        for entry in entries:
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            name = entry.name
            is_orphan = name.endswith(".part") or name.endswith(".tmp")
            if is_orphan and mtime >= orphan_cutoff:
                continue
            if not is_orphan and (entry.suffix != ".mp4" or mtime >= retention_cutoff):
                continue
            try:
                entry.unlink(missing_ok=True)
                result.exports_deleted += 1
            except OSError:
                pass
        return result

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
