"""Settlement of a raw supervisor when pipe attachment fails.

The attachment-failure route asks a supervisor to clean up and then settles
it without signalling a process group. A cancellation arriving during that
settlement must not abandon a stalled supervisor un-killed and unreaped, so
the settlement is bounded and shielded as one operation.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from cuprum import _wait4_spawn
from cuprum._wait4_spawn import DirectProcessConfig
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


class _StallingSupervisor:
    """A raw supervisor that ignores the allowance until it is killed."""

    def __init__(self) -> None:
        """Start alive, waiting, and unkilled."""
        self.killed = False
        self.waits = 0
        self.waiting = asyncio.Event()

    def kill(self) -> None:
        """Record the forced kill that lets the settle reap the supervisor."""
        self.killed = True

    async def wait(self) -> int:
        """Park until killed, then report the signal that ended the process."""
        self.waits += 1
        if self.killed:
            return -9
        self.waiting.set()
        await asyncio.sleep(3600)
        return 0

    async def connect_pipes(self) -> None:
        """Fail as a broken pipe attachment does."""
        msg = "simulated pipe attachment failure"
        raise OSError(msg)


def test_cancelling_attachment_cleanup_still_kills_the_supervisor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation during settlement must not abandon a stalled supervisor."""
    monkeypatch.setattr("cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S", 0.05)
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.05)
    read_fd, write_fd = os.pipe()

    async def run_case() -> _StallingSupervisor:
        """Start the cleanup, cancel it mid-settlement, and report the fake."""
        supervisor = _StallingSupervisor()

        def fake_spawn(_config: DirectProcessConfig) -> None:
            """Stand in for the Popen the supervisor replaces."""

        def fake_wait4(*_args: object) -> _StallingSupervisor:
            """Return the supervisor double instead of a wait4 process."""
            return supervisor

        monkeypatch.setattr(_wait4_spawn, "_spawn_popen", fake_spawn)
        monkeypatch.setattr(_wait4_spawn, "_Wait4Process", fake_wait4)
        config = DirectProcessConfig(
            argv=("true",),
            stdin=None,
            stdout=None,
            stderr=None,
            env=None,
            cwd=None,
            cleanup_control_fd=write_fd,
        )
        task = asyncio.ensure_future(_wait4_spawn.spawn_wait4_process(config))
        try:
            await supervisor.waiting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True),
                    1.0,
                )
        return supervisor

    try:
        supervisor = asyncio.run(run_case())
    finally:
        os.close(read_fd)
        os.close(write_fd)

    assert supervisor.killed, (
        "cancellation during attachment cleanup must still kill a stalled "
        f"supervisor; waits={supervisor.waits}"
    )
    assert supervisor.waits >= 2, (
        "the killed supervisor must be awaited again so it is reaped; got "
        f"{supervisor.waits} waits"
    )
