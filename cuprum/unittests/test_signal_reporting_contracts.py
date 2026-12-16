"""Signal-delivery contracts for the teardown target.

A signal's two failure modes reach the caller as the same ``False``, so only
the record tells a teardown that found nothing to do apart from one that
failed. These cases pin that distinction at the one function that observes it,
on both the direct-child and the owned-group route.
"""

from __future__ import annotations

import logging
import signal
import typing as typ

from cuprum._signal_reporting import signal_target_or_report
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import asyncio

    import pytest

pytestmark = _posix_only


class _RecordingProcess:
    """A process double recording which delivery method was called."""

    pid = 4_200_001

    def __init__(self, error: BaseException | None = None) -> None:
        """Optionally fail every delivery with *error*."""
        self.error = error
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        """Record the graceful request."""
        if self.error is not None:
            raise self.error
        self.terminated = True

    def kill(self) -> None:
        """Record the forced request."""
        if self.error is not None:
            raise self.error
        self.killed = True


def _deliver(
    process: _RecordingProcess,
    *,
    signal_number: int,
    owns_group: bool = False,
) -> bool:
    """Deliver *signal_number* to *process* through the reporting wrapper."""
    return signal_target_or_report(
        typ.cast("asyncio.subprocess.Process", process),
        observation=None,
        owns_group=owns_group,
        group_signal=signal_number,
    )


def test_a_delivered_signal_reports_true() -> None:
    """A delivery that returned without raising is reported as delivered."""
    process = _RecordingProcess()

    assert _deliver(process, signal_number=signal.SIGTERM), (
        "a delivered SIGTERM must report success"
    )
    assert process.terminated, "SIGTERM must use terminate() on the direct route"
    assert not process.killed, "SIGTERM must not use the forced method"


def test_sigkill_uses_the_forced_method() -> None:
    """The forced signal follows from the signal number, not a second flag."""
    process = _RecordingProcess()

    assert _deliver(process, signal_number=signal.SIGKILL), (
        "a delivered SIGKILL must report success"
    )
    assert process.killed, "SIGKILL must use kill() on the direct route"
    assert not process.terminated, "SIGKILL must not use the graceful method"


def test_an_absent_target_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    """A target that vanished before the signal is tolerated without a record."""
    process = _RecordingProcess(ProcessLookupError())

    with caplog.at_level(logging.WARNING):
        delivered = _deliver(process, signal_number=signal.SIGTERM)

    assert not delivered, "an absent target must report that nothing was delivered"
    assert "cuprum.teardown_signal_failed" not in caplog.text, (
        "an absent target is the tolerated race, so it must emit no record; "
        f"got {caplog.messages!r}"
    )


def test_a_refused_signal_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A wider OSError is a real failure, so it is reported and refused."""
    process = _RecordingProcess(PermissionError(1, "not permitted"))

    with caplog.at_level(logging.WARNING):
        delivered = _deliver(process, signal_number=signal.SIGTERM)

    assert not delivered, "a refused signal must report that nothing was delivered"
    assert "cuprum.teardown_signal_failed" in caplog.text, (
        f"a refused signal must be recorded; got {caplog.messages!r}"
    )
