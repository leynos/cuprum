"""Reclaim reporting contracts for an unstarted supervisor.

The cases pin what the reclaim reports after a startup failure: an unreapable
supervisor stays within one budget, a reaped one reports a missing final
record unless a pre-command failure proves no command existed, and recovered
records survive a deadline or a malformed frame.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import socket

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum import TimeoutExpired
from cuprum._supervisor_protocol import encode_frame
from cuprum._supervisor_reclaim import (
    _reclaim_supervisor,
    _ReclaimContext,
    report_reclaim,
)
from cuprum._supervisor_spawn import spawn_supervised_process
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _SUPERVISOR_PID,
    _ChattyChannelReader,
    _EmptyChannelReader,
    _FailureRecordReader,
    _MalformedThenEndReader,
    _posix_only,
    _ReapedDelegate,
    _spawn_config,
    _StartedThenEndReader,
    _StartedThenStallsReader,
    _UnreapableDelegate,
)

pytestmark = _posix_only


class _ReclaimSupervisorDelegate:
    """A supervisor delegate that has already been reaped."""

    pid = _SUPERVISOR_PID
    stdin = None
    stdout = None
    stderr = None

    def close_output_transports(self) -> None:
        """Accept the failed-startup stdio release."""

    def kill(self) -> None:
        """Accept a forced kill that is never needed."""

    async def wait(self) -> int:
        """Report the supervisor's own status at once."""
        await asyncio.sleep(0)
        return 0


def _frame_started(pid: int) -> bytes:
    """Encode a started record naming *pid*."""
    return encode_frame({"type": "started", "pid": pid})


def _frame_pre_command_failure() -> bytes:
    """Encode a spawn-stage failure, which confirms no command existed."""
    return encode_frame({
        "type": "error",
        "stage": "spawn",
        "errno": errno.ENOENT,
        "message": "no such file or directory",
        "filename": None,
    })


def _patch_supervisor_start(
    monkeypatch: pytest.MonkeyPatch,
    parent: socket.socket,
) -> None:
    """Make the production spawn path use *parent* and a reaped supervisor."""

    async def start(_config: object) -> tuple[object, socket.socket]:
        """Return a delegate whose supervisor has already been reaped."""
        await asyncio.sleep(0)
        return _ReclaimSupervisorDelegate(), parent

    monkeypatch.setattr("cuprum._supervisor_spawn._start_with_deadline", start)


class _OverrunningSupervisor:
    """A supervisor whose graceful wait outlives the shared budget."""

    pid = _SUPERVISOR_PID

    def __init__(self, clock: list[float]) -> None:
        """Share *clock* with the wait that exhausts the deadline."""
        self.clock = clock
        self.killed = False
        self.wait_calls = 0

    def kill(self) -> None:
        """Record the forced kill."""
        self.killed = True

    async def wait(self) -> int:
        """Exhaust the deadline during the graceful wait."""
        self.wait_calls += 1
        if self.wait_calls == 1:
            self.clock[0] += 0.3
            raise TimeoutError
        msg = "the forced wait must not run after the deadline"
        raise AssertionError(msg)


@_posix_only
def test_a_pre_command_failure_reclaims_without_a_missing_record(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A confirmed pre-command failure keeps its error and reports no gap.

    The production spawn path reads the supervisor's failure record, records
    that no command could exist, and reclaims the supervisor. Reporting must
    suppress the missing-record warning because there is no subtree whose
    cleanup could be unproven, and the caller's own ``FileNotFoundError`` must
    reach it unchanged.
    """
    parent, child = socket_pair
    child.sendall(_frame_pre_command_failure())
    child.close()
    _patch_supervisor_start(monkeypatch, parent)

    with (
        caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"),
        pytest.raises(FileNotFoundError),
    ):
        asyncio.run(spawn_supervised_process(_spawn_config()))

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a confirmed pre-command failure must not report missing cleanup; got "
        f"{caplog.messages!r}"
    )


@_posix_only
def test_a_silent_startup_exit_reports_an_unknown_command_pid(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A silent startup exit keeps its error and reports unknown cleanup."""
    parent, child = socket_pair
    child.close()
    _patch_supervisor_start(monkeypatch, parent)

    with (
        caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"),
        pytest.raises(RuntimeError, match="exited before reporting"),
    ):
        asyncio.run(spawn_supervised_process(_spawn_config()))

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"a silent startup exit must report unproven cleanup; got {caplog.messages!r}"
    )
    assert "pid=None" in caplog.text, (
        "no started record was recovered, so the command pid must be unknown; "
        f"got {caplog.messages!r}"
    )


