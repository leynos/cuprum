"""Shared helpers for the scripted live-byte scenarios.

The scenarios are split across modules to stay inside the 400-line ceiling of
the strictly linted helper tree: the portable exchange stories live in
:mod:`tests.helpers.live_byte_scenarios`, the cancellation and stall stories in
:mod:`tests.helpers.live_byte_blocking_scenarios`, the POSIX descendant stories
in :mod:`tests.helpers.live_byte_descendant_scenarios`, and the held-handle
failure stories in :mod:`tests.helpers.live_byte_failure_scenarios`. All of
them need the same child builder, the same reader helpers, the same
bounded-poll helper for a PID that asyncio cannot observe, and the same
predicate that turns an observation into a failing scenario.

Nothing here starts a scenario; the supervisor invokes the scenario module.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
import typing as typ
from pathlib import Path

from cuprum import ByteStreamReader, Program, ProgramCatalogue, sh
from tests.helpers.process_exit import ExitObservation, observe_exit

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = [
    "DESCENDANT_WAIT_S",
    "HANDLE_DEADLINE_S",
    "PAYLOAD_SIZE",
    "PYTHON",
    "REAP_TIMEOUT_S",
    "SETTLEMENT_DEADLINE_S",
    "has_ended",
    "is_alive",
    "kill_and_reap",
    "open_fd_count",
    "read_all",
    "read_until",
    "require",
    "require_clean_teardown",
    "require_posix_probe",
    "wait_dead",
    "wait_ended",
    "wait_until",
]

#: The payload used by the large-output and stalled-consumer stories.
PAYLOAD_SIZE = 128 * 1024
#: A settlement that takes longer than this has failed its own bound.
SETTLEMENT_DEADLINE_S = 8.0
#: How long a POSIX descendant may take to disappear after its group stop.
DESCENDANT_WAIT_S = 3.0
#: How long a failsafe kill waits for a recorded descendant to disappear.
REAP_TIMEOUT_S = 2.0
#: The child-side deadline used by the stories that need one.
HANDLE_DEADLINE_S = 10.0

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="live-scenarios")
PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)


def require(
    condition: bool,  # ruff: ignore[boolean-type-hint-positional-argument] - a predicate and its explanation are both required; keyword-only would only lengthen every call.
    message: str,
) -> None:
    """Raise when a scenario observation does not hold."""
    if not condition:
        raise RuntimeError(message)


def require_posix_probe() -> None:
    """Refuse a PID-based liveness check on a platform without one.

    The signal-zero probe is a POSIX operation. On Windows the standard library
    routes ``os.kill(pid, 0)`` to ``GenerateConsoleCtrlEvent``, which sends
    Ctrl+C to the child's console group instead of asking whether it exists,
    and it provides no non-signalling replacement. Scenarios that must observe
    a raw PID are therefore POSIX-only, and this refuses rather than silently
    signalling an unrelated process.

    Raises
    ------
    RuntimeError
        If the platform is not POSIX.
    """
    if os.name != "posix":
        message = "a raw-PID liveness probe is only available on POSIX"
        raise RuntimeError(message)


def is_alive(pid: int) -> bool:
    """Return whether *pid* still exists, without signalling it."""
    require_posix_probe()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _proc_state(pid: int) -> str | None:
    """Return the process-state letter from procfs, or ``None`` off Linux.

    Returns
    -------
    str | None
        The single-letter state, such as ``R`` or ``Z``, or ``None`` when
        procfs has no entry for *pid* or the platform has no procfs.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    # The state follows the command name, which is parenthesized and may
    # itself contain spaces or parentheses, so split on the last ')'.
    end = stat.rfind(")")
    if end == -1:
        return None
    fields = stat[end + 1 :].split()
    return fields[0] if fields else None


def has_ended(pid: int) -> bool:
    """Return whether *pid* has ended, counting a zombie as ended.

    A directly owned child must disappear: its owner reaps it, so a surviving
    zombie is a reaping defect. An orphaned descendant is reaped by whichever
    process inherits it, which may be slow or may not reap at all; a zombie
    executes nothing, so it counts as ended for that probe. The probe reads
    procfs where it exists and falls back to ``ps`` elsewhere, so macOS gets
    the same answer as Linux.

    Returns
    -------
    bool
        ``True`` when the process has exited or is a zombie.
    """
    observation = observe_exit(pid)
    if observation is ExitObservation.EXITED:
        return True
    if observation is ExitObservation.RUNNING:
        return False
    return not is_alive(pid)


def wait_ended(pid: int, timeout: float) -> bool:
    """Wait up to *timeout* seconds for *pid* to end, zombies included."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if has_ended(pid):
            return True
        time.sleep(0.05)
    return has_ended(pid)


def wait_dead(pid: int, timeout: float) -> bool:
    """Wait up to *timeout* seconds for *pid* to disappear."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_alive(pid):
            return True
        time.sleep(0.05)
    return not is_alive(pid)


def kill_and_reap(pid: int) -> None:
    """Kill a surviving descendant and wait for it to disappear."""
    require_posix_probe()
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    wait_dead(pid, REAP_TIMEOUT_S)


async def read_all(reader: ByteStreamReader) -> bytes:
    """Consume one reader to its end and return the reconstructed bytes."""
    received = bytearray()
    async for chunk in reader:
        received.extend(chunk.data)
    return bytes(received)


async def read_until(reader: ByteStreamReader, marker: bytes) -> tuple[bytes, bytes]:
    """Consume until *marker* appears, returning head and leftover bytes."""
    collected = bytearray()
    async for chunk in reader:
        collected.extend(chunk.data)
        if marker in collected:
            end = collected.index(marker) + len(marker)
            return bytes(collected[:end]), bytes(collected[end:])
    message = f"stream ended before {marker!r}: {bytes(collected)!r}"
    raise RuntimeError(message)


_FD_DIRECTORIES = (Path("/proc/self/fd"), Path("/dev/fd"))


def open_fd_count() -> int | None:
    """Count this process's descriptors, or return ``None`` where no table exists.

    Linux exposes the table at ``/proc/self/fd`` and the BSDs, including macOS,
    at ``/dev/fd``. A platform with neither path has no portable count, so the
    caller's descriptor assertion is skipped there while the pending-task
    assertion still runs.

    Returns
    -------
    int | None
        The open descriptor count, or ``None`` when the platform has no table.
    """
    for directory in _FD_DIRECTORIES:
        if directory.is_dir():
            return sum(1 for _ in directory.iterdir())
    return None


async def wait_until(
    predicate: cabc.Callable[[], bool],
    *,
    timeout: float,  # ruff: ignore[async-function-with-timeout]  # This timeout bounds the poll, not the whole operation.
    description: str,
) -> None:
    """Wait until *predicate* holds, failing with *description* on a timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            message = f"timed out after {timeout}s waiting for {description}"
            raise RuntimeError(message)
        await asyncio.sleep(0.01)


def require_clean_teardown(before: int | None) -> None:
    """Fail if teardown left an owned task or descriptor behind."""
    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    require(not pending, f"owned tasks were left pending: {pending!r}")
    if before is not None:
        after = open_fd_count()
        require(after == before, f"descriptors changed from {before} to {after}")
