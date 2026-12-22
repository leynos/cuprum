"""Explicitly advanced monotonic-clock double for timing tests."""

from __future__ import annotations

import dataclasses as dc


@dc.dataclass(slots=True)
class ControllableMonotonicClock:
    """A monotonic clock double advanced explicitly by a timing test."""

    value: float = 0.0

    def __call__(self) -> float:
        """Return the current simulated monotonic time."""
        return self.value

    def advance(self, seconds: float) -> None:
        """Advance simulated time by a non-negative test-controlled duration."""
        self.value += seconds

    def advance_to(self, instant: float) -> None:
        """Set the simulated time to an absolute ``instant``.

        Absolute placement, unlike :meth:`advance`, does not accumulate: a test
        that drives a double more than once lands on the same instant every
        time, so the bound it is testing cannot drift with the attempt count.
        """
        self.value = instant
