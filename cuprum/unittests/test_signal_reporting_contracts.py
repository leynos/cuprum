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

from cuprum._signal_reporting import SignalDelivery, signal_or_publish_refusal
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
) -> SignalDelivery:
    """Deliver *signal_number* to *process* through the reporting wrapper."""
    return signal_or_publish_refusal(
        typ.cast("asyncio.subprocess.Process", process),
        observation=None,
        owns_group=owns_group,
        group_signal=signal_number,
    )


def test_a_delivered_signal_reports_true() -> None:
    """A delivery that returned without raising is reported as delivered."""
    process = _RecordingProcess()

    assert (
        _deliver(process, signal_number=signal.SIGTERM) is SignalDelivery.DELIVERED
    ), "a delivered SIGTERM must report success"
    assert process.terminated, "SIGTERM must use terminate() on the direct route"
    assert not process.killed, "SIGTERM must not use the forced method"


def test_sigkill_uses_the_forced_method() -> None:
    """The forced signal follows from the signal number, not a second flag."""
    process = _RecordingProcess()

    assert (
        _deliver(process, signal_number=signal.SIGKILL) is SignalDelivery.DELIVERED
    ), "a delivered SIGKILL must report success"
    assert process.killed, "SIGKILL must use kill() on the direct route"
    assert not process.terminated, "SIGKILL must not use the graceful method"


def test_an_absent_target_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    """A target that vanished before the signal is tolerated without a record."""
    process = _RecordingProcess(ProcessLookupError())

    with caplog.at_level(logging.WARNING):
        delivered = _deliver(process, signal_number=signal.SIGTERM)

    assert delivered is SignalDelivery.TARGET_GONE, (
        "an absent target must be reported as gone, not refused"
    )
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

    assert delivered is SignalDelivery.REFUSED, (
        "a refused signal must report refusal rather than an absent target"
    )
    assert "cuprum.teardown_signal_failed" in caplog.text, (
        f"a refused signal must be recorded; got {caplog.messages!r}"
    )


def test_a_group_signal_names_the_child_own_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owned-group route signals the child's pid as a group, not the child.

    ``os.killpg`` is patched rather than allowed to run: the double's pid is a
    fake, but the real call would still address whatever process group that
    number names on the host.
    """
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "cuprum._signal_reporting.os.killpg",
        lambda pid, number: calls.append((pid, number)),
    )
    process = _RecordingProcess()

    assert (
        _deliver(process, signal_number=signal.SIGKILL, owns_group=True)
        is SignalDelivery.DELIVERED
    ), "a delivered group signal must report success"
    assert calls == [(process.pid, signal.SIGKILL)], (
        f"the group route must signal the child's group; got {calls!r}"
    )
    assert not process.killed, "the group route must not signal the direct child"
    assert not process.terminated, "the group route must not terminate the child"


def test_a_group_signal_to_a_vanished_group_is_silent(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A group that vanished before the signal is the tolerated race."""

    def absent(_pid: int, _number: int) -> None:
        """Fail the way a group whose last member exited does."""
        raise ProcessLookupError

    monkeypatch.setattr("cuprum._signal_reporting.os.killpg", absent)

    with caplog.at_level(logging.WARNING):
        delivered = _deliver(
            _RecordingProcess(),
            signal_number=signal.SIGKILL,
            owns_group=True,
        )

    assert delivered is SignalDelivery.TARGET_GONE, (
        "an absent group must be reported as gone"
    )
    assert "cuprum.teardown_signal_failed" not in caplog.text, (
        "an absent group is the tolerated race, so it must emit no record; "
        f"got {caplog.messages!r}"
    )


def test_a_refused_group_signal_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A permission failure from the group route is a real, reported failure."""

    def refused(_pid: int, _number: int) -> None:
        """Fail the way a group owned by another user does."""
        raise PermissionError(1, "not permitted")

    monkeypatch.setattr("cuprum._signal_reporting.os.killpg", refused)

    with caplog.at_level(logging.WARNING):
        delivered = _deliver(
            _RecordingProcess(),
            signal_number=signal.SIGKILL,
            owns_group=True,
        )

    assert delivered is SignalDelivery.REFUSED, (
        "a refused group signal must report refusal"
    )
    assert "cuprum.teardown_signal_failed" in caplog.text, (
        f"a refused group signal must be recorded; got {caplog.messages!r}"
    )
