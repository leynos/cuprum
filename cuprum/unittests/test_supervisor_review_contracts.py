"""Edge contracts found while reviewing the supervised-descendant policy.

These cases pin behaviour that is easy to lose in a refactor: a reap batch is
bounded so the cleanup deadline stays reachable, a forced request shortens the
graceful window, a missing command status is not reported as supervision
success, asyncio output transports are released on the fallback backend, an
attachment failure sends the supervisor a cleanup request before settling it,
and a descriptor relocation failure releases everything acquired so far.

They complement the protocol and lifecycle suites; the real process-tree cases
live in ``test_supervised_descendants_lifecycle.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import errno
import logging
import os
import signal
import socket
import sys
import time
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership
    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum import TimeoutExpired
from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._line_callbacks import _LineActivity
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_transport import _stream_transport
from cuprum._subprocess_deadline import _remaining_deadline
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
    _drain_bound,
    _DrainState,
    _reconcile_collection_timeout,
)
from cuprum._subprocess_stream_post_exit import (
    _late_io_after_drain,
    _raise_if_io_finished_late,
    _WriterCompletion,
)
from cuprum._subprocess_stream_run import (
    _settle_group_and_reconcile_consumers,
    _settle_supervised_cleanup,
)
from cuprum._subprocess_stream_settlement import (
    _dispose_timer,
    _reconcile_bounded,
)
from cuprum._subprocess_timeout import _SubprocessTimeoutError
from cuprum._supervisor_cleanup import (
    _MAX_REAP_BATCH,
    _cleanup,
    _CleanupHooks,
    _Ledger,
    _reap,
)
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_handshake import _read_first_message
from cuprum._supervisor_process import (
    _SupervisedProcess,
    _SupervisedStatusMissingError,
    terminate_supervised_process,
)
from cuprum._supervisor_protocol import _FrameDecoder, _ProtocolError
from cuprum._supervisor_runtime import _read_spawn_request
from cuprum._supervisor_spawn import (
    _reclaim_supervisor,
    _spawn_request_payload,
    _start_supervisor,
    _start_with_deadline,
    _SupervisedSpawnConfig,
    _supervisor_argv,
)
from cuprum._wait4_spawn import _request_cleanup
from cuprum.capture_policy import FileBackedCapture
from cuprum.unittests._startup_abandon_support import _execution

_COMMAND_PID = 4_100_001
_WORKER_PID = 4_100_002
_linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the supervised descriptor transport is Linux-only",
)
pytestmark = pytest.mark.skipif(
    not hasattr(signal, "SIGKILL"),
    reason="the supervisor control mechanics need POSIX signals",
)


@pytest.fixture
def socket_pair() -> cabc.Iterator[tuple[socket.socket, socket.socket]]:
    """Yield a connected socket pair that closes both ends on teardown."""
    parent, child = socket.socketpair()
    with parent, child:
        yield parent, child


class _Clock:
    """A monotonic substitute advanced only when cleanup sleeps."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def sleep(self, _seconds: float) -> None:
        """Advance by a fixed step so the grace window is reached quickly."""
        self.now += 0.3


@dc.dataclass(slots=True)
class _FakeTree:
    """A child table whose exits and signals the test controls."""

    live: set[int]
    statuses: dict[int, int]
    graceful: dict[int, bool]
    kills: list[tuple[int, int]] = dc.field(default_factory=list)

    def wait4(self, _pid: int, _options: int) -> tuple[int, int, object]:
        """Return one exited child, then zero, then ``ECHILD``."""
        if self.statuses:
            child = next(iter(self.statuses))
            return child, self.statuses.pop(child), self._usage()
        if self.live:
            return 0, 0, self._usage()
        raise ChildProcessError

    def scan(self) -> tuple[int, ...]:
        """Return the live direct children."""
        return tuple(self.live)

    def kill(self, pid: int, number: int) -> None:
        """Record a signal and remove a child it can end."""
        self.kills.append((pid, number))
        if number == signal.SIGKILL or self.graceful.get(pid, True):
            self.live.discard(pid)
            self.statuses[pid] = signal.SIGKILL

    @staticmethod
    def _usage() -> object:
        """Return a ``wait4`` usage record."""
        return types.SimpleNamespace(ru_maxrss=10, ru_utime=0.1, ru_stime=0.2)


def test_reap_stops_after_its_batch_bound() -> None:
    """A stream of exiting children must not starve the cleanup deadline."""
    calls: list[int] = []

    def wait4(_pid: int, _options: int) -> tuple[int, int, object]:
        """Return a batch of exited children, then report no children."""
        calls.append(1)
        if len(calls) <= _MAX_REAP_BATCH:
            return 9_000 + len(calls), 0, _FakeTree._usage()
        raise ChildProcessError

    ledger = _Ledger(command_pid=-1)

    assert _reap(ledger, wait4=wait4), "a full batch must report that children remain"
    assert len(calls) == _MAX_REAP_BATCH, (
        f"one reap call must stop after {_MAX_REAP_BATCH} children; got {len(calls)}"
    )
    assert not _reap(ledger, wait4=wait4), (
        "the next batch must report that no child remains"
    )