@_posix_only
def test_a_reaped_startup_recovers_the_command_pid_for_its_report(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A record recovered during reclaim names the command in the report.

    The handshake times out before it reads the started record, so the host
    does not know the command existed. The reclaim drains the channel and
    recovers that record; the missing-record report must name the recovered
    command rather than leaving the pid unknown or naming the supervisor.
    """
    parent, child = socket_pair
    _patch_supervisor_start(monkeypatch, parent)

    async def case() -> None:
        """Delay the started record until after the handshake has expired."""

        async def publish() -> None:
            """Send the started record, then close the control channel."""
            await asyncio.sleep(0.15)
            child.sendall(_frame_started(_COMMAND_PID))
            child.close()

        publisher = asyncio.ensure_future(publish())
        config = dc.replace(
            _spawn_config(),
            deadline=time.monotonic() + 0.05,
            configured_timeout=0.05,
        )
        try:
            with pytest.raises(TimeoutExpired):
                await spawn_supervised_process(config)
        finally:
            await asyncio.gather(publisher, return_exceptions=True)

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        asyncio.run(case())

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a recovered command without a final record must be reported; got "
        f"{caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        f"the report must name the recovered command pid; got {caplog.messages!r}"
    )
    assert f"pid={_SUPERVISOR_PID}" not in caplog.text, (
        "the supervisor's own pid must not be reported as the command's; got "
        f"{caplog.messages!r}"
    )


def _reclaim_and_report(
    delegate: asyncio.subprocess.Process,
    *,
    context: _ReclaimContext | None = None,
) -> int | None:
    """Reclaim a supervisor, report the outcome, and return its status."""
    result = asyncio.run(_reclaim_supervisor(delegate, context=context))
    report_reclaim(result)
    return result.status


def test_an_unreapable_supervisor_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that survives SIGKILL leaves a visible warning within budget."""
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.2)

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_reclaim"):
        status = _reclaim_and_report(
            typ.cast(
                "asyncio.subprocess.Process",
                _UnreapableDelegate(),
            )
        )
    elapsed = time.monotonic() - started

    assert status is None, "an unreapable supervisor has no status"
    assert "cuprum.supervised_reclaim_failed" in caplog.text, (
        f"the unreapable supervisor must be reported; got {caplog.messages!r}"
    )
    # The graceful and forced waits share the one reclaim budget, so an
    # unreapable supervisor cannot spend twice it before the reclaim returns.
    assert elapsed < 0.4, (
        "the reclaim must stay within its shared budget; "
        f"took {elapsed:.3f}s for a 0.2s budget"
    )


