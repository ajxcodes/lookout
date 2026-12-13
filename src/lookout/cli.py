"""Lookout unified command line interface for web service and hardware diagnostics."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import uvicorn

from lookout.adapters.benchmark import BenchmarkEngine
from lookout.config.schema import LookoutConfig


def run_benchmark() -> None:
    """Run hardware diagnostic benchmark and print human-readable summary table."""
    print("=" * 60)
    print(" Lookout Hardware Diagnostics & Edge Sizing Benchmark")
    print("=" * 60)

    async def _run() -> None:
        engine = BenchmarkEngine(config=LookoutConfig())
        report = await engine.run_quick_benchmark()

        hw = report.hardware
        print(f" OS / Platform:         {hw.get('os')} ({hw.get('cpu_arch')})")
        print(f" CPU Cores:             {hw.get('cpu_count')}")
        print(f" System Memory:         {hw.get('memory_mb')} MB")
        print(f" HW Acceleration:       {hw.get('detected_hwaccel', 'none').upper()}")
        print("-" * 60)
        print(f" Transcode FPS:         {report.transcode_fps:.1f} fps")
        print(f" Edge ML Latency:       {report.inference_latency_ms:.2f} ms")
        print(f" SQLite Write IOPS:     {report.sqlite_iops:.0f} iops")
        print(f" Recommended Cameras:   {report.recommended_max_cameras} continuous feeds")
        print("-" * 60)
        print(" Sizing Advice:")
        for rec in report.sizing_recommendations:
            print(f"  • {rec}")
        print("=" * 60)

    asyncio.run(_run())


def run_serve(host: str | None = None, port: int | None = None) -> None:
    """Start Lookout FastAPI web service with uvicorn factory."""
    resolved_host = host or os.environ.get("LOOKOUT_HOST", "0.0.0.0")
    resolved_port = port or int(os.environ.get("LOOKOUT_PORT", "8000"))
    uvicorn.run(
        "lookout.adapters.web.app:create_app",
        factory=True,
        host=resolved_host,
        port=resolved_port,
    )


def main() -> None:
    """CLI entrypoint parsing subcommands."""
    argv = sys.argv[1:]
    if argv and argv[0] == "backup":
        from lookout.backup import main as backup_main

        raise SystemExit(backup_main(argv[1:]))

    parser = argparse.ArgumentParser(
        prog="lookout",
        description="Lookout: Smart Home Camera Intelligence & Security Appliance",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Start Lookout web server")
    serve_parser.add_argument("--host", default=None, help="Bind host (default: 0.0.0.0)")
    serve_parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8000)")

    # benchmark command
    subparsers.add_parser("benchmark", help="Run hardware diagnostics and edge sizing benchmark")

    # backup command (dispatched before the top-level parser consumes subcommands)
    subparsers.add_parser(
        "backup",
        help="Export, inspect, or restore a config/database archive",
    )

    # migrate-storage command
    migrate_parser = subparsers.add_parser(
        "migrate-storage",
        help="Back up and migrate legacy data onto the persistent storage root",
    )
    migrate_parser.add_argument("--source", default=None, help="Legacy data directory")
    migrate_parser.add_argument("--dest", default=None, help="Persistent destination root")
    migrate_parser.add_argument("--database", default=None, help="Database filename")
    migrate_parser.add_argument(
        "--dry-run", action="store_true", help="Report the plan without writing"
    )
    migrate_parser.add_argument(
        "--force", action="store_true", help="Re-run despite the idempotency marker"
    )

    args = parser.parse_args()

    if args.command == "benchmark":
        run_benchmark()
    elif args.command == "migrate-storage":
        from lookout.adapters.data_migration import main as migrate_storage_main

        migrate_argv: list[str] = []
        if args.source is not None:
            migrate_argv.extend(["--source", args.source])
        if args.dest is not None:
            migrate_argv.extend(["--dest", args.dest])
        else:
            from lookout.storage_paths import resolve_data_root

            migrate_argv.extend(["--dest", str(resolve_data_root())])
        if args.database is not None:
            migrate_argv.extend(["--database", args.database])
        if args.dry_run:
            migrate_argv.append("--dry-run")
        if args.force:
            migrate_argv.append("--force")
        raise SystemExit(migrate_storage_main(migrate_argv))
    else:
        # Default action is serve
        run_serve(
            host=getattr(args, "host", None),
            port=getattr(args, "port", None),
        )


if __name__ == "__main__":
    main()
