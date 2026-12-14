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


def _lose_final_record(
    monkeypatch: pytest.MonkeyPatch,
    exited: asyncio.Event,
) -> None:
    """Make cleanup unproven, signalling *exited* once the command has gone.

    The hook runs only after the command's own exit, so the signal is proof
    that the producer's failure lands in the post-exit drain rather than in the
    exit race. A fixed delay could not establish that on a loaded host.
    """

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor, so the drain treats the cleanup as unproven."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()
        exited.set()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )


async def _produce_then_fail(
    exited: asyncio.Event,
) -> cabc.AsyncIterator[bytes]:
    """Yield one chunk, wait for the command's exit, then fail the producer."""
    yield b"first"
    await asyncio.wait_for(exited.wait(), 8.0)
    msg = "producer failed after exit"
    raise RuntimeError(msg)


def test_an_unproven_run_reports_a_producer_that_fails_after_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A producer failure after the command exits is not swallowed."""
    pid_file = tmp_path / "unproven-producer.pid"
    exited = asyncio.Event()
    _lose_final_record(monkeypatch, exited)

    async def run_case() -> None:
        """Require the producer's failure rather than a successful result."""
        with pytest.raises(StdinSourceError, match="producer failed after exit"):
            await tree_command(pid_file, "exit").run(
                context=supervised_context(cancel_grace=0.2, timeout=10.0),
                output=RunOutputOptions(capture=True),
                stdin=StdinStream(_produce_then_fail(exited)),
            )

    try:
        asyncio.run(run_case())
    finally:
        os_kill_and_wait(pid_file, context="unproven-producer worker")
