"""Settlement of a raw supervisor when pipe attachment fails.

The attachment-failure route asks a supervisor to clean up and then settles
it without signalling a process group. A cancellation arriving during that
settlement must not abandon a stalled supervisor un-killed and unreaped, so
the settlement is bounded and shielded as one operation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import typing as typ

import pytest

from cuprum import _wait4_spawn
from cuprum._wait4_spawn import DirectProcessConfig
from cuprum.events import GroupTeardownOutcome
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _EventDetails, _StageObservation

pytestmark = _posix_only


class _CleanupObservation:
    """Record actual group teardown events from raw settlement."""

    def __init__(self) -> None:
        """Start with no outcomes published."""
        self.events: list[_EventDetails] = []

    def emit(self, _phase: str, details: _EventDetails) -> None:
        """Retain one group teardown outcome."""
        self.events.append(details)


class _RaisingWarningHandler(logging.Handler):
    """Expose failures from an application-installed warning handler."""

    def __init__(self, failure: type[BaseException]) -> None:
        """Choose the handler's failure type."""
        super().__init__()
        self.failure = failure

    def emit(self, record: logging.LogRecord) -> None:
        """Raise while rendering every settlement warning."""
        message = "warning handler failure"
        raise self.failure(message)


@pytest.fixture(params=[None, RuntimeError, asyncio.CancelledError])
def cleanup_observation(
    request: pytest.FixtureRequest,
) -> cabc.Iterator[_CleanupObservation]:
    """Keep the real reporter active with an optional failing warning handler."""
    logger = logging.getLogger("cuprum._group_teardown")
    handler = None if request.param is None else _RaisingWarningHandler(request.param)
    if handler is not None:
        logger.addHandler(handler)
    try:
        yield _CleanupObservation()
    finally:
        if handler is not None:
            logger.removeHandler(handler)
            handler.close()


class _StallingSupervisor:
    """A raw supervisor that ignores the allowance until it is killed."""

    pid = 4_100_009

    def __init__(self, *, stalls_after_kill: bool) -> None:
        """Start alive, waiting, and unkilled."""
        self.stalls_after_kill = stalls_after_kill
        self.error = OSError("simulated pipe attachment failure")
        self.killed = False
        self.waits = 0
        self.waiting = asyncio.Event()

    def close_failed_attachment_pipes(self) -> tuple[Exception, ...]:
        """Accept release of the fake's absent attached pipes."""
        return ()

    def kill(self) -> None:
        """Record the forced kill that lets the settle reap the supervisor."""
        self.killed = True

    async def wait(self) -> int:
        """Park until killed, then report the signal that ended the process."""
        self.waits += 1
        if self.killed and not self.stalls_after_kill:
            return -9
        self.waiting.set()
        await asyncio.sleep(3600)
        return 0

    async def connect_pipes(self) -> None:
        """Fail as a broken pipe attachment does."""
        raise self.error


def _attachment_config(
    monkeypatch: pytest.MonkeyPatch,
    supervisor: _StallingSupervisor,
    control_fd: int,
) -> DirectProcessConfig:
    """Install the raw supervisor double and describe its attachment request."""
    monkeypatch.setattr(_wait4_spawn, "_spawn_popen", lambda _config: None)
    monkeypatch.setattr(_wait4_spawn, "_Wait4Process", lambda *_args: supervisor)
    return DirectProcessConfig(
        argv=("true",),
        stdin=None,
        stdout=None,
        stderr=None,
        env=None,
        cwd=None,
        cleanup_control_fd=control_fd,
    )


@pytest.mark.parametrize("caller_cancels", [False, True])
@pytest.mark.parametrize("stalls_after_kill", [False, True])
def test_attachment_cleanup_reports_before_propagating_the_primary_failure(
    monkeypatch: pytest.MonkeyPatch,
    caller_cancels: bool,
    stalls_after_kill: bool,
    cleanup_observation: _CleanupObservation,
) -> None:
    """Publish both settlement outcomes before attachment error or cancellation."""
    monkeypatch.setattr("cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S", 0.05)
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.05)
    observation = typ.cast("_StageObservation", cleanup_observation)
    read_fd, write_fd = os.pipe()

    async def run_case() -> _StallingSupervisor:
        """Start the cleanup, cancel it mid-settlement, and report the fake."""
        supervisor = _StallingSupervisor(stalls_after_kill=stalls_after_kill)

        config = _attachment_config(monkeypatch, supervisor, write_fd)
        task = asyncio.ensure_future(
            _wait4_spawn.spawn_wait4_process(
                config, state=_wait4_spawn.DirectProcessState(observation=observation)
            )
        )
        try:
            await asyncio.wait_for(supervisor.waiting.wait(), 1.0)
            if caller_cancels:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1.0)
            else:
                with pytest.raises(
                    OSError, match="simulated pipe attachment failure"
                ) as caught:
                    await asyncio.wait_for(task, 1.0)
                assert caught.value is supervisor.error, "preserve the attachment error"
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

    expected = [GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED]
    if stalls_after_kill:
        expected.append(GroupTeardownOutcome.SUPERVISED_RECLAIM_FAILED)
    assert [event.group_outcome for event in cleanup_observation.events] == expected, (
        "publish each expired settlement wait even when its warning handler fails"
    )
    assert all(event.pid == supervisor.pid for event in cleanup_observation.events), (
        "settlement outcomes must identify this raw supervisor"
    )