def test_a_late_graceful_wait_leaves_no_fresh_forced_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A graceful wait that exhausts the shared deadline skips the forced wait."""
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.2)
    clock = [100.0]
    monkeypatch.setattr("cuprum._supervisor_reclaim._monotonic", lambda: clock[0])
    delegate = _OverrunningSupervisor(clock)

    result = asyncio.run(
        _reclaim_supervisor(
            typ.cast("asyncio.subprocess.Process", delegate),
        )
    )

    assert result.status is None, (
        f"an expired reclaim must have no status; got {result.status!r}"
    )
    assert delegate.killed, "the expired graceful wait must send the forced kill"
    assert delegate.wait_calls == 1, (
        "the forced wait must not receive a fresh half-budget after the deadline; "
        f"the supervisor was waited for {delegate.wait_calls} times"
    )


def test_a_reaped_supervisor_without_a_final_record_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor killed before its final record still reports its cleanup.

    The reclaim used to report only when a final record arrived, so a
    supervisor stopped before publishing one left cleanup unproven with no
    diagnostic at all — the case a startup cancellation actually produces. The
    report must name the command the supervisor admitted starting, not the
    supervisor's own pid.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _StartedThenEndReader()),
            ),
        )

    assert status == 0, (
        f"the reaped supervisor's own status must be reported; got {status!r}"
    )
    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"a missing final record must be reported; got {caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        "the report must name the command's pid, not the supervisor's; got "
        f"{caplog.messages!r}"
    )
    assert f"pid={_SUPERVISOR_PID}" not in caplog.text, (
        "the supervisor's own pid must never be reported as the command's; "
        f"got {caplog.messages!r}"
    )


def test_a_recovered_started_record_reports_a_hung_up_handshake(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A timed-out handshake still reports the command the reclaim recovers.

    ``command_existed`` records only what the *host* read, and a handshake
    that times out or is cancelled never reads the started record — so the
    flag stays false for a supervisor that had already created the command.
    Suppressing the report on that flag alone therefore hid unproven cleanup
    for exactly the case the reclaim exists to cover. A recovered command
    identifier proves the command existed, so the missing final record must be
    reported.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _StartedThenEndReader()),
                command_existed=False,
            ),
        )

    assert status == 0, (
        f"the reaped supervisor's own status must be reported; got {status!r}"
    )
    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a command recovered without a final record is unproven cleanup even "
        f"when the host's handshake never returned; got {caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        f"the report must name the recovered command; got {caplog.messages!r}"
    )


def test_a_pre_command_failure_record_reports_no_missing_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drained pre-command failure confirms no subtree existed.

    The failure record is the evidence that distinguishes this from a silent
    supervisor death: it names a stage the supervisor reaches before creating
    the command, so there is no cleanup whose outcome could be unproven.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _FailureRecordReader("spawn")),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a supervisor that reported a pre-command failure must not report a "
        f"missing record; got {caplog.messages!r}"
    )


def test_a_handshake_confirmed_pre_command_failure_reports_no_missing_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The handshake's own failure confirmation also suppresses the report."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _EmptyChannelReader()),
                command_existed=False,
                pre_command_failure=True,
            ),
        )

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a handshake-confirmed pre-command failure must not report a missing "
        f"record; got {caplog.messages!r}"
    )


def test_a_silent_startup_exit_reports_unknown_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that dies silently may have created a command first.

    With neither a started record nor a failure record, the supervisor could
    have been killed between creating the command and announcing it. The
    cleanup is therefore unproven and must be reported, not suppressed.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _EmptyChannelReader()),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a silent startup exit leaves cleanup unproven and must be reported; "
        f"got {caplog.messages!r}"
    )


def test_a_drained_supervision_failure_still_reports_unknown_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A post-command failure stage is not a pre-command confirmation."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast(
                    "_AsyncFrameReader",
                    _FailureRecordReader("supervision"),
                ),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a supervision-stage failure does not prove no command existed; got "
        f"{caplog.messages!r}"
    )


def test_a_malformed_record_does_not_escape_the_reclaim(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An undecodable frame is a channel failure, not the reclaim's error.

    The reclaim is already unwinding past the startup error that stopped the
    host from using the supervisor. A protocol error escaping the record drain
    would replace that error, so the decode has to fail the same way a read
    failure does — reported as missing cleanup, never raised.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _MalformedThenEndReader()),
            ),
        )

    assert status == 0, f"the reaped supervisor's status must survive; got {status!r}"
    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"a malformed frame must still report unproven cleanup; got {caplog.messages!r}"
    )


def test_records_recovered_before_the_deadline_still_report_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drain cancelled at the deadline keeps the records it already read.

    The channel publishes a started record and then stalls without ending, so
    the shared deadline expires mid-drain. The started record is the only
    evidence a command existed; discarding it on timeout would suppress the
    missing-final report for a supervisor that really did create one.
    """
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.3)

    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast(
                    "_AsyncFrameReader",
                    _StartedThenStallsReader(),
                ),
                command_existed=False,
            ),
        )

    assert status == 0, f"the reaped supervisor's status must survive; got {status!r}"
    assert "cuprum.supervised_record_missing" in caplog.text, (
        "the started record recovered before the deadline must still report the "
        f"missing final record; got {caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        f"the report must name the recovered command; got {caplog.messages!r}"
    )


def test_a_never_ending_channel_cannot_extend_the_reclaim_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reap and the record reads share one deadline, not one each.

    The reader yields a record on every read and never ends. A drain that
    re-armed its read timeout per record would run for as long as it was
    allowed to, so the reclaim must return once its one shared budget has
    elapsed, keeping the reaped status and whatever it had already read.
    """
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.3)

    started = time.monotonic()
    status = _reclaim_and_report(
        typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
        context=_ReclaimContext(
            reader=typ.cast("_AsyncFrameReader", _ChattyChannelReader()),
        ),
    )
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, (
        "an open channel must not extend the reclaim past its shared budget; "
        f"took {elapsed:.3f}s"
    )
    assert status == 0, (
        "the reaped supervisor's own status must survive an unread channel; "
        f"got {status!r}"
    )


def test_a_reclaim_result_reports_without_a_reporting_double() -> None:
    """The reclaim returns what it found, so the result is assertable alone.

    Reporting used to be welded into the reclaim, so a test could only observe
    it through a logging or event double. The result is now the queryable
    answer: a reaped supervisor, the records its channel yielded, and no
    reclamation failure.
    """
    result = asyncio.run(
        _reclaim_supervisor(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _StartedThenEndReader()),
            ),
        )
    )

    assert result.status == 0, (
        f"the reaped supervisor's status must be reported; got {result.status!r}"
    )
    assert result.records.command_pid == _COMMAND_PID, (
        "the result must carry the command the supervisor admitted starting; "
        f"got {result.records.command_pid!r}"
    )
    assert result.records.final is None, (
        "this channel published no final record, so the result must not invent one"
    )


def test_an_unreapable_reclaim_result_reports_no_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supervisor that could not be reaped is a result, not an exception."""
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.01)
    result = asyncio.run(
        _reclaim_supervisor(
            typ.cast(
                "asyncio.subprocess.Process",
                _UnreapableDelegate(),
            )
        )
    )

    assert result.status is None, (
        f"an unreapable supervisor has no status; got {result.status!r}"
    )
