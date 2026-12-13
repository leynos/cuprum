"""Producer-failure reporting on the unproven supervised drain.

An unproven supervised run holds its stdin writer to the drain's own work
window instead of the fixed settle. That hold must not swallow the producer's
failure: a producer that raises after the command has exited still has to
reach the caller, or the run reports success for work that never finished.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import RunOutputOptions, StdinStream
from cuprum.sh import StdinSourceError
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    os_kill_and_wait,
    supervised_context,
    tree_command,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum._supervisor_process import _SupervisedProcess

pytestmark = _linux_only


def _lose_final_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make cleanup unproven by killing the supervisor before its final record."""

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor, so the drain treats the cleanup as unproven."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )


async def _produce_then_fail() -> cabc.AsyncIterator[bytes]:
    """Yield one chunk, let the command exit, then fail the producer."""
    yield b"first"
    # The pause is what places the failure after the command's own exit: the
    # run's producer would otherwise fail while the child is still running and
    # be reported by the exit race rather than by this drain.
    await asyncio.sleep(0.6)
    msg = "producer failed after exit"
    raise RuntimeError(msg)


def test_an_unproven_run_reports_a_producer_that_fails_after_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A producer failure after the command exits is not swallowed."""
    pid_file = tmp_path / "unproven-producer.pid"
    _lose_final_record(monkeypatch)

    async def run_case() -> None:
        """Require the producer's failure rather than a successful result."""
        with pytest.raises(StdinSourceError, match="producer failed after exit"):
            await tree_command(pid_file, "exit").run(
                context=supervised_context(cancel_grace=0.2, timeout=10.0),
                output=RunOutputOptions(capture=True),
                stdin=StdinStream(_produce_then_fail()),
            )

    try:
        asyncio.run(run_case())
    finally:
        os_kill_and_wait(pid_file, context="unproven-producer worker")
