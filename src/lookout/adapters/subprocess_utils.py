"""Shared child-process lifecycle helpers.

Every child process Lookout spawns must be terminated *and* reaped on success,
failure and cancellation. This module is the single source of truth for that
sequence so no caller can leave an orphan (or a zombie) behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from typing import Any

# Give a just-spawned real child a brief chance to finish on its own before we
# signal it, and poll at a fine enough granularity that a short-lived wrapper
# shell is not killed before it has run.
_SPAWN_SETTLE_SECONDS = 0.05
_SPAWN_SETTLE_POLL_SECONDS = 0.005


def _pid_of(proc: Any) -> int | None:
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        return pid
    return None


def _is_group_leader(pid: int | None) -> bool:
    """Return True when ``pid`` is a process-group leader we may signal directly."""
    if pid is None:
        return False
    if pid == os.getpgrp():  # never target our own process group
        return False
    try:
        return os.getpgid(pid) == pid
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False


def _kill_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _call(proc: Any, name: str) -> None:
    method = getattr(proc, name, None)
    if callable(method):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            method()


async def terminate_and_reap(
    proc: Any,
    *,
    grace_seconds: float = 5.0,
    cleanup_group: bool = False,
) -> None:
    """Terminate ``proc`` (preferring its process group) and await its exit.

    The helper is intentionally tolerant of lightweight fake processes used in
    tests: anything without ``pid``/``returncode`` falls back to the plain
    ``terminate``/``kill``/``wait`` methods.
    """
    if proc is None:
        return

    pid = _pid_of(proc)
    returncode = getattr(proc, "returncode", None)

    if returncode is not None:
        # The asyncio child watcher already reaped this process. When asked,
        # still sweep the process group so descendants cannot be reparented to
        # PID 1 and become zombies.
        if cleanup_group and pid is not None and pid != os.getpgrp():
            _kill_group(pid, signal.SIGKILL)
        return

    # Give a just-spawned real child a brief chance to finish on its own. A
    # cancellation that lands immediately after ``create_subprocess_exec`` can
    # otherwise signal a wrapper shell before it has run a single statement.
    # Fake processes used in tests keep the immediate terminate path below.
    if isinstance(proc, asyncio.subprocess.Process):
        deadline = asyncio.get_running_loop().time() + _SPAWN_SETTLE_SECONDS
        while getattr(proc, "returncode", None) is None:
            if asyncio.get_running_loop().time() >= deadline:
                break
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(_SPAWN_SETTLE_POLL_SECONDS)

    returncode = getattr(proc, "returncode", None)
    if returncode is not None:
        if cleanup_group and pid is not None and pid != os.getpgrp():
            _kill_group(pid, signal.SIGKILL)
        return

    try:
        if _is_group_leader(pid):
            assert pid is not None
            _kill_group(pid, signal.SIGTERM)
        else:
            _call(proc, "terminate")

        waiter = getattr(proc, "wait", None)
        if not callable(waiter):
            return

        try:
            await asyncio.wait_for(waiter(), timeout=max(0.0, grace_seconds))
        except TimeoutError:
            if _is_group_leader(pid):
                assert pid is not None
                _kill_group(pid, signal.SIGKILL)
            else:
                _call(proc, "kill")
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter()
        except asyncio.CancelledError:
            # The caller is being cancelled again: still make a best effort to
            # kill and reap before propagating the cancellation.
            if _is_group_leader(pid):
                assert pid is not None
                _kill_group(pid, signal.SIGKILL)
            else:
                _call(proc, "kill")
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(waiter())
            raise
        except Exception:
            if _is_group_leader(pid):
                assert pid is not None
                _kill_group(pid, signal.SIGKILL)
            else:
                _call(proc, "kill")
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await waiter()
    except asyncio.CancelledError:
        raise
    except Exception:
        # Cleanup must never mask the caller's real failure.
        return

    if cleanup_group and pid is not None and pid != os.getpgrp():
        # The leader has exited; sweep any surviving descendants. ``getpgid``
        # is no longer reliable here, so the PID we spawned with
        # ``start_new_session=True`` is used directly.
        _kill_group(pid, signal.SIGKILL)
