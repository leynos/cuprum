"""An event loop whose clock moves only when nothing is ready to run.

A test that bounds a wait in real time measures the machine as much as the
code: on a loaded runner a timer fires late and the case fails with nothing
wrong. On this loop ``loop.time()`` stands still while callbacks run and jumps
to the next timer once the loop would otherwise sleep, so a deadline can be
asserted exactly.

The loop suits pure ``asyncio`` scenarios only. Nothing outside the loop can
wake it, so waiting with no timer pending is reported as a deadlock instead of
blocking.
"""

from __future__ import annotations

import asyncio
import selectors
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_DEADLOCK = "virtual clock loop: nothing is ready and no timer is pending"


class _JumpingSelector(selectors.DefaultSelector):
    """Advance virtual time where a selector would have slept."""

    def __init__(self) -> None:
        """Start the virtual clock at zero."""
        super().__init__()
        self.now = 0.0

    @typ.override
    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        """Poll once, then jump to the next timer instead of sleeping.

        Returns
        -------
        list[tuple[selectors.SelectorKey, int]]
            The events already ready, which may be none.

        Raises
        ------
        RuntimeError
            If nothing is ready and no timer is pending.
        """
        ready = super().select(0)
        if ready:
            return ready
        if timeout is None:
            raise RuntimeError(_DEADLOCK)
        self.now += max(timeout, 0.0)
        return ready


class VirtualClockEventLoop(asyncio.SelectorEventLoop):
    """A selector event loop that reads a virtual monotonic clock."""

    def __init__(self) -> None:
        """Start the virtual clock at zero."""
        self._jumping = _JumpingSelector()
        super().__init__(self._jumping)

    @typ.override
    def time(self) -> float:
        """Return the virtual time in seconds."""
        return self._jumping.now


def run_on_virtual_clock[ResultT](
    scenario: cabc.Coroutine[None, None, ResultT],
) -> ResultT:
    """Run *scenario* to completion as ``asyncio.run`` would, on virtual time.

    Returns
    -------
    ResultT
        Whatever *scenario* returns.
    """
    with asyncio.Runner(loop_factory=VirtualClockEventLoop) as runner:
        return runner.run(scenario)
