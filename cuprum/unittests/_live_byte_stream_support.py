"""Shared fixtures and helpers for the live-byte test modules.

The supervised scenario tuples, the child builder, the reader helpers, and the
cleanup probes are used by more than one test module, so they live here rather
than being copied into each.
"""

from __future__ import annotations

import asyncio
import sys
import time
import typing as typ
from pathlib import Path

from cuprum import (
    ByteStreamReader,
    Program,
    ProgramCatalogue,
    sh,
)
from cuprum._process_handle.base import _OwnedCommandHandle

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._process_lifecycle import _TerminationOutcome
    from cuprum.sh import BytesCommandResult, SafeCmdBuilder
    from tests.helpers.supervised_scenario import ScenarioResult

_PORTABLE_SCENARIOS = (
    "prefix_before_input",
    "malformed_split_utf8",
    "large_simultaneous",
    "stalled_then_wait",
    "cancel_while_blocked",
    "close_one_stream",
    "cancel_context_while_output_blocked",
    "cancel_waiter_while_stdin_blocked",
    "repeated_cancellation_during_teardown",
    "stalled_then_resumed",
)

_POSIX_SCENARIOS = (
    # Windows' asyncio named-pipe transport does not surface a pipe closed by
    # a live child as EOF; a plain asyncio probe shows the same. POSIX only.
    "independent_eof",
    "terminate_releases_a_blocked_trailer",
    "descendant_own_group",
    "descendant_inherit",
    # This scenario observes the child's raw PID to prove it was reaped, and
    # the standard library offers no non-signalling liveness probe on Windows.
    "live_failure_stops_held_child",
    "stdin_failure_stops_held_child",
)

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="live-bytes")
_PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)


def _assert_ok(result: ScenarioResult) -> None:
    """Fail with the scenario's captured diagnostics unless it succeeded."""
    assert result.ok, (
        f"scenario {result.name} failed "
        f"(timed_out={result.timed_out}, returncode={result.returncode})\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


async def _start_and_wait(command: SafeCmdBuilder) -> BytesCommandResult:
    """Start *command* with an empty byte run and return its result."""
    handle = await command("-c", "pass").start_bytes()
    return await handle.wait()


async def _read_all(reader: ByteStreamReader) -> bytes:
    """Consume one reader to its end."""
    received = bytearray()
    async for chunk in reader:
        received.extend(chunk.data)
    return bytes(received)


_FD_DIRECTORY = Path("/proc/self/fd")


def _wait_for_marker(marker: Path, timeout: float = 10.0) -> None:
    """Block until *marker* exists, failing after *timeout* seconds."""
    deadline = time.monotonic() + timeout
    while not marker.exists():
        if time.monotonic() >= deadline:
            message = f"the child did not create {marker} within {timeout}s"
            raise RuntimeError(message)
        time.sleep(0.01)


def _mark_teardown_started(
    monkeypatch: pytest.MonkeyPatch,
) -> asyncio.Event:
    """Record the shared handle teardown's first step.

    The handle clears its cancellation and then stops the child, so wrapping
    ``_stop`` marks the earliest point at which teardown is provably running,
    on every platform. The monkeypatch restores the method when the test ends.

    Returns
    -------
    asyncio.Event
        The event set when teardown begins.
    """
    started = asyncio.Event()
    original = _OwnedCommandHandle._stop

    async def marked(
        handle: _OwnedCommandHandle[BytesCommandResult],
        grace: float | None,
    ) -> _TerminationOutcome:
        """Mark teardown as started, then run the real stop."""
        started.set()
        return await original(handle, grace)

    monkeypatch.setattr(_OwnedCommandHandle, "_stop", marked)
    return started


def _open_fd_count() -> int:
    """Count this process's open descriptors."""
    return sum(1 for _ in _FD_DIRECTORY.iterdir())