def test_reaping_a_child_retires_its_signal_history() -> None:
    """A reused pid must not inherit the previous child's signalled pair."""
    tree = _FakeTree(live=set(), statuses={_WORKER_PID: 0}, graceful={})
    signalled = {(_WORKER_PID, int(signal.SIGTERM))}

    _reap(
        _Ledger(command_pid=_COMMAND_PID),
        wait4=tree.wait4,
        signalled=signalled,
    )

    assert signalled == set(), (
        f"a reaped child's signal history must be retired; got {signalled!r}"
    )


def test_a_forced_request_shortens_the_graceful_window() -> None:
    """A force request ends the remaining grace without extending the budget."""
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={_COMMAND_PID: 0},
        graceful={_WORKER_PID: False},
    )
    clock = _Clock()
    force = [False]

    def sleep(seconds: float) -> None:
        """Request the forced phase after the first graceful round."""
        force[0] = True
        clock.sleep(seconds)

    escalations: list[float] = []

    def kill(pid: int, number: int) -> None:
        """Record the clock reading at which an escalation was delivered."""
        if number == signal.SIGKILL:
            escalations.append(clock.now)
        tree.kill(pid, number)

    hooks = _CleanupHooks(
        wait4=tree.wait4,
        scan=tree.scan,
        kill=kill,
        clock=clock,
        sleep=sleep,
        force_requested=lambda: force[0],
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    _cleanup(ledger, grace=10.0, force=False, hooks=hooks)

    assert tree.kills == [
        (_WORKER_PID, signal.SIGTERM),
        (_WORKER_PID, signal.SIGKILL),
    ], f"the forced request must escalate at once; got {tree.kills!r}"
    assert escalations, "a forced request must escalate before the grace expires"
    assert escalations[0] < 1.0, (
        "a forced request must escalate well inside the 10 s grace; "
        f"got escalation times {escalations!r}"
    )


class _Transport:
    """A transport double that records its close."""

    def __init__(self) -> None:
        """Start open."""
        self.closed = False

    def close(self) -> None:
        """Record the close."""
        self.closed = True


class _Stream:
    """A stream double exposing its transport under asyncio's private name."""

    def __init__(self) -> None:
        """Attach a transport."""
        self._transport = _Transport()


class _AsyncioDelegate:
    """A delegate without the ``wait4`` owner's close method."""

    pid = _COMMAND_PID

    def __init__(self) -> None:
        """Expose the three streams the wrapper reads."""
        self.stdin = None
        self.stdout = _Stream()
        self.stderr = _Stream()


def test_close_output_transports_releases_asyncio_streams(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The wrapper closes the delegate's transports on the fallback backend."""
    parent, _child = socket_pair
    delegate = _AsyncioDelegate()
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", delegate),
        parent,
        typ.cast("_AsyncFrameReader", None),
        _COMMAND_PID,
    )

    process.close_output_transports()

    assert process.stdout is delegate.stdout, "the stdout stream must be held"
    assert process.stderr is delegate.stderr, "the stderr stream must be held"
    assert delegate.stdout._transport.closed, "stdout's transport must close"
    assert delegate.stderr._transport.closed, "stderr's transport must close"


class _MissingStatusProcess:
    """A process double whose supervisor recorded no command status."""

    pid = _COMMAND_PID
    returncode: int | None = None

    def __init__(self) -> None:
        """Start unsettled."""
        self.settled = False

    def terminate(self) -> None:
        """Accept the graceful request."""

    def kill(self) -> None:
        """Accept the forced request."""

    async def settle_cleanup(self) -> None:
        """Record that the teardown awaited cleanup."""
        self.settled = True

    async def wait(self) -> int:
        """Raise the missing-status failure immediately."""
        await asyncio.sleep(0)
        raise _SupervisedStatusMissingError


def test_a_missing_status_ends_the_teardown_without_success() -> None:
    """A status the supervisor never recorded is not reported as success."""
    process = _MissingStatusProcess()

    async def run_case() -> bool:
        """Run the teardown against a missing-status process."""
        return await terminate_supervised_process(
            typ.cast("asyncio.subprocess.Process", process),
            0.0,
        )

    assert not asyncio.run(run_case()), (
        "a missing status must not be treated as a settled teardown"
    )
    assert process.settled, "the teardown must still await cleanup settlement"


class _SettledDelegate:
    """A supervisor delegate that exits successfully."""

    pid = _COMMAND_PID

    def __init__(self, stdin: object = None) -> None:
        """Expose the given stdin and absent output streams."""
        self.stdin = stdin
        self.stdout = None
        self.stderr = None

    async def wait(self) -> int:
        """Return the supervisor's success status."""
        return 0

    def kill(self) -> None:
        """Accept the last-resort kill of the supervisor."""


class _Stdin:
    """A stdin writer double that records writes and closes."""

    def __init__(self, error: BaseException | None = None) -> None:
        """Optionally fail the first write."""
        self.error = error
        self.written: object = None
        self.closed = False

    def write(self, data: object) -> None:
        """Record the write, or raise the configured failure."""
        if self.error is not None:
            raise self.error
        self.written = data

    async def drain(self) -> None:
        """Accept the flush immediately."""

    def close(self) -> None:
        """Record the close."""
        self.closed = True


class _FinalReader:
    """A control reader holding one successful final record."""

    async def next_message(self) -> dict[str, object]:
        """Return the command's final record."""
        return {
            "type": "final",
            "status": 0,
            "exit_code": 3,
            "usage": None,
            "survivors": [],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "elapsed_s": 0.0,
        }


def _spawn_config() -> _SupervisedSpawnConfig:
    """Return a minimal spawn configuration for the request-size tests."""
    return _SupervisedSpawnConfig(
        argv=("/bin/true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.1,
    )


def test_an_oversized_spawn_request_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host refuses a request past the protocol's size limit."""
    monkeypatch.setattr(
        "cuprum._supervisor_spawn._MAX_SPAWN_REQUEST_BYTES",
        8,
    )

    with pytest.raises(ValueError, match="exceeds"):
        _spawn_request_payload(_spawn_config())


def test_the_supervisor_refuses_an_oversized_spawn_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor stops accumulating a request past the limit."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"{}")
    os.close(write_fd)
    monkeypatch.setattr(
        "cuprum._supervisor_runtime._MAX_SPAWN_REQUEST_BYTES",
        1,
    )

    with pytest.raises(_ProtocolError, match="size limit"):
        _read_spawn_request(read_fd)


class _SilentReader:
    """A control reader that never produces a record."""

    async def next_message(self) -> dict[str, object]:
        """Wait for a record that never arrives."""
        await asyncio.sleep(3600)
        return {}


class _IncompleteReader(_FinalReader):
    """A final record that names a surviving descendant."""

    async def next_message(self) -> dict[str, object]:
        """Return the final record with one survivor."""
        message = await super().next_message()
        message["survivors"] = [9_001]
        return message


class _SplitReader:
    """A control reader with an exit record followed by a final record."""

    def __init__(self) -> None:
        """Start before the exit record."""
        self._sent_exit = False

    async def next_message(self) -> dict[str, object]:
        """Return the exit record once, then a final record with a survivor."""
        if not self._sent_exit:
            self._sent_exit = True
            return {
                "type": "exited",
                "status": 0,
                "exit_code": 3,
                "usage": None,
            }
        return {
            "type": "final",
            "status": 0,
            "exit_code": 3,
            "usage": None,
            "survivors": [9_001],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": True,
            "elapsed_s": 0.1,
        }


class _NoFinalReader:
    """A control reader with an exit record and no final record."""

    def __init__(self) -> None:
        """Start before the exit record."""
        self._sent_exit = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the exit record once, then end the channel."""
        if not self._sent_exit:
            self._sent_exit = True
            return {
                "type": "exited",
                "status": 0,
                "exit_code": 3,
                "usage": None,
            }
        return None


def test_supervised_settlement_survives_cancellation() -> None:
    """A cancellation waits for settlement instead of interrupting it."""
    started = asyncio.Event()
    release = asyncio.Event()
    completed: list[bool] = []

    class _Process:
        """A process double whose settlement waits for the test."""

        async def settle_cleanup(self) -> None:
            """Hold settlement until the test releases it."""
            started.set()
            await release.wait()
            completed.append(True)

    async def run_case() -> None:
        """Cancel the waiter while its settlement is in flight."""
        task = asyncio.create_task(
            _settle_supervised_cleanup(
                typ.cast("asyncio.subprocess.Process", _Process())
            )
        )
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run_case())

    assert completed, "cancellation must not skip the settlement it interrupted"


def _empty_tasks() -> _RunTaskOwnership:
    """Return task ownership with no consumers and no stdin writer."""
    return typ.cast(
        "_RunTaskOwnership",
        types.SimpleNamespace(consumers=(None, None), stdin_task=None),
    )


def test_unproven_cleanup_uses_the_eof_window() -> None:
    """With no active work, unproven cleanup waits only the EOF window."""
    execution = types.SimpleNamespace(
        timeout=None,
        started_at=100.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: 105.0),
    )
    state = _DrainState(
        unproven=True,
        work_started=100.0,
        clock=lambda: 105.0,
        writer=_WriterCompletion(finished_at=0.0),
    )

    bound, preserve = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )

    assert bound == pytest.approx(2.0), (
        f"the EOF window must bound a settled drain; got {bound!r}"
    )
    assert preserve, "the EOF window must preserve the command's result"


def test_proven_cleanup_uses_the_run_deadline() -> None:
    """A proven cleanup keeps the run's own remaining deadline."""
    execution = types.SimpleNamespace(
        timeout=10.0,
        started_at=100.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: 105.0),
    )
    state = _DrainState(
        unproven=False,
        work_started=0.0,
        clock=lambda: 105.0,
        writer=_WriterCompletion(finished_at=0.0),
    )

    bound, preserve = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )

    assert bound == pytest.approx(5.0), (
        f"the drain must use what is left of the run deadline; got {bound!r}"
    )
    assert not preserve, "a proven cleanup must raise on expiry"


