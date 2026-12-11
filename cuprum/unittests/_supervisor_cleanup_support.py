"""Shared doubles for the supervisor cleanup contract suites.

The fake child table, its clock, and the hook bundle let each split case
drive the cleanup rounds without a real process tree.
"""

from __future__ import annotations

import dataclasses as dc
import signal
import types

import pytest

from cuprum._supervisor_cleanup import (
    _CleanupHooks,
)

# ``signal.SIGKILL`` is Unix-only, and the module's constants and fakes use it
# at import or test time.
if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


_COMMAND_STATUS = 7 << 8

_TERMINATED_STATUS = signal.SIGKILL

_COMMAND_PID = 4_000_001

_WORKER_PID = 4_000_002

_STRANGER_PID = 4_000_003


@dc.dataclass(slots=True)
class _FakeTree:
    """A child table whose exits, refusals, and clock the test controls."""

    live: set[int]
    statuses: dict[int, int]
    graceful: dict[int, bool]
    kills: list[tuple[int, int]] = dc.field(default_factory=list)
    refusals: dict[int, OSError] = dc.field(default_factory=dict)

    def wait4(self, _pid: int, _options: int) -> tuple[int, int, object]:
        """Return one exited child, then zero, then ``ECHILD``."""
        if self.statuses:
            child = next(iter(self.statuses))
            return child, self.statuses.pop(child), self._usage()
        if self.live:
            return 0, 0, self._usage()
        raise ChildProcessError

    def scan(self) -> tuple[int, ...]:
        """Return the live direct children."""
        return tuple(self.live)

    def kill(self, pid: int, number: int) -> None:
        """Record a signal and apply it unless the test made it unkillable."""
        self.kills.append((pid, number))
        refusal = self.refusals.get(pid)
        if refusal is not None:
            raise refusal
        if number == signal.SIGKILL or self.graceful.get(pid, True):
            self.live.discard(pid)
            self.statuses[pid] = _TERMINATED_STATUS

    @staticmethod
    def _usage() -> object:
        """Return a ``wait4`` usage record."""
        return types.SimpleNamespace(ru_maxrss=10, ru_utime=0.1, ru_stime=0.2)


class _Clock:
    """A monotonic substitute advanced only when cleanup sleeps."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now

    def sleep(self, _seconds: float) -> None:
        """Advance by a fixed step so the grace window is reached quickly."""
        self.now += 0.3


def _hooks(tree: _FakeTree, clock: _Clock) -> _CleanupHooks:
    """Build cleanup hooks over *tree* and *clock*."""
    return _CleanupHooks(
        wait4=tree.wait4,
        scan=tree.scan,
        kill=tree.kill,
        clock=clock,
        sleep=clock.sleep,
    )
