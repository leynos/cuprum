"""Post-exit cleanup-outcome contracts.

The cases pin when the exit wait publishes its status, when survivors
or a missing final record mark cleanup incomplete, and when an
allowance expiry keeps the command's result.
"""

from __future__ import annotations

import asyncio
import time
import types
import typing as typ

import pytest

from cuprum._subprocess_stream_wait import _apply_drain_transition
from cuprum._supervisor_record import _SupervisorRecord

if typ.TYPE_CHECKING:
    import socket

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum._process_exit import _await_process_exit
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_deadline import (
    _drain_bound,
    _DrainState,
)
from cuprum._supervisor_process import (
    _SupervisedProcess,
)
from cuprum._supervisor_teardown import settle_cleanup, supervised_view
from cuprum.unittests._stream_contract_support import (
    _empty_tasks,
)
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _HeldFinalReader,
    _IncompleteReader,
    _NoFinalReader,
    _posix_only,
    _SettledDelegate,
    _SplitReader,
)


def test_explicit_exit_publication_precedes_cleanup_settlement(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The exit record settles the command before the final record arrives."""
    parent, _child = socket_pair

    async def run_case() -> tuple[int, _SupervisedProcess]:
        """Hold the final record until the exit has been published."""
        release = asyncio.Event()
        process = _SupervisedProcess(
            typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
            parent,
            _SupervisorRecord(
                pid=_COMMAND_PID,
                reader=typ.cast("_AsyncFrameReader", _HeldFinalReader(release)),
                clock=time.monotonic,
            ),
        )
        # Observe the exit wait as a retained task under a bound rather than
        # awaiting it directly. If this ever regressed to waiting for cleanup,
        # the await would park on the final record that *this* case is holding
        # and the test would hang instead of failing; `asyncio.wait` reports
        # that as a local assertion without waiting for the parked task.
        exit_wait = asyncio.ensure_future(_await_process_exit(process))
        try:
            done, _ = await asyncio.wait({exit_wait}, timeout=5.0)
            assert exit_wait in done, (
                "the exit must be published before the held final record "
                "settles, so waiting for it must not block on cleanup"
            )
            assert not process.cleanup_incomplete, (
                "the exit must publish before the held final record settles"
            )
            assert process.cleanup_task is None, (
                "reading the exit record must not start cleanup settlement"
            )
            exit_code = exit_wait.result()
        finally:
            release.set()
            await asyncio.gather(exit_wait, return_exceptions=True)
        await settle_cleanup(process, clock=time.monotonic)
        assert process.cleanup_task is not None, (
            "requesting settlement must start the cleanup task"
        )
        return exit_code, process

    exit_code, process = asyncio.run(run_case())
    assert exit_code == 3, "the exit record must publish first"
    assert process.cleanup_incomplete, "cleanup diagnostics must follow the final"
    assert process.cleanup_escalated, "the final record's escalation must survive"


pytestmark = _posix_only


def test_reading_the_exit_does_not_start_cleanup_until_settlement(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A caller that needs only the exit code leaves the supervisor unreaped."""
    parent, _child = socket_pair

    async def run_case() -> _SupervisedProcess:
        """Read the exit, prove no cleanup task exists, then settle."""
        process = _SupervisedProcess(
            typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
            parent,
            _SupervisorRecord(
                pid=_COMMAND_PID,
                reader=typ.cast("_AsyncFrameReader", _SplitReader()),
                clock=time.monotonic,
            ),
        )
        exit_code = await _await_process_exit(process)
        assert exit_code == 3, "the exit record must publish the command's status"
        assert process.cleanup_task is None, (
            "an exit read must not start cleanup settlement"
        )
        assert not process.cleanup_incomplete, (
            "the query path must not record cleanup diagnostics"
        )
        await settle_cleanup(process, clock=time.monotonic)
        return process

    process = asyncio.run(run_case())
    assert process.cleanup_task is not None, (
        "settlement must start the cleanup task on request"
    )
    assert process.cleanup_incomplete, (
        "the final record's survivors must be reported once settlement runs"
    )
    assert process.cleanup_escalated, (
        "the final record's escalation must survive settlement"
    )


def test_a_raising_report_still_records_unproven_cleanup(
    socket_pair: tuple[socket.socket, socket.socket],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A logging handler that raises cannot leave cleanup looking proven.

    ``report_supervised_final`` logs the outcome without a guard, deliberately:
    a handler failure is the application's to see. But the wrapper's own
    bookkeeping is what the stream drain reads to decide whether a survivor may
    still hold a pipe, so it must already be recorded when that log raises.
    Recording it afterwards would let the exception escape with cleanup
    unproven and the wrapper still claiming it was complete.
    """
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _NoFinalReader()),
            clock=time.monotonic,
        ),
    )
    boom = RuntimeError("logging handler failed")

    def raising_report(*_args: object, **_kwargs: object) -> None:
        """Fail the way a broken logging handler does."""
        raise boom

    monkeypatch.setattr(
        "cuprum._supervisor_record.report_supervised_final",
        raising_report,
    )

    with pytest.raises(RuntimeError, match="logging handler failed"):
        asyncio.run(process.wait())

    assert process.cleanup_incomplete, (
        "the missing final record must be recorded before the report runs, so "
        "a raising handler cannot leave cleanup looking proven"
    )


def test_a_final_with_survivors_marks_cleanup_incomplete(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """Incomplete cleanup is visible to the stream-drain bound."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _IncompleteReader()),
            clock=time.monotonic,
        ),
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
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _NoFinalReader()),
            clock=time.monotonic,
        ),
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
    decision = _drain_bound(
        typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                on_line=None,
                line_activity=None,
                timeout=None,
                started_at=0.0,
                observation=types.SimpleNamespace(monotonic_clock=lambda: 5.0),
            ),
        ),
        _empty_tasks(),
        state,
    )
    remaining, bounded = decision.bound, decision.preserve
    _apply_drain_transition(state, decision)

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
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", _SplitReader()),
            clock=time.monotonic,
        ),
    )

    async def run_case() -> None:
        """Settle a cleanup task that never ends, under a tiny allowance."""
        process._record.cleanup_task = asyncio.ensure_future(asyncio.sleep(3600))
        process._record.cleanup_allowance = 0.01
        await settle_cleanup(process, clock=time.monotonic)

    monkeypatch.setattr(
        "cuprum._supervisor_teardown._FORCED_EXIT_WAIT_S",
        0.01,
    )
    asyncio.run(run_case())

    assert process.cleanup_incomplete, (
        "forced settlement must mark the cleanup unproven for the drain"
    )


def test_the_wrapper_is_recognized_as_a_supervised_view(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The narrowing boundary accepts the wrapper and refuses a plain process.

    ``settle_cleanup`` and ``terminate_supervised_process`` take a
    ``_SupervisedView``, and ``supervised_view`` is the one place a general
    process is narrowed to it. Both answers matter: the roster the library
    starts includes processes that are not supervised, and those must be left
    to their own policy rather than settled here.
    """
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        _SupervisorRecord(
            pid=_COMMAND_PID,
            reader=typ.cast("_AsyncFrameReader", None),
            clock=time.monotonic,
        ),
    )

    assert supervised_view(process) is process, (
        "the wrapper must narrow to its own supervised view"
    )
    assert supervised_view(typ.cast("asyncio.subprocess.Process", object())) is None, (
        "a process without the cleanup record must not narrow to a view"
    )