def test_an_expired_direct_deadline_stays_expired() -> None:
    """INHERIT and OWN_GROUP get no supervised cleanup accommodation."""
    execution = types.SimpleNamespace(
        timeout=10.0,
        started_at=100.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: 115.0),
    )
    state = _DrainState(
        unproven=False,
        work_started=0.0,
        clock=lambda: 115.0,
        writer=_WriterCompletion(finished_at=0.0),
    )

    bound, preserve = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )

    assert bound == pytest.approx(-5.0), (
        f"a direct policy must keep the expired deadline; got {bound!r}"
    )
    assert not preserve, "an expired direct deadline must raise"


def test_only_a_supervised_exit_wait_deducts_startup_time() -> None:
    """INHERIT and OWN_GROUP keep their full exit wait after a slow spawn."""
    observation = types.SimpleNamespace(monotonic_clock=lambda: 105.0)

    def execution(*, supervised: bool) -> _SubprocessExecution:
        """Return an execution started five seconds ago."""
        return typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                timeout=10.0,
                started_at=100.0,
                supervises_descendants=supervised,
                observation=observation,
            ),
        )

    assert _remaining_deadline(execution(supervised=False)) == pytest.approx(10.0), (
        "a direct policy must keep the timeout it had at the comparison base"
    )
    assert _remaining_deadline(execution(supervised=True)) == pytest.approx(5.0), (
        "a supervised run must share its budget with interruptible startup"
    )


