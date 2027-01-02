"""Pure cleanup reporting and independent delivery adapter contracts."""

from __future__ import annotations

import asyncio
import logging
import socket
import typing as typ

import pytest

from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    deliver_supervised_reports,
    report_supervised_cleanup,
)
from cuprum._supervisor_reclaim import _reclaim_and_report, _ReclaimContext


@pytest.mark.parametrize("event_only", [False, True])
def test_reporting_value_delivers_to_only_the_selected_adapter(
    event_only: bool,
) -> None:
    """Classification is pure and adapters receive only explicitly selected effects."""
    report = SupervisedCleanupReport.reclaim_failed(1234)
    value = report_supervised_cleanup(report)
    events: list[object] = []
    warnings: list[object] = []
    assert value.outcomes == (report,), "classification must retain the outcome"
    deliver_supervised_reports(
        None,
        value,
        publish=(lambda observation, outcome: events.append(outcome))
        if event_only
        else None,
        warn=None if event_only else warnings.append,
    )
    assert events == ([report] if event_only else []), (
        "event selection must be independent"
    )
    assert warnings == ([] if event_only else [value]), (
        "warning selection must be independent"
    )


class _SettledReclaim:
    """A reaped supervisor with no terminal control record."""

    pid = 1234

    async def wait(self) -> int:
        """Report an already settled supervisor."""
        return 0

    async def next_message(self) -> None:
        """End the channel before a terminal record."""


class _BrokenWarning(logging.Handler):
    """An application handler whose rendering raises."""

    def __init__(self, failure: type[BaseException]) -> None:
        """Select the warning-handler failure."""
        super().__init__()
        self.failure = failure
        self.called = False

    def emit(self, record: logging.LogRecord) -> None:
        """Raise during actual logging delivery."""
        self.called = True
        message = "broken warning handler"
        raise self.failure(message)


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("primary", [OSError, asyncio.CancelledError])
def test_reclaim_warning_preserves_startup_failure(
    failure: type[BaseException],
    primary: type[BaseException],
) -> None:
    """Actual missing-record warnings cannot replace a startup error or cancellation."""
    original = primary("startup failure")
    logger = logging.getLogger("cuprum._group_teardown")
    handler = _BrokenWarning(failure)
    parent, child = socket.socketpair()

    async def run_case() -> None:
        """Unwind the original failure through actual reclaim reporting."""
        try:
            raise original
        finally:
            await _reclaim_and_report(
                typ.cast("asyncio.subprocess.Process", _SettledReclaim()),
                parent,
                context=_ReclaimContext(reader=typ.cast("typ.Any", _SettledReclaim())),
                clock=asyncio.get_running_loop().time,
            )

    logger.addHandler(handler)
    try:
        with pytest.raises(primary, match="startup failure") as caught:
            asyncio.run(run_case())
        assert handler.called, "the startup warning must reach the broken handler"
        assert caught.value is original, (
            "reclaim reporting must preserve failure identity"
        )
    finally:
        logger.removeHandler(handler)
        handler.close()
        parent.close()
        child.close()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize(
    "source", ["cuprum._supervisor_process", "cuprum._group_teardown"]
)
def test_failed_terminal_record_preserves_known_exit(
    source: str, failure: type[BaseException]
) -> None:
    """A broken warning cannot interrupt reaping after a valid exit record."""
    import time

    from cuprum._supervisor_process import _SupervisedProcess
    from cuprum._supervisor_record import _SupervisorRecord
    from cuprum.unittests._supervisor_review_support import (
        _COMMAND_PID,
        _SettledDelegate,
        _SplitReader,
    )

    class FailedTerminalReader(_SplitReader):
        """Replace only the final message with a supervisor failure."""

        async def next_message(self) -> dict[str, object]:
            """Return the known command status before reporting failure."""
            if not self.reads:
                return await super().next_message()
            return {"type": "error", "stage": "cleanup", "errno": 5, "message": "lost"}

    class Delegate(_SettledDelegate):
        """Record whether the supervisor itself was reaped."""

        waited = False

        async def wait(self) -> int:
            """Reap the failed supervisor."""
            self.waited = True
            return 1

    logger = logging.getLogger(source)
    handler = _BrokenWarning(failure)
    delegate = Delegate()
    parent, child = socket.socketpair()
    with parent, child:
        process = _SupervisedProcess(
            typ.cast("asyncio.subprocess.Process", delegate),
            parent,
            _SupervisorRecord(
                pid=_COMMAND_PID,
                reader=typ.cast("typ.Any", FailedTerminalReader()),
                clock=time.monotonic,
            ),
        )
        logger.addHandler(handler)
        try:
            status = asyncio.run(process.wait())
        finally:
            logger.removeHandler(handler)
            handler.close()
        assert handler.called, f"the failing handler on {source} must run"
        assert status == 3, f"the command exit must survive reporting, got {status}"
        assert delegate.waited, "the failed supervisor must still be reaped"
        assert process.cleanup_incomplete, "the missing final record must be visible"
        assert parent.fileno() == -1, "settlement must close the control socket"
