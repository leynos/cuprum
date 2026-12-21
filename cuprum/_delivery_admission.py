"""Interpreter-wide delivery permits and per-queue retention decisions."""

from __future__ import annotations

import threading
import typing as typ

from cuprum._delivery_counters import _DELIVERY_COUNTER_MAX
from cuprum._echo_truncation import _ASCII_TRUNCATION_MARKER_TEMPLATE

# Allow one generated marker even for very small source-byte queues.
_MARKER_CHARS = len(
    _ASCII_TRUNCATION_MARKER_TEMPLATE.format(dropped=_DELIVERY_COUNTER_MAX)
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _DeliveryCapacityError(RuntimeError):
    """The interpreter-wide presentation worker capacity is exhausted."""


class _WorkerPool:
    """Reserve before construction and reclaim only after confirmed thread exit."""

    def __init__(self, capacity: int) -> None:
        """Create a shared pool with no outstanding reservations."""
        self._permits = threading.BoundedSemaphore(capacity)
        self._lock = threading.Lock()
        self._started: set[threading.Thread] = set()

    def start(self, target: cabc.Callable[[], None]) -> threading.Thread:
        """Charge a daemon before construction, including during startup."""
        if not self._try_reserve():
            msg = "bounded presentation worker capacity exhausted"
            raise _DeliveryCapacityError(msg)
        try:
            thread = threading.Thread(
                target=target,
                name="cuprum-output-delivery",
                daemon=True,
            )
            thread.start()
        except BaseException:
            self._permits.release()
            raise
        # Starting threads hold a permit but cannot be mistaken for dead ones.
        with self._lock:
            self._started.add(thread)
        return thread

    def _try_reserve(self) -> bool:
        """Reclaim exited threads and transfer a permit to the next worker."""
        with self._lock:
            for thread in tuple(self._started):
                if not thread.is_alive():
                    self._started.remove(thread)
                    self._permits.release()
            return self._permits.acquire(blocking=False)


_DELIVERY_POOL = _WorkerPool(16)


def _payload_size(value: bytes | str) -> int:
    """Charge text at four bytes per code point regardless of representation."""
    return len(value) if isinstance(value, bytes) else 4 * len(value)


def _admits_payload(
    capacity: int,
    source_total: int,
    retained_total: int,
    items: int,
) -> bool:
    """Test prospective totals, including decoder tails without source bytes."""
    return (
        source_total <= capacity
        and retained_total <= 4 * (capacity + _MARKER_CHARS)
        and items <= capacity
    )