def test_late_line_activity_after_the_drain_is_reported() -> None:
    """A callback finishing after the deadline is late after the drain too."""
    late = _LineActivity()
    late.begin()
    late.end(lambda: 115.0)
    on_time = _LineActivity()
    on_time.begin()
    on_time.end(lambda: 105.0)

    def execution(activity: _LineActivity) -> types.SimpleNamespace:
        """Return a supervised execution whose deadline is at 110."""
        return types.SimpleNamespace(
            supervises_descendants=True,
            timeout=10.0,
            started_at=100.0,
            on_line=object(),
            line_activity=activity,
        )

    writer = _WriterCompletion(finished_at=0.0)

    assert _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution(late)),
        writer,
    ), "a callback finishing at 115 is late for a deadline at 110"
    assert not _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution(on_time)),
        writer,
    ), "a callback finishing at 105 is not late for a deadline at 110"


def _active_activity() -> _LineActivity:
    """Return a line-activity record with one callback in flight."""
    activity = _LineActivity()
    activity.begin()
    return activity


@dc.dataclass(frozen=True, slots=True)
class _DrainCase:
    """One arrangement of the work and EOF windows."""

    timeout: float | None
    clock: float
    busy: bool
    expected: float
    preserve: bool


@pytest.mark.parametrize(
    "case",
    [
        _DrainCase(timeout=10.0, clock=103.0, busy=True, expected=7.0, preserve=False),
        _DrainCase(timeout=10.0, clock=103.0, busy=False, expected=2.0, preserve=True),
        _DrainCase(timeout=None, clock=103.0, busy=True, expected=2.0, preserve=False),
        _DrainCase(timeout=None, clock=103.0, busy=False, expected=2.0, preserve=True),
    ],
    ids=[
        "deadline-callback",
        "deadline-eof",
        "no-timeout-callback",
        "no-timeout-eof",
    ],
)
def test_drain_bound_separates_work_from_eof(case: _DrainCase) -> None:
    """Active work keeps its window; settled work gets only the EOF window."""
    execution = types.SimpleNamespace(
        timeout=case.timeout,
        started_at=100.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: case.clock),
        on_line=object() if case.busy else None,
        line_activity=_active_activity() if case.busy else _LineActivity(),
    )
    state = _DrainState(
        unproven=True,
        work_started=100.0,
        clock=lambda: case.clock,
        writer=_WriterCompletion(finished_at=0.0),
    )

    bound, preserve = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )

    assert bound == pytest.approx(case.expected), (
        f"the drain bound was wrong; got {bound!r}"
    )
    assert preserve is case.preserve, "the bound's expiry classification was wrong"


@pytest.mark.parametrize("timeout", [10.0, None], ids=["deadline", "no-deadline"])
def test_cancelled_line_activity_counts_as_late(timeout: float | None) -> None:
    """A callback cancelled by the drain did not finish its work."""
    activity = _LineActivity()
    activity.begin()
    activity.cancel()
    execution = types.SimpleNamespace(
        supervises_descendants=True,
        timeout=timeout,
        started_at=100.0,
        on_line=object(),
        line_activity=activity,
    )

    assert _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution),
        _WriterCompletion(finished_at=0.0),
    ), "a cancelled callback must not count as completed work"


def test_late_io_finalizes_captures_before_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late-I/O timeout finalizes capture handles before it propagates."""
    late = _LineActivity()
    late.begin()
    late.end(lambda: 115.0)
    execution = types.SimpleNamespace(
        supervises_descendants=True,
        timeout=10.0,
        started_at=100.0,
        on_line=object(),
        line_activity=late,
    )
    drains = (
        types.SimpleNamespace(payload="out"),
        types.SimpleNamespace(payload="err"),
    )
    finalized: list[object] = []

    async def record_finalize(
        drains_argument: object,
        captures_argument: object,
    ) -> None:
        """Record the finalization call."""
        await asyncio.sleep(0)
        finalized.append((drains_argument, captures_argument))

    monkeypatch.setattr(
        "cuprum._subprocess_stream_post_exit._finalize_capture_handles",
        record_finalize,
    )

    with pytest.raises(_SubprocessTimeoutError):
        asyncio.run(
            _raise_if_io_finished_late(
                typ.cast("_SubprocessExecution", execution),
                _WriterCompletion(finished_at=0.0),
                typ.cast("_DrainPair", drains),
                (None, None),
            )
        )

    assert finalized, "capture handles must be finalized before the timeout"


def test_the_supervisor_spawn_phase_uses_the_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled interruptible spawn expires within the run's budget."""

    async def slow_spawn(_config: object) -> object:
        """Never finish the spawn."""
        await asyncio.sleep(3600)
        return None

    monkeypatch.setattr("cuprum._supervisor_spawn._start_supervisor", slow_spawn)
    config = dc.replace(
        _spawn_config(),
        deadline=time.monotonic() + 0.01,
        configured_timeout=0.01,
    )

    with pytest.raises(TimeoutExpired):
        asyncio.run(_start_with_deadline(config))


