"""Descriptor-ownership and teardown contracts.

The cases pin the teardown decisions for an unreapable supervisor, an
attachment failure, a refused signal, and relocation failures that
must release every descriptor they acquired.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import signal
import socket
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum import _supervisor_signals
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_process import (
    _SupervisedProcess,
)
from cuprum._supervisor_protocol import _FrameDecoder
from cuprum._supervisor_reclaim import _ReclaimContext, report_reclaim
from cuprum._supervisor_spawn import (
    _reclaim_supervisor,
    _start_supervisor,
    _SupervisedSpawnConfig,
)
from cuprum._wait4_spawn import _request_cleanup, _settle_raw_supervisor
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _SUPERVISOR_PID,
    _AsyncioDelegate,
    _ChattyChannelReader,
    _EmptyChannelReader,
    _FailureRecordReader,
    _linux_only,
    _MalformedThenEndReader,
    _posix_only,
    _ReapedDelegate,
    _StartedThenEndReader,
    _StartedThenStallsReader,
    _UnreapableDelegate,
)


class _SettlingRawDelegate:
    """A raw wait4 supervisor double that settles on its own or on a kill."""

    returncode: int | None = None

    def __init__(self, *, settle_after_kill: bool = False) -> None:
        """Choose whether a kill is what lets this supervisor exit.

        Without that, the supervisor settles on its own at the first wait,
        which is the cooperative case the allowance exists to bound.
        """
        self._settle_after_kill = settle_after_kill
        if not settle_after_kill:
            self.returncode = 0
        self.waits = 0
        self.killed = False

    def kill(self) -> None:
        """Record the kill and, if configured, let the next wait return."""
        self.killed = True
        if self._settle_after_kill:
            self.returncode = -9

    async def wait(self) -> int:
        """Report the status once the supervisor has settled, else park."""
        self.waits += 1
        if self.returncode is not None:
            return self.returncode
        await asyncio.sleep(3600)
        msg = "the wait must be cancelled by its caller"
        raise AssertionError(msg)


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
    """A supervisor that survives SIGKILL leaves a visible warning."""
    monkeypatch.setattr("cuprum._supervisor_reclaim._RECLAIM_TIMEOUT_S", 0.01)

    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_reclaim"):
        status = _reclaim_and_report(
            typ.cast(
                "asyncio.subprocess.Process",
                _UnreapableDelegate(),
            )
        )

    assert status is None, "an unreapable supervisor has no status"
    assert "cuprum.supervised_reclaim_failed" in caplog.text, (
        f"the unreapable supervisor must be reported; got {caplog.messages!r}"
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


def test_a_reaped_raw_supervisor_is_awaited_without_a_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supervisor that settles on its own is awaited and left alone."""
    monkeypatch.setattr(
        "cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S",
        0.5,
    )
    delegate = _SettlingRawDelegate()

    asyncio.run(
        _settle_raw_supervisor(typ.cast("asyncio.subprocess.Process", delegate))
    )

    assert delegate.waits == 1, (
        f"the supervisor must be awaited once; got {delegate.waits}"
    )
    assert not delegate.killed, "a supervisor that settled must not be killed"


def test_a_stalled_raw_supervisor_is_killed_and_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supervisor still running at the allowance is killed, then awaited.

    The attachment-failure route reaches this with the raw wait4 child, which
    the shared supervised teardown cannot settle: it looks for the wrapper that
    only a completed handshake builds, finds none, and reports a delivered stop
    without waiting. Without this path the host would return the attachment
    error with the supervisor still running and never reaped.
    """
    monkeypatch.setattr(
        "cuprum._wait4_spawn._SUPERVISED_CLEANUP_ALLOWANCE_S",
        0.05,
    )
    monkeypatch.setattr("cuprum._wait4_spawn._FORCED_EXIT_WAIT_S", 0.05)
    delegate = _SettlingRawDelegate(settle_after_kill=True)

    asyncio.run(
        _settle_raw_supervisor(typ.cast("asyncio.subprocess.Process", delegate))
    )

    assert delegate.killed, "a supervisor still running at the allowance must be killed"
    assert delegate.waits >= 2, (
        "the killed supervisor must be awaited again so it is reaped; got "
        f"{delegate.waits} waits"
    )
    assert delegate.returncode is not None, (
        "the killed supervisor must be reaped, not left a zombie"
    )


pytestmark = _posix_only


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
    # Create the loop before recording socketpairs. asyncio's selector loop
    # makes its own wake-up pair when the loop runs, and recording that pair
    # first would let the assertion below pass on the loop's socket rather than
    # the supervisor's control socket.
    loop = asyncio.new_event_loop()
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
    try:
        with pytest.raises(OSError, match="too many open files"):
            loop.run_until_complete(_start_supervisor(config))
    finally:
        loop.close()

    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(raw)
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(calls[1])
    assert len(sockets) >= 2, (
        f"the supervisor must create a control pair; got {len(sockets)} sockets"
    )
    parent, child = sockets[0], sockets[1]
    assert parent.fileno() == -1, (
        "the parent control socket must be closed on a failed startup"
    )
    assert child.fileno() == -1, (
        "the child control socket must be closed or detached on a failed startup"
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


def test_failed_write_end_relocation_closes_the_relocated_read_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed write-end relocation must not leak the relocated read end."""
    seen: list[int] = []
    relocated: list[int] = []

    def relocate_then_fail(fd: int) -> int:
        """Relocate the read end, then refuse the write end."""
        seen.append(fd)
        if relocated:
            os.close(fd)
            raise OSError(errno.EMFILE, "too many open files")
        new_fd = os.dup(fd)
        os.close(fd)
        relocated.append(new_fd)
        return new_fd

    monkeypatch.setattr(_supervisor_signals, "above_standard", relocate_then_fail)

    try:
        with pytest.raises(OSError, match="too many open files"):
            _supervisor_signals.install_signal_handlers({"terminate": False})
        assert relocated, "the read end must relocate before the write end fails"
        for fd in (seen[0], relocated[0], seen[1]):
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)
    finally:
        for fd in (*seen, *relocated):
            with contextlib.suppress(OSError):
                os.close(fd)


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
