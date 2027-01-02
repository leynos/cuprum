"""Supervised teardown allowance-expiry contracts."""

from __future__ import annotations

import asyncio
import logging
import signal
import time
import typing as typ

import pytest

from cuprum import _supervisor_teardown
from cuprum._supervisor_process import terminate_supervised_process

if typ.TYPE_CHECKING:
    from cuprum._supervisor_teardown import _SupervisedView

if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


class _StuckProcess:
    """A supervised process double whose wait never completes."""

    pid = 4_000_006
    returncode: int | None = None
    cleanup_task = None
    cleanup_allowance = 5.0
    allowance_expired = False
    observation = None

    def __init__(self) -> None:
        """Record the signals the teardown attempted."""
        self.terminated = False
        self.killed = False
        self.hard_killed = False
        self.marks: list[tuple[bool, bool]] = []

    def start_cleanup(self) -> None:
        """Keep the absent cleanup task this double models."""

    def terminate(self) -> None:
        """Record the graceful request."""
        self.terminated = True

    def kill(self) -> None:
        """Record the forced request."""
        self.killed = True

    def hard_kill(self) -> None:
        """Record the last-resort kill of the supervisor itself."""
        self.hard_killed = True

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record the cleanup marks the teardown applies."""
        self.marks.append((incomplete, allowance_expired))

    async def wait(self) -> int:
        """Never complete, so the bounded waits must expire."""
        await asyncio.sleep(3600)
        return 0


def test_an_allowance_expiry_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that outlives its allowance is force-killed and reported."""
    process = _StuckProcess()

    async def run_case() -> bool:
        """Run the teardown against a process that never settles."""
        return await terminate_supervised_process(
            typ.cast("_SupervisedView", process), 0.0, clock=time.monotonic
        )

    monkeypatch.setattr(_supervisor_teardown, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.01)
    monkeypatch.setattr(_supervisor_teardown, "_FORCED_EXIT_WAIT_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        settled = asyncio.run(run_case())

    assert not settled, "a process that never settles cannot report success"
    assert process.terminated, "the teardown must request the graceful phase"
    assert process.killed, "the expired allowance must request the forced phase"
    assert process.hard_killed, "the final expiry must kill the supervisor itself"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        f"the expired allowance must be reported; got {caplog.messages!r}"
    )
    assert all(record.name == "cuprum._group_teardown" for record in caplog.records), (
        "the expiry record must come from the logger that emits it; got "
        f"{[record.name for record in caplog.records]!r}"
    )
