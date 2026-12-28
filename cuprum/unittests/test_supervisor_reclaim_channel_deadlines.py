"""Reclaim channel-drain deadlines and result contracts."""

from __future__ import annotations

import asyncio
import logging
import time
import typing as typ

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum._supervisor_reclaim import _reclaim_supervisor, _ReclaimContext
from cuprum.unittests._supervisor_reclaim_report_support import (
    _reclaim_and_report,
)
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _SUPERVISOR_PID,
    _ChattyChannelReader,
    _MalformedThenEndReader,
    _posix_only,
    _ReapedDelegate,
    _StartedThenEndReader,
    _StartedThenStallsReader,
    _UnreapableDelegate,
)

pytestmark = _posix_only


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
    delegate = _OverrunningSupervisor(clock)

    result = asyncio.run(
        _reclaim_supervisor(
            typ.cast("asyncio.subprocess.Process", delegate), clock=lambda: clock[0]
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
            clock=time.monotonic,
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
            ),
            clock=time.monotonic,
        )
    )

    assert result.status is None, (
        f"an unreapable supervisor has no status; got {result.status!r}"
    )
