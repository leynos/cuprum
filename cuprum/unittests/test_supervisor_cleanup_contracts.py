"""Cleanup contracts for the supervised-descendant policy.

These cases pin the cleanup decisions that are easy to lose in a
refactor: a bounded reap batch, a forced request shortening the
graceful window, a missing status that is not supervision success, and
the fallback backend's transport release.
"""

from __future__ import annotations

import asyncio
import signal
import typing as typ

if typ.TYPE_CHECKING:
    import socket

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum._supervisor_cleanup import (
    _MAX_REAP_BATCH,
    _cleanup,
    _CleanupHooks,
    _Ledger,
    _reap,
)
from cuprum._supervisor_process import (
    _SupervisedProcess,
    terminate_supervised_process,
)
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _WORKER_PID,
    _AsyncioDelegate,
    _Clock,
    _FakeTree,
    _MissingStatusProcess,
    _posix_only,
)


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


pytestmark = _posix_only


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


def test_a_missing_status_ends_the_teardown_without_success() -> None:
    """A status the supervisor never recorded is not reported as success."""
    process = _MissingStatusProcess()

    async def run_case() -> bool:
        """Run the teardown against a missing-status process."""
        typ.cast("typ.Any", process).cleanup_task = process.settled_task()
        return await terminate_supervised_process(
            typ.cast("asyncio.subprocess.Process", process),
            0.0,
        )

    assert not asyncio.run(run_case()), (
        "a missing status must not be treated as a settled teardown"
    )
    assert process.settled, "the teardown must still await cleanup settlement"
