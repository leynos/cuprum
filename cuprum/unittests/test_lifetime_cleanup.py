"""Guard-rail tests for the external watchdog used by the lifetime tests.

The watchdog's whole job is to make a wedged recipe fail safely. These cases
pin the two ways it could instead become dangerous: signalling a non-positive
PID, which addresses every process or the caller's process group, and missing a
PID registered after the expiry snapshot, which would leave the very child the
watchdog exists to kill.
"""

from __future__ import annotations

import time

import pytest

from tests.helpers.lifetime_cleanup import ExternalWatchdog


def test_record_rejects_non_positive_pids() -> None:
    """A non-positive PID is refused before it can reach ``os.kill``."""
    with ExternalWatchdog(10.0, context="non-positive") as guard:
        with pytest.raises(ValueError, match="non-positive PID 0"):
            guard.record(0)
        with pytest.raises(ValueError, match="non-positive PID -1"):
            guard.record(-1)


def test_a_pid_recorded_after_expiry_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late registration is killed even though the expiry snapshot ran first.

    The timer expires before the PID is known. The expiry's snapshot cannot
    include it, so ``record`` has to notice the flag and kill it itself.
    """
    killed: list[int] = []
    monkeypatch.setattr(
        ExternalWatchdog,
        "_kill",
        staticmethod(killed.append),
    )

    with (
        pytest.raises(AssertionError, match="external watchdog expired"),
        ExternalWatchdog(0.1, context="late pid") as guard,
    ):
        _record_after_expiry(guard)

    assert killed.count(4321) >= 1, f"the late PID must be killed, got {killed!r}"


def _record_after_expiry(guard: ExternalWatchdog) -> None:
    """Wait for *guard* to expire, then register a late PID."""
    while not guard._expired.is_set():
        time.sleep(0.005)
    guard.record(4321)