def test_the_handshake_cap_is_not_a_run_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured timeout longer than the cap is a startup failure."""
    monkeypatch.setattr("cuprum._supervisor_handshake._START_TIMEOUT_S", 0.01)
    with pytest.raises(RuntimeError, match="did not report"):
        asyncio.run(
            _read_first_message(
                typ.cast("_AsyncFrameReader", _SilentReader()),
                ("/bin/true",),
                startup_timeout=20.0,
                configured_timeout=20.0,
            )
        )


def test_wait_for_exit_publishes_before_cleanup_settles(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The exit record settles the command before the final record arrives."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _SplitReader()),
        _COMMAND_PID,
    )

    async def run_case() -> int:
        """Wait for the exit, then for cleanup to settle."""
        exit_code = await process.wait_for_exit()
        await process.settle_cleanup()
        return exit_code

    assert asyncio.run(run_case()) == 3, "the exit record must publish first"
    assert process.cleanup_incomplete, "cleanup diagnostics must follow the final"
    assert process.cleanup_escalated, "the final record's escalation must survive"


def test_a_final_with_survivors_marks_cleanup_incomplete(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """Incomplete cleanup is visible to the stream-drain bound."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _IncompleteReader()),
        _COMMAND_PID,
    )

    assert asyncio.run(process.wait()) == 3, "the command's status must settle"
    assert process.cleanup_incomplete, (
        "a final record with survivors must mark the cleanup incomplete"
    )


def test_a_missing_final_record_bounds_the_drain(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An unproven cleanup bounds a pipe a survivor could still hold open."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _NoFinalReader()),
        _COMMAND_PID,
    )

    assert asyncio.run(process.wait()) == 3, "the command's status must settle"
    assert process.cleanup_incomplete, (
        "a supervisor without a final record leaves cleanup unproven"
    )
    state = _DrainState(
        unproven=True,
        work_started=0.0,
        clock=lambda: 5.0,
        writer=_WriterCompletion(finished_at=0.0),
    )
    remaining, bounded = _drain_bound(
        typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                timeout=None,
                started_at=0.0,
                observation=types.SimpleNamespace(monotonic_clock=lambda: 5.0),
            ),
        ),
        _empty_tasks(),
        state,
    )

    assert remaining == pytest.approx(2.0), (
        f"an unproven cleanup must use the EOF window; got {remaining!r}"
    )
    assert bounded, "an unproven cleanup's drain expiry must preserve the result"


def test_an_allowance_expiry_marks_cleanup_unproven(
    monkeypatch: pytest.MonkeyPatch,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A settlement that had to force the supervisor cannot claim completeness."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _SplitReader()),
        _COMMAND_PID,
    )

    async def run_case() -> None:
        """Settle a cleanup task that never ends, under a tiny allowance."""
        process._cleanup_task = asyncio.ensure_future(asyncio.sleep(3600))
        process._cleanup_allowance = 0.01
        await process.settle_cleanup()

    monkeypatch.setattr(
        "cuprum._supervisor_process._FORCED_EXIT_WAIT_S",
        0.01,
    )
    asyncio.run(run_case())

    assert process.cleanup_incomplete, (
        "forced settlement must mark the cleanup unproven for the drain"
    )


def test_a_cancelled_reconciliation_settles_its_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's cancellation must not leave reconciliation behind a shield."""

    async def run_case() -> tuple[bool, asyncio.Task[None]]:
        """Cancel the reconciliation while parked and await its consumer."""
        settled = False
        started = asyncio.Event()
        consumer = asyncio.ensure_future(asyncio.sleep(3600))

        async def reconcile(*_args: object) -> _DrainPair:
            """Park until cancelled, recording that the cancellation finished."""
            nonlocal settled
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled = True
            msg = "the parked reconciliation must be cancelled"
            raise AssertionError(msg)

        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(consumer, None), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None),
            ),
            tasks=tasks,
            pid=None,
        )
        reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
        await started.wait()
        reconciliation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        return settled, consumer

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._drain_context",
        lambda *_args, **_kwargs: None,
    )
    settled, consumer = asyncio.run(run_case())

    assert settled, "the settlement must be finalized before cancellation returns"
    assert consumer.cancelled(), "the run-owned consumer must be cancelled"


