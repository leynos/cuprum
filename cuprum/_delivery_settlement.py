"""Track the single absolute allowance for worker drain and session finalization.

The delivery worker consumes this shared state across repeated cancellation and
close paths, and the delivery-drain bridge waits for it without entering the
default executor.
"""

from __future__ import annotations

import asyncio
import threading
import time
import typing as typ
from concurrent import futures

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _settlement_window(
    expiry: float | None, now: float, grace: float
) -> tuple[float, float]:
    """Fix the first settlement deadline and clamp later waits to its remainder."""
    end = now + grace if expiry is None else expiry
    return end, min(grace, max(0, end - now))


class _DeliverySettlement:
    """Keep terminal work on the admitted worker until its actual exit."""

    def __init__(self, clock: cabc.Callable[[], float] = time.monotonic) -> None:
        """Create a pending finalization handoff without starting a thread."""
        self.owns_session = False
        self._clock = clock
        self.completion: futures.Future[None] = futures.Future()
        self.drained = threading.Event()
        self.requested = threading.Event()
        self._finished: futures.Future[BaseException | None] = futures.Future()
        self._lock = threading.Lock()
        self._expiry: float | None = None
        self._finalize: cabc.Callable[[], None] | None = None

    def start_or_consume(self, grace: float) -> float:
        """Start the absolute allowance once and consume its remainder."""
        with self._lock:
            self._expiry, remaining = _settlement_window(
                self._expiry, self._clock(), grace
            )
            return remaining

    def request(self, finalize: cabc.Callable[[], None], grace: float) -> None:
        """Transfer one terminal operation to the original worker."""
        self.start_or_consume(grace)
        with self._lock:
            if self.requested.is_set():
                return
            self._finalize = finalize
            self.requested.set()

    def adopt_session(self) -> None:
        """Reserve finalization on this worker before the caller can drain."""
        self.owns_session = True

    def wait_drain(self, owner: threading.Thread, grace: float) -> None:
        """Wait only for drain when the owner must still finalize a session."""
        remaining = self.start_or_consume(grace)
        if not remaining:
            return
        if self.owns_session:
            self.drained.wait(remaining)
        else:
            owner.join(remaining)

    def finish_drain(self) -> None:
        """Publish drain completion before waiting for a terminal request."""
        self.completion.set_result(None)
        if self.owns_session:
            self.run()

    def run(self) -> None:
        """Wait outside writer locks, finalize once, and retain errors."""
        self.drained.set()
        self.requested.wait()
        failure = None
        try:
            if self._finalize is not None:
                self._finalize()
        except BaseException as error:  # ruff: ignore[blind-except] - report worker failures.
            failure = error
        finally:
            self._finalize = None
            self._finished.set_result(failure)

    def _require_expiry(self) -> float:
        """Read the fixed deadline, rejecting waits before settlement."""
        with self._lock:
            expiry = self._expiry
        if expiry is None:
            msg = "delivery settlement has not started"
            raise RuntimeError(msg)
        return expiry

    def _remaining(self, grace: float) -> float:
        """Sample the clock after releasing the settlement lock."""
        return _settlement_window(self._require_expiry(), self._clock(), grace)[1]

    async def await_close(self, grace: float) -> None:
        """Observe completion without cancelling the worker on timeout."""
        done, _ = await asyncio.wait(
            {asyncio.wrap_future(self._finished)},
            timeout=self._remaining(grace),
        )
        if done:
            self.wait_close(0.0)

    def wait_close(self, grace: float) -> None:
        """Propagate a completed close error within the remaining allowance."""
        try:
            failure = self._finished.result(timeout=self._remaining(grace))
        except TimeoutError:
            return
        if failure is not None:
            raise failure
