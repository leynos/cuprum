"""Child doubles and handle assembly for the bounded-teardown tests.

The property under test is an ordering between a caller and a child that never
publishes an exit, and no real child can be made to do that without a kernel
stall. This module therefore supplies the one thing the production teardown
paths cannot get from a real process on demand — a child whose ``wait`` never
returns until the test says so — and assembles the *real* surrounding record
around it, so the stop, the escalation, the settlement, and the result assembly
under test are the production ones.

``_GatedProcess`` is deliberately small. It answers the two questions the
teardown asks of a child — how it ended, and wait until it does — plus the
signals it receives, which is what proves the escalation still happens after
the caller has already been released.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum._byte_stream.handle import RunningBytesCommand
from cuprum._byte_stream.wiring import build_byte_streams
from cuprum._execution_tracking import _ExecutionTracking
from cuprum._pipeline_types import _EventDetails, _ExecutionHooks, _StageObservation
from cuprum._sink_lifecycle import _SinkBracket
from cuprum._stdio_plan import _resolve_stdio
from cuprum._streams import _RelayDiagnostics
from cuprum._subprocess_spawn import _SubprocessExecution
from cuprum._subprocess_wait_types import _RunTaskOwnership
from cuprum.capture_policy import FullCapture
from cuprum.sh import ExecutionContext, RunOutputOptions
from cuprum.unittests._signal_statuses import _KILLED
from cuprum.unittests._stream_drain_support import captured
from tests.helpers.catalogue import python_builder

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_finish import _CapturedDrain

__all__ = [
    "_EventRecorder",
    "_GatedProcess",
    "_HandleConfig",
    "_byte_handle",
    "_stage_observation",
]

#: Grace the teardown allows between ``SIGTERM`` and ``SIGKILL``. Short,
#: because the cases time their assertions against events rather than the clock.
_GRACE = 0.05


class _GatedProcess:
    """A child double that ignores both signals until the test releases it.

    A real child that does not act on ``SIGKILL`` is a process the kernel is
    holding in uninterruptible sleep, which no test can arrange. This double
    reproduces the only property that matters to the teardown: a ``wait`` that
    does not return, for as long as the test keeps it gated.

    The signals it receives are recorded, so a case can prove the escalation
    still ran after the caller had already been released, and the release gate
    is a separate event from the signal notification, so a graceful stop and a
    forced one remain distinguishable.
    """

    def __init__(self, *, pid: int = 4_321) -> None:
        """Start gated, recording nothing delivered."""
        # A plausible PID rather than a real one: every assertion reads the
        # double directly, and no production path looks the number up.
        self.pid = pid
        self.returncode: int | None = None
        self.kernel_exit_code: int | None = None
        # The reconciliation releases output transports a real child's owner
        # would have opened. A double has none, so both read as absent and the
        # release skips them rather than inventing a descriptor.
        self.stdout = None
        self.stderr = None
        self.signals: list[int] = []
        self.terminate_calls = 0
        self.kill_calls = 0
        #: Held closed by the test until it wants the child to publish an exit.
        self.release = asyncio.Event()
        #: Opened by the supervisee's ``wait`` once it is actually blocked, so a
        #: case can release a child it has proved is being waited on.
        self.waiting = asyncio.Event()

    def terminate(self) -> None:
        """Record ``SIGTERM`` without ending the double."""
        self.terminate_calls += 1
        self.signals.append(-15)

    def kill(self) -> None:
        """Record ``SIGKILL`` without ending the double, until released."""
        self.kill_calls += 1
        self.signals.append(-9)

    def send_signal(self, signal_number: int) -> None:
        """Record a caller-named signal without ending the double."""
        self.signals.append(signal_number)

    async def wait(self) -> int:
        """Block until the test releases the double, then publish its exit."""
        self.waiting.set()
        await self.release.wait()
        if self.returncode is None:
            self.returncode = _KILLED
        return self.returncode

    def publish(self, code: int) -> None:
        """Publish *code* as the double's exit and release its waiter.

        Idempotent: the safety release may have already published a code, and
        a caller publishing its own afterwards would otherwise have to know.
        """
        if self.returncode is None:
            self.returncode = code
        self.release.set()

    def release_after(self, seconds: float) -> None:
        """Release the double after *seconds*, whatever the test is doing.

        This exists to turn a hang into a failure. A teardown with no ceiling
        never returns the caller, and a shielded wait absorbs the cancellation
        a test timeout would deliver, so a broken implementation would stall
        the whole session rather than failing one case. Releasing the child
        from a timer the loop owns means a broken implementation returns — late
        — and the case's own assertions then fail on the facts they check.

        The delay must be far longer than every bound and grace a case uses, so
        it cannot fire while the behaviour under test is passing.
        """
        asyncio.get_running_loop().call_later(
            seconds,
            self.publish,
            _KILLED,
        )


@dc.dataclass(slots=True)
class _EventRecorder:
    """One run's observe hook, keeping each event and its phase in order.

    The handoff is observable only through the event channel, so a case needs
    the whole event, not just its phase. Keeping both from one list preserves
    the published order, which is what lets a case assert that nothing settled
    before the handoff.

    ``settled`` is an event rather than a polled flag because the settlement
    waits out the capture end-of-file grace after the child is reaped, which is
    a real delay the test must be able to wait on without guessing how long it
    is.
    """

    events: list[object] = dc.field(default_factory=list)
    #: Set once a terminal ``settled`` event has been recorded.
    settled: asyncio.Event = dc.field(default_factory=asyncio.Event)

    def __call__(self, event: object) -> None:
        """Record one published event."""
        self.events.append(event)
        if typ.cast("typ.Any", event).phase == "settled":
            self.settled.set()

    @property
    def phases(self) -> list[str]:
        """The phase of each recorded event, in publication order."""
        return [typ.cast("typ.Any", event).phase for event in self.events]

    def of_phase(self, phase: str) -> list[object]:
        """Return the recorded events whose phase is *phase*."""
        return [
            event for event in self.events if typ.cast("typ.Any", event).phase == phase
        ]


@dc.dataclass(frozen=True, slots=True)
class _HandleConfig:
    """What a case varies about the run behind a stubbed byte handle.

    Every field is a straight pass-through to the record the handle is driven
    through: how long the context lets the teardown take, how long it waits
    before the forced signal, and how long the stubbed consumers stay open past
    the capture grace.
    """

    teardown_timeout: float | None = None
    grace: float = _GRACE
    drain_delay: float = 0.0
    observe_hooks: tuple[object, ...] = ()


#: The configuration a case leaves alone unless it is varying something.
_UNVARIED = _HandleConfig()


async def _consumer(delay: float = 0.0) -> _CapturedDrain:
    """Stand in for a consumer that has already drained its pipe."""
    await asyncio.sleep(max(0, delay))
    return captured(b"")


def _stage_observation() -> _StageObservation:
    """Return an observation with no hooks, for a seam that needs one.

    The bounded teardown reports a handoff against an observation, so a test
    that drives it directly needs a real one. Nothing observes this, which is
    also the unobserved case the handoff must tolerate.

    Returns
    -------
    _StageObservation
        The observation, carrying a fresh execution id and no hooks.
    """
    return _StageObservation(
        cmd=python_builder()("-c", "pass"),
        hooks=_ExecutionHooks(before_hooks=(), after_hooks=(), observe_hooks=()),
        tags={},
        cwd=None,
        env_overlay=None,
        pending_tasks=[],
        wall_clock=time.monotonic,
    )


def _byte_handle(
    process: _GatedProcess,
    config: _HandleConfig = _UNVARIED,
) -> tuple[RunningBytesCommand, _StageObservation]:
    """Return a byte handle owning *process*, ready to be driven.

    Every field of the assembled record is real except the child: the tracking,
    the bracket, the observation, the byte queues, and the settlement plan are
    the objects ``SafeCmd.start_bytes`` builds, so the paths under test are the
    production ones and only the process is a double.

    Returns
    -------
    tuple[RunningBytesCommand, _StageObservation]
        The handle, and the observation its events are published through.
    """
    command = python_builder()("-c", "pass")
    observation = _StageObservation(
        cmd=command,
        hooks=_ExecutionHooks(
            before_hooks=(),
            after_hooks=(),
            observe_hooks=typ.cast("typ.Any", config.observe_hooks),
        ),
        tags={},
        cwd=None,
        env_overlay=None,
        pending_tasks=[],
        wall_clock=time.monotonic,
    )
    execution = _SubprocessExecution(
        cmd=command,
        ctx=ExecutionContext(
            cancel_grace=config.grace,
            teardown_timeout=config.teardown_timeout,
        ),
        capture_stdout=FullCapture(),
        capture_stderr=FullCapture(),
        echo_stdout=False,
        echo_stderr=False,
        max_echo_line_bytes=None,
        sink_session=None,
        timeout=None,
        observation=observation,
        stdio=_resolve_stdio(None, RunOutputOptions()),
        capture_bytes=True,
        live_streams=True,
    )
    ownership = _RunTaskOwnership(
        stdin_task=None,
        consumers=(
            asyncio.ensure_future(_consumer(config.drain_delay)),
            asyncio.ensure_future(_consumer(config.drain_delay)),
        ),
        discard_on_cancel=asyncio.Event(),
        relay_diagnostics=(_RelayDiagnostics(), _RelayDiagnostics()),
    )
    # The ``plan`` event is what licence the terminal ``settled`` event has: a
    # run that never announced its intent is reported as ancillary only. The
    # production preparation emits it before the spawn, so the record under
    # test is assembled the same way.
    observation.emit("plan", _EventDetails(pid=None))
    run = typ.cast("typ.Any", _handle_run(process, execution, ownership))
    return RunningBytesCommand(run, build_byte_streams(8)), observation


def _handle_run(
    process: _GatedProcess,
    execution: _SubprocessExecution,
    ownership: _RunTaskOwnership,
) -> object:
    """Build the production ``_HandleRun`` around the double.

    Imported here rather than at module scope so the record's own module pays
    nothing for a helper only the tests use.

    Returns
    -------
    object
        The production record, with the double cast into its process slot.
    """
    from cuprum._process_handle.tasks import (
        _HandleRun,
    )

    started_at = time.perf_counter()
    return _HandleRun(
        process=typ.cast("asyncio.subprocess.Process", process),
        execution=execution,
        started_at=started_at,
        wall_clock_started_at=time.time(),
        tracking=_ExecutionTracking(
            execution_hooks=_ExecutionHooks((), (), ()),
            pending_tasks=[],
            sink_bracket=_SinkBracket(None),
        ),
        ownership=ownership,
    )