def test_a_twice_cancelled_reconciliation_waits_for_its_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation must not abandon the shielded settlement."""

    async def run_case() -> None:
        """Cancel twice while the shielded settlement is parked."""
        parked = asyncio.Event()
        released = asyncio.Event()
        finished = asyncio.Event()

        async def settlement() -> _DrainPair:
            """Park until released, recording that it ran to completion."""
            parked.set()
            try:
                await released.wait()
            finally:
                finished.set()
            return typ.cast("_DrainPair", None)

        async def reconcile(*_args: object) -> _DrainPair:
            """Run the settlement under the same shield the run uses."""
            return await _shielded_cleanup(settlement())

        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(None, None), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None),
            ),
            tasks=tasks,
            pid=None,
        )
        reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
        await parked.wait()
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            "the reconciliation must keep waiting for its shielded settlement"
        )
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        assert finished.is_set(), (
            "the shielded settlement must finish before cancellation returns"
        )

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._drain_context",
        lambda *_args, **_kwargs: None,
    )
    asyncio.run(run_case())


def test_disposing_the_timer_ignores_a_handled_cancellation() -> None:
    """A handled cancellation must not make the timer's own cancellation raise."""

    async def run_case() -> None:
        """Catch an earlier cancellation, then dispose a timer without a new one."""
        task = asyncio.current_task()
        assert task is not None, "the case must run inside a task"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        assert task.cancelling() > 0, "the handled cancellation must stay counted"
        timer = asyncio.ensure_future(asyncio.sleep(3600))
        await _dispose_timer(timer)
        await asyncio.gather(timer, return_exceptions=True)
        assert timer.cancelled(), "the timer must still be cancelled"

    asyncio.run(run_case())


def test_disposing_the_timer_preserves_caller_cancellation() -> None:
    """A cancellation during timer disposal must not become a result."""

    async def run_case() -> None:
        """Cancel the disposal after it has cancelled and awaited the timer."""
        timer = asyncio.ensure_future(asyncio.sleep(3600))
        disposal = asyncio.ensure_future(_dispose_timer(timer))
        # Queue the cancel behind the disposal's first step, so it lands while
        # the task is awaiting the timer it just cancelled.
        asyncio.get_running_loop().call_soon(disposal.cancel)
        with pytest.raises(asyncio.CancelledError):
            await disposal
        await asyncio.gather(timer, return_exceptions=True)
        assert timer.cancelled(), "the timer must end cancelled either way"

    asyncio.run(run_case())


def _owned_tasks(
    consumers: tuple[asyncio.Task[typ.Any] | None, ...],
    captures: tuple[object, object] = (None, None),
) -> _RunTaskOwnership:
    """Return task ownership for a reconciliation case."""
    return typ.cast(
        "_RunTaskOwnership",
        types.SimpleNamespace(
            consumers=consumers,
            stdin_task=None,
            idle=None,
            captures=captures,
            discard_on_cancel=None,
        ),
    )


async def _cancel_twice(reconciliation: asyncio.Task[typ.Any]) -> None:
    """Cancel a reconciliation twice, yielding between the requests."""
    for round_number in range(2):
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            f"cancellation round {round_number} must not abandon the reconciliation"
        )


async def _spawn_pipe_holder() -> asyncio.subprocess.Process:
    """Start a real child whose output pipes stay open."""
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


def _transport_is_closing(stream: asyncio.StreamReader | None) -> bool:
    """Return whether the transport carrying *stream* is closing."""
    transport = _stream_transport(stream)
    is_closing = getattr(transport, "is_closing", None)
    return callable(is_closing) and bool(is_closing())


async def _cancel_resistant_reader(
    stream: asyncio.StreamReader,
    cancelling: asyncio.Event,
    released: asyncio.Event,
) -> None:
    """Read a real stream and absorb the first cancellation until released."""
    try:
        await stream.read()
    except asyncio.CancelledError:
        cancelling.set()
        await released.wait()
        raise


def test_the_production_reconcile_settles_captures_and_transports(
    tmp_path: Path,
) -> None:
    """A twice-cancelled reconcile frees real readers, captures, and transports."""
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)

    async def run_case() -> None:
        """Park the reconcile on real readers, cancel twice, then release."""
        released = asyncio.Event()
        cancelling = asyncio.Event()
        process = await _spawn_pipe_holder()
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        try:
            stdout, stderr = process.stdout, process.stderr
            assert stdout is not None, "the pipe holder must expose stdout"
            assert stderr is not None, "the pipe holder must expose stderr"
            consumers = (
                asyncio.ensure_future(
                    _cancel_resistant_reader(stdout, cancelling, released)
                ),
                asyncio.ensure_future(
                    _cancel_resistant_reader(stderr, cancelling, released)
                ),
            )
            ctx = _CollectionContext(
                process=process,
                execution=_execution(policy),
                tasks=_owned_tasks(consumers, (sink, None)),
                pid=None,
            )
            reconciliation = asyncio.ensure_future(
                _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
            )
            await cancelling.wait()
            await _cancel_twice(reconciliation)
            released.set()
            with pytest.raises(asyncio.CancelledError):
                await reconciliation
            assert all(consumer.done() for consumer in consumers), (
                "every real reader must be settled at return"
            )
            assert _transport_is_closing(process.stdout), (
                "the real stdout transport must be closing at return"
            )
            assert _transport_is_closing(process.stderr), (
                "the real stderr transport must be closing at return"
            )
            assert not await asyncio.to_thread(os.listdir, tmp_path), (
                "the capture spill must be removed at return"
            )
        finally:
            process.kill()
            await process.wait()

    asyncio.run(run_case())


