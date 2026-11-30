#!/usr/bin/env python3
"""Operator-only Ring signaling capture helper (development, not packaged).

Run this against a throwaway Ring account only, after merge, to confirm the
three facts the offline protocol layer cannot settle: envelope casing, live
``entry_point`` values, and the ``session_created`` → ``stream_info`` sequence.

Access material comes from the environment, never from the command line.  Raw
frames are written only to an owner-only directory outside the repository;
stdout always shows the redacted shape.  An E2EE session is reported and the
script stops with exit code ``3`` without decoding anything.

Usage (from the repository root, ``RING_ACCESS_TOKEN`` /
``RING_SIG_AUTH_TYPE`` / ``RING_SIG_CLIENT_ID`` in the environment)::

    umask 077
    uv run python scripts/ring_signaling_capture.py --doorbot-id <synthetic-or-throwaway-id>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import aiohttp

from lookout.adapters.ring_auth import RingSignalingHeaders
from lookout.adapters.ring_webrtc import (
    SIGNALING_ENDPOINT,
    ClientLiveView,
    RingSignalingError,
    StreamRequestBody,
    e2ee_markers,
    parse_server_message,
    redact_frame,
    to_wire_json,
)

CAPTURE_DIR = Path.home() / ".local" / "state" / "lookout" / "ring-signaling-capture"
RAW_FRAMES_FILE = "frames.jsonl"
REQUIRED_ENV = ("RING_ACCESS_TOKEN", "RING_SIG_AUTH_TYPE", "RING_SIG_CLIENT_ID")
_EXIT_MISSING_ENV = 2
_EXIT_E2EE = 3


def _owner_only_directory(path: Path) -> None:
    """Create the capture directory with owner-only permissions."""
    os.umask(0o077)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


async def _capture(args: argparse.Namespace) -> int:
    token = os.environ.get("RING_ACCESS_TOKEN", "")
    auth_type = os.environ.get("RING_SIG_AUTH_TYPE", "")
    client_id = os.environ.get("RING_SIG_CLIENT_ID", "")
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print(f"Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        return _EXIT_MISSING_ENV

    headers = RingSignalingHeaders.from_bearer_token(
        token,
        auth_type=auth_type,
        client_id=client_id,
    )
    request = ClientLiveView(
        type="live_view",
        body=StreamRequestBody(
            doorbot_id=args.doorbot_id,
            dialog_id=args.dialog_id,
            entry_point=args.entry_point,
        ),
    )

    _owner_only_directory(CAPTURE_DIR)
    raw_path = CAPTURE_DIR / RAW_FRAMES_FILE
    raw_handle: Any = None
    if not args.shape_only:
        raw_handle = os.fdopen(
            os.open(raw_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        )

    timeout = aiohttp.ClientTimeout(total=120)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            websocket = await session.ws_connect(
                SIGNALING_ENDPOINT,
                headers=headers.as_dict(),
                heartbeat=None,
            )
            try:
                await websocket.send_str(to_wire_json(request, exclude_none=True))
                for _ in range(args.max_frames):
                    frame = await websocket.receive()
                    if frame.type is aiohttp.WSMsgType.TEXT:
                        payload: str | bytes = frame.data
                    elif frame.type is aiohttp.WSMsgType.BINARY:
                        payload = frame.data
                    else:
                        break
                    if raw_handle is not None:
                        raw_handle.write(
                            payload.decode("utf-8", errors="replace")
                            if isinstance(payload, bytes)
                            else payload
                        )
                        raw_handle.write("\n")
                        raw_handle.flush()
                    print(redact_frame(payload))
                    try:
                        message = parse_server_message(payload)
                    except RingSignalingError:
                        continue
                    markers = e2ee_markers(message.body)
                    if markers:
                        print(
                            "E2EE session detected ("
                            + ", ".join(markers)
                            + "); reported and skipped, no decryption attempted.",
                            file=sys.stderr,
                        )
                        return _EXIT_E2EE
                    if message.type == "close":
                        break
            finally:
                await websocket.close()
    except (aiohttp.ClientError, TimeoutError) as exc:
        print(f"Capture failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if raw_handle is not None:
            raw_handle.close()

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture redacted Ring signaling frames")
    parser.add_argument("--doorbot-id", required=True, help="Device id to request live view for")
    parser.add_argument(
        "--entry-point",
        default="SYNTHETIC_ENTRY_POINT",
        help="entry_point value to send; a capture must confirm the live literal",
    )
    parser.add_argument("--dialog-id", default=None, help="Optional dialog id")
    parser.add_argument("--max-frames", type=int, default=50, help="Maximum frames to receive")
    parser.add_argument(
        "--shape-only",
        action="store_true",
        help="Print redacted shapes without writing raw frames to disk",
    )
    return asyncio.run(_capture(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
