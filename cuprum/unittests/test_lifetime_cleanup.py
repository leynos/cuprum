"""Guard-rail tests for the external watchdog used by the lifetime tests.

The watchdog's whole job is to make a wedged recipe fail safely. These cases
pin the ways it could instead become dangerous or miss the child it exists to
kill: signalling a non-positive PID, which addresses every process or the
caller's process group; signalling a recycled numeric PID after the recorded
process was reaped; and missing a PID registered after the expiry snapshot.
They also confirm that a live child recorded before or after expiry is still
stopped through the identity-safe handle.
"""

from __future__ import annotations

import contextlib
import errno
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv starts a controlled sleeper.
import sys
import threading
import typing as typ

import pytest

from tests.helpers import lifetime_cleanup
from tests.helpers.lifetime_cleanup import (
    ExternalCleanupUnavailableError,
    ExternalWatchdog,
    pidfds_available,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

pytestmark = pytest.mark.skipif(
    not pidfds_available(),
    reason="ExternalWatchdog requires identity-safe pidfds",
)


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    """Start a child that sleeps until a signal stops it."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


_FORKING_SCRIPT = (
    "import os, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    os._exit(0)\n"
    "print(pid, flush=True)\n"
    "time.sleep(60)\n"
)


@contextlib.contextmanager
def _zombie_descendant() -> cabc.Generator[
    tuple[subprocess.Popen[bytes], int], None, None
]:
    """Run a child that forks a descendant which exits unreaped."""
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv runs a literal script.
        [sys.executable, "-c", _FORKING_SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        assert child.stdout is not None, "the forking child must expose its pipe"
        descendant = int(child.stdout.readline())
        child.stdout.close()
        try:
            yield child, descendant
        finally:
            if child.poll() is None:
                child.kill()


def _stop_and_reap(child: subprocess.Popen[bytes]) -> None:
    """Kill *child* if it still runs, then collect it."""
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def _wait_for_kill(child: subprocess.Popen[bytes]) -> None:
    """Block until the watchdog kills *child*, but not forever."""
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=10)


def _record_pidfd_sends(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[int],
) -> None:
    """Record every pidfd signal while still delivering it."""
    real_send = signal.pidfd_send_signal

    def record_send(pidfd: int, sig: int) -> None:
        """Record the send and deliver it through the real call."""
        sent.append(pidfd)
        real_send(pidfd, sig)

    monkeypatch.setattr(signal, "pidfd_send_signal", record_send)


def _record_numeric_kills(
    monkeypatch: pytest.MonkeyPatch,
    killed: list[int],
) -> None:
    """Record any numeric kill, which must never happen without a pidfd."""
    monkeypatch.setattr(
        lifetime_cleanup.os,
        "kill",
        lambda pid, _sig: killed.append(pid),
    )


def _expire_and_wait(guard: ExternalWatchdog, child: subprocess.Popen[bytes]) -> bool:
    """Record a live child, wait for the expiry, and observe its exit."""
    guard.record(child.pid)
    _wait_for_kill(child)
    return child.poll() is not None


def _record_only(guard: ExternalWatchdog, child: subprocess.Popen[bytes]) -> bool:
    """Record a live child and leave the context to judge it."""
    guard.record(child.pid)
    return child.poll() is not None


def _record_after_expiry(
    guard: ExternalWatchdog,
    child: subprocess.Popen[bytes],
) -> bool:
    """Wait for the expiry snapshot, record a live child, and observe its exit."""
    assert guard._snapshot_done.wait(timeout=5.0), (
        "the expiry snapshot must finish before the late record"
    )
    guard.record(child.pid)
    _wait_for_kill(child)
    return child.poll() is not None


def _expire_without_a_pidfd(guard: ExternalWatchdog) -> None:
    """Record a PID and wait for the expiry to refuse to signal it."""
    guard.record(4321)
    assert guard._snapshot_done.wait(timeout=5.0), (
        "the expiry must signal before the refusal is asserted"
    )


def _record_4321(guard: ExternalWatchdog) -> None:
    """Record a PID with no retained identity-safe handle."""
    guard.record(4321)


class _PidfdCase(typ.NamedTuple):
    """One ordering in which cleanup must stop a live recorded child."""

    context: str
    seconds: float
    expected_error: str
    expect_stopped_before_exit: bool
    hold: cabc.Callable[[ExternalWatchdog, subprocess.Popen[bytes]], bool]


_PIDFD_CASES = (
    _PidfdCase(
        context="pidfd expiry",
        seconds=0.1,
        expected_error="external watchdog expired",
        expect_stopped_before_exit=True,
        hold=_expire_and_wait,
    ),
    _PidfdCase(
        context="pidfd survivor",
        seconds=30.0,
        expected_error="survived owned cleanup",
        expect_stopped_before_exit=False,
        hold=_record_only,
    ),
)


def test_the_watchdog_refuses_to_start_without_pidfds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guard that cannot signal safely fails before a child can block."""
    monkeypatch.setattr(lifetime_cleanup, "pidfds_available", lambda: False)
    with (
        pytest.raises(
            ExternalCleanupUnavailableError,
            match="identity-safe pidfds are unavailable",
        ),
        ExternalWatchdog(1.0, context="no handle"),
    ):
        pass


def test_record_fails_when_a_pidfd_cannot_be_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An acquisition failure is loud, so no blocked body outlives the guard."""

    def refusing_open(_pid: int) -> int:
        """Raise EMFILE for every registration attempt."""
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(lifetime_cleanup.os, "pidfd_open", refusing_open)
    with (
        ExternalWatchdog(1.0, context="refused handle") as guard,
        pytest.raises(ExternalCleanupUnavailableError, match="cannot open"),
    ):
        guard.record(4321)


def _exercise_unconfirmed_reclaim(
    guard: ExternalWatchdog,
    child: subprocess.Popen[bytes],
    ack: Path,
) -> None:
    """Record a parent and assert the guard refuses to signal its reclaim."""
    guard.record(child.pid)
    guard.expect_reclaim(child.pid, ack)
    assert not guard.kill(child.pid), "the guard must refuse an unconfirmed reclaim"
    assert child.poll() is None, "the parent must not be signalled"


def test_the_guard_refuses_to_signal_an_unconfirmed_reclaim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A parent with an unconfirmed reclaim is reported, never signalled."""
    monkeypatch.setattr(lifetime_cleanup, "_RECLAIM_GRACE_S", 0.2)
    child = _spawn_sleeper()
    try:
        with (
            pytest.raises(AssertionError, match="refused to signal") as caught,
            ExternalWatchdog(30.0, context="unconfirmed reclaim") as guard,
        ):
            _exercise_unconfirmed_reclaim(
                guard,
                child,
                tmp_path / "missing.reclaimed",
            )
        assert str(child.pid) in str(caught.value)
        assert child.poll() is None, "the guard exit must not signal the parent either"
    finally:
        _stop_and_reap(child)


def _write_ack_after(ack: Path, *, seconds: float) -> threading.Timer:
    """Arrange for *ack* to appear after *seconds*."""
    timer = threading.Timer(
        seconds,
        ack.write_text,
        args=("reclaimed",),
        kwargs={"encoding": "utf-8"},
    )
    timer.start()
    return timer


def _record_and_wait_for_expiry(
    guard: ExternalWatchdog,
    child: subprocess.Popen[bytes],
    ack: Path,
) -> None:
    """Record a parent with a pending reclaim, then let the expiry act."""
    guard.record(child.pid, reclaim_ack=ack)
    assert guard._snapshot_done.wait(timeout=5.0), (
        "the expiry must finish its bounded reclaim wait"
    )


def test_expiry_waits_for_a_reclaim_registered_with_the_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The expiry waits when the record registered a pending reclaim."""
    monkeypatch.setattr(lifetime_cleanup, "_RECLAIM_GRACE_S", 5.0)
    ack = tmp_path / "late.reclaimed"
    child = _spawn_sleeper()
    writer = _write_ack_after(ack, seconds=0.4)
    try:
        with (
            pytest.raises(AssertionError, match="external watchdog expired"),
            ExternalWatchdog(0.1, context="late reclaim") as guard,
        ):
            _record_and_wait_for_expiry(guard, child, ack)
        assert ack.exists(), "the fixture must have written the acknowledgement"
        assert child.poll() is None, (
            "the expiry must wait for the acknowledged reclaim instead of "
            "signalling the parent"
        )
    finally:
        writer.cancel()
        _stop_and_reap(child)


def test_expiry_refuses_to_signal_an_unconfirmed_reclaim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An absent acknowledgement past the grace leaves the parent untouched."""
    monkeypatch.setattr(lifetime_cleanup, "_RECLAIM_GRACE_S", 0.2)
    child = _spawn_sleeper()
    ack = tmp_path / "missing.reclaimed"
    try:
        with (
            pytest.raises(AssertionError, match="external watchdog expired") as caught,
            ExternalWatchdog(0.1, context="unconfirmed expiry") as guard,
        ):
            _record_and_wait_for_expiry(guard, child, ack)
        assert str(child.pid) in str(caught.value)
        assert "refused to signal" in str(caught.value)
        assert child.poll() is None, "the context exit must not signal the parent"
    finally:
        _stop_and_reap(child)


def test_record_rejects_non_positive_pids() -> None:
    """A non-positive PID is refused before it can reach ``os.kill``."""
    with ExternalWatchdog(10.0, context="non-positive") as guard:
        with pytest.raises(ValueError, match="non-positive PID 0"):
            guard.record(0)
        with pytest.raises(ValueError, match="non-positive PID -1"):
            guard.record(-1)


@pytest.mark.parametrize(
    "case", _PIDFD_CASES, ids=tuple(case.context for case in _PIDFD_CASES)
)
@pytest.mark.skipif(
    not pidfds_available(), reason="identity-safe pidfds are unavailable"
)
def test_pidfd_cleanup_stops_a_live_child(
    monkeypatch: pytest.MonkeyPatch,
    case: _PidfdCase,
) -> None:
    """Expiry and survivor cleanup stop a live child through its pidfd."""
    sent: list[int] = []
    _record_pidfd_sends(monkeypatch, sent)
    child = _spawn_sleeper()
    observed: list[bool] = []
    try:
        with (
            pytest.raises(AssertionError, match=case.expected_error),
            ExternalWatchdog(case.seconds, context=case.context) as guard,
        ):
            observed.append(case.hold(guard, child))
        assert observed == [case.expect_stopped_before_exit], (
            "the expiry case must have stopped the child before context exit; "
            "the survivor case must have left it live until exit"
        )
        assert sent, "cleanup must signal through the retained pidfd"
        _wait_for_kill(child)
        assert child.poll() is not None, "the pidfd signal must stop the child"
    finally:
        _stop_and_reap(child)


@pytest.mark.skipif(
    not pidfds_available(), reason="identity-safe pidfds are unavailable"
)
def test_a_descendant_zombie_counts_as_stopped() -> None:
    """An unreaped descendant zombie must not fail the guard."""
    with (
        _zombie_descendant() as (_child, descendant),
        ExternalWatchdog(30.0, context="descendant zombie") as guard,
    ):
        guard.record(descendant, owned=False)
        assert guard._has_stopped(descendant), (
            "an orphaned descendant's zombie must count as stopped"
        )


def test_an_unreaped_direct_child_still_fails_the_guard() -> None:
    """A direct child must disappear; its zombie is still a reaping defect."""
    with (
        subprocess.Popen([sys.executable, "-c", "pass"]) as child,
        pytest.raises(AssertionError, match="survived owned cleanup"),
        ExternalWatchdog(30.0, context="direct zombie") as guard,
    ):
        guard.record(child.pid)


@pytest.mark.skipif(
    not pidfds_available(), reason="identity-safe pidfds are unavailable"
)
def test_a_pid_recorded_after_expiry_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late registration is stopped through its own pidfd.

    The timer expires before the PID is known. The expiry's snapshot cannot
    include it, so ``record`` has to notice the flag and signal it itself.
    """
    sent: list[int] = []
    _record_pidfd_sends(monkeypatch, sent)
    child = _spawn_sleeper()
    observed: list[bool] = []
    try:
        with (
            pytest.raises(AssertionError, match="external watchdog expired"),
            ExternalWatchdog(0.1, context="late pid") as guard,
        ):
            observed.append(_record_after_expiry(guard, child))
        assert sent, "record() must signal through the late pidfd"
        assert observed == [True], (
            "record() must stop the late child before the context exits; "
            "exit-time cleanup cannot satisfy this observation"
        )
        assert child.poll() is not None, (
            "the child must still be reaped after the late signal"
        )
    finally:
        _stop_and_reap(child)


@pytest.mark.parametrize(
    ("context", "seconds", "exercise"),
    [
        ("no pidfd", 0.1, _expire_without_a_pidfd),
        ("no pidfd survivor", 30.0, _record_4321),
    ],
)
def test_cleanup_refuses_to_signal_without_an_identity_safe_handle(
    monkeypatch: pytest.MonkeyPatch,
    *,
    context: str,
    seconds: float,
    exercise: cabc.Callable[[ExternalWatchdog], None],
) -> None:
    """Expiry and survivor cleanup never fall back to a numeric PID."""
    killed: list[int] = []
    monkeypatch.setattr(lifetime_cleanup, "_open_pidfd", lambda _pid: None)
    monkeypatch.setattr(
        ExternalWatchdog,
        "_has_stopped",
        lambda _guard, _pid: False,
    )
    _record_numeric_kills(monkeypatch, killed)
    with (
        pytest.raises(AssertionError, match="identity-safe pidfd") as caught,
        ExternalWatchdog(seconds, context=context) as guard,
    ):
        exercise(guard)
    assert "4321" in str(caught.value), "the refusal must name the recorded PID"
    assert not killed, "no numeric PID may be signalled without a safe handle"