def test_the_production_reconcile_settles_readers_on_twice_cancellation() -> None:
    """A double cancel waits for the production reconcile to settle its work."""

    async def run_case() -> None:
        """Cancel twice while the shielded production reconcile is parked."""
        released = asyncio.Event()
        readers_cancelling = asyncio.Event()
        closed: list[bool] = []

        async def stubborn_reader() -> None:
            """Absorb the first cancellation until the test releases it."""
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                readers_cancelling.set()
                await released.wait()
                raise

        consumers = tuple(asyncio.ensure_future(stubborn_reader()) for _ in range(2))
        process = types.SimpleNamespace(
            close_output_transports=lambda: closed.append(True)
        )
        execution = types.SimpleNamespace(
            timeout=None,
            owns_process_group=False,
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=None,
        )
        tasks = types.SimpleNamespace(
            consumers=consumers,
            stdin_task=None,
            idle=None,
            captures=(None, None),
            discard_on_cancel=None,
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", process),
            execution=typ.cast("_SubprocessExecution", execution),
            tasks=typ.cast("_RunTaskOwnership", tasks),
            pid=None,
        )
        reconciliation = asyncio.ensure_future(
            _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
        )
        await readers_cancelling.wait()
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            "the production reconciliation must wait for its readers"
        )
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        assert all(consumer.done() for consumer in consumers), (
            "every run-owned reader must be settled at return"
        )
        assert all(consumer.cancelled() for consumer in consumers), (
            "the readers must be cancelled, not left running"
        )
        assert closed, "the output transports must be released at return"

    asyncio.run(run_case())


class _RecordedTimeoutError(TimeoutError):
    """Stop a stubbed timeout handler once it has recorded its arguments."""


@dc.dataclass(slots=True)
class _RecordingTimeout:
    """A timeout handler double that records what it was given."""

    stdout_text: str | bytes | None = None
    stderr_text: str | bytes | None = None
    timeout: float | None = None
    called: bool = False

    def __call__(
        self,
        _exc: TimeoutError,
        *,
        stdout_text: str | bytes | None,
        stderr_text: str | bytes | None,
        timeout: float | None,
    ) -> typ.NoReturn:
        """Record the arguments, then stop the caller."""
        self.stdout_text = stdout_text
        self.stderr_text = stderr_text
        self.timeout = timeout
        self.called = True
        raise _RecordedTimeoutError


def test_an_expired_reconciliation_reports_settled_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed stream's text must survive an expired reconciliation."""
    handler = _RecordingTimeout()

    async def expire(*_args: object) -> _DrainPair:
        """Stand in for a reconciliation that never returns its drains."""
        await asyncio.sleep(0)
        return typ.cast("_DrainPair", None)

    async def run_case() -> None:
        """Expire reconciliation with one stream complete and one cancelled."""
        kept = asyncio.ensure_future(
            asyncio.sleep(0, result=types.SimpleNamespace(payload="kept"))
        )
        await kept
        gone = asyncio.ensure_future(asyncio.sleep(3600))
        gone.cancel()
        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(kept, gone), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None),
            ),
            tasks=tasks,
            pid=None,
        )
        with pytest.raises(_RecordedTimeoutError):
            await _reconcile_collection_timeout(
                ctx,
                _CollectionExpiredError(preserve=False),
                expire,
                _CollectionExpiry(preserve=False),
            )
        await asyncio.gather(gone, return_exceptions=True)

    monkeypatch.setattr("cuprum._subprocess_stream_deadline._reconcile_bounded", expire)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_deadline._drain_context",
        lambda *_args, **_kwargs: types.SimpleNamespace(
            captures=(None, None), capture_bytes=False
        ),
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_deadline._handle_stream_timeout",
        handler,
    )
    asyncio.run(run_case())

    assert handler.called, "the timeout handler must have received the expiry"
    assert handler.stdout_text == "kept", (
        f"the settled stdout capture must survive; got {handler.stdout_text!r}"
    )
    assert handler.stderr_text is None, (
        "the cancelled stream must contribute its empty capture; "
        f"got {handler.stderr_text!r}"
    )


def test_a_startup_handshake_uses_the_run_budget() -> None:
    """A run budget shorter than the handshake cap raises TimeoutExpired."""
    with pytest.raises(TimeoutExpired):
        asyncio.run(
            _read_first_message(
                typ.cast("_AsyncFrameReader", _SilentReader()),
                ("/bin/true",),
                startup_timeout=0.01,
                configured_timeout=0.01,
            )
        )


def test_the_supervisor_runs_isolated_from_startup_settings() -> None:
    """The supervisor interpreter ignores PYTHON* settings and site hooks."""
    argv = _supervisor_argv(5, 6)

    assert argv[1:3] == ("-I", "-S"), (
        f"the supervisor must run isolated and without site; got {argv!r}"
    )


def test_communicate_settles_the_status_without_a_transport(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """``communicate()`` must not rely on the delegate's asyncio transport."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    stdout, stderr = asyncio.run(process.communicate())

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"communicate() must settle the command's status; got {process.returncode!r}"
    )


def test_communicate_closes_stdin_without_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A piped stdin is closed even when communicate() has nothing to write."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    asyncio.run(process.communicate())

    assert stdin.closed, "communicate() must close a piped stdin even without input"


def test_communicate_forwards_non_empty_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The supplied payload reaches stdin and the command's status survives."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert stdin.written == b"payload", (
        f"the payload must reach stdin unchanged; got {stdin.written!r}"
    )
    assert stdin.closed, "communicate() must close stdin after the write"
    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"the command's status must survive the write; got {process.returncode!r}"
    )


def test_communicate_settles_when_stdin_closes_early(
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An early stdin close is reported, and the command's result survives."""
    stdin = _Stdin(BrokenPipeError())
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    with caplog.at_level(
        logging.WARNING,
        logger="cuprum._supervisor_pipes",
    ):
        stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"an early stdin close must not replace the command's status; got "
        f"{process.returncode!r}"
    )
    assert "cuprum.supervised_stdin_closed" in caplog.text, (
        f"the early close must be reported; got {caplog.messages!r}"
    )


class _UnreapableDelegate:
    """A supervisor delegate that ignores SIGKILL."""

    pid = _COMMAND_PID

    def kill(self) -> None:
        """Accept the forced kill."""

    async def wait(self) -> int:
        """Never settle."""
        await asyncio.sleep(3600)
        return 0


def test_an_unreapable_supervisor_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that survives SIGKILL leaves a visible warning."""
    monkeypatch.setattr("cuprum._supervisor_handshake._RECLAIM_TIMEOUT_S", 0.01)

    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_handshake"):
        status = asyncio.run(
            _reclaim_supervisor(
                typ.cast(
                    "asyncio.subprocess.Process",
                    _UnreapableDelegate(),
                )
            )
        )

    assert status is None, "an unreapable supervisor has no status"
    assert "cuprum.supervised_reclaim_failed" in caplog.text, (
        f"the unreapable supervisor must be reported; got {caplog.messages!r}"
    )


@_linux_only
def test_attachment_failure_sends_a_forced_terminate(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The attachment-failure route asks the supervisor to clean up first."""
    writer, reader = socket_pair
    reader.settimeout(1.0)

    _request_cleanup(writer.fileno())
    messages = _FrameDecoder().feed(reader.recv(65536))

    assert messages == [{"type": "terminate", "force": True}], (
        f"the supervisor must receive a forced terminate; got {messages!r}"
    )


def test_terminate_sends_the_graceful_request(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """``terminate()`` asks the supervisor for the graceful phase."""
    parent, child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _AsyncioDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", None),
        _COMMAND_PID,
    )

    process.terminate()

    child.settimeout(1.0)
    messages = _FrameDecoder().feed(child.recv(65536))

    assert messages == [{"type": "terminate", "force": False}], (
        f"the supervisor must receive a graceful terminate; got {messages!r}"
    )


def test_a_supervised_signal_other_than_term_or_kill_is_refused(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A signal the control protocol cannot carry is refused, not misdelivered."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _AsyncioDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", None),
        _COMMAND_PID,
    )

    with pytest.raises(ValueError, match="can deliver only"):
        process.send_signal(signal.SIGINT)


@_linux_only
def test_relocation_failure_releases_acquired_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure before the spawn closes the memfd, socket, and duplicate."""
    raw = os.open(os.devnull, os.O_RDONLY)
    calls: list[int] = []

    def above(fd: int) -> int:
        """Leave the memfd in place, then refuse the socket relocation."""
        calls.append(fd)
        if len(calls) > 1:
            os.close(fd)
            raise OSError(errno.EMFILE, "too many open files")
        return fd

    def create_memfd(*_args: object, **_kwargs: object) -> int:
        """Return the descriptor the test owns."""
        return raw

    sockets: list[socket.socket] = []
    real_socketpair = socket.socketpair

    def record_socketpair(
        *_args: object,
        **_kwargs: object,
    ) -> tuple[socket.socket, socket.socket]:
        """Return a real pair while recording both ends."""
        parent, child = real_socketpair()
        sockets.extend((parent, child))
        return parent, child

    monkeypatch.setattr("cuprum._supervisor_spawn.above_standard", above)
    monkeypatch.setattr(
        "cuprum._supervisor_spawn.os.memfd_create",
        create_memfd,
        raising=False,
    )
    monkeypatch.setattr(
        "cuprum._supervisor_spawn.socket.socketpair",
        record_socketpair,
    )
    config = _SupervisedSpawnConfig(
        argv=("true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.1,
    )

    with pytest.raises(OSError, match="too many open files"):
        asyncio.run(_start_supervisor(config))

    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(raw)
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(calls[1])
    assert sockets[0].fileno() == -1, (
        "the parent control socket must be closed on a failed startup"
    )


def test_above_standard_leaves_high_descriptors_alone() -> None:
    """A descriptor already above the standard streams is not duplicated."""
    read_fd, write_fd = os.pipe()
    try:
        assert above_standard(read_fd) == read_fd, (
            "a high descriptor must keep its number"
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)


@_linux_only
def test_relocation_failure_closes_the_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A descriptor whose relocation fails is closed by the relocation rule."""
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr("cuprum._supervisor_fds._LAST_STANDARD_FD", read_fd)

    def fail(*_args: object) -> int:
        """Refuse the relocation."""
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr("cuprum._supervisor_fds.fcntl.fcntl", fail)

    try:
        with pytest.raises(OSError, match="too many open files"):
            above_standard(read_fd)
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(read_fd)
    finally:
        os.close(write_fd)


@pytest.mark.parametrize("missing", ["stdout", "stderr"], ids=["stdout", "stderr"])
def test_close_output_transports_handles_an_absent_stream(
    missing: str,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An absent fallback stream is skipped rather than raising."""
    parent, _child = socket_pair
    delegate = _AsyncioDelegate()
    setattr(delegate, missing, None)
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", delegate),
        parent,
        typ.cast("_AsyncFrameReader", None),
        _COMMAND_PID,
    )

    process.close_output_transports()

    present = "stderr" if missing == "stdout" else "stdout"
    assert getattr(delegate, present)._transport.closed, (
        f"the present {present} transport must still close"
    )
