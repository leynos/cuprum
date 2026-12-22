"""Account for cross-run delivery worker permits and payload admission.

The bounded worker reserves a shared interpreter-wide permit before thread
creation and uses the pure payload reducers here to refuse queue growth
atomically.
"""

from __future__ import annotations

import dataclasses as dc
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


@dc.dataclass(slots=True)
class _WorkerUsage:
    """Expose scalar samples without retaining the run or its destinations."""

    queued_bytes: int = 0
    abandoned: bool = False


def _delivery_thread(target: cabc.Callable[[], None]) -> threading.Thread:
    """Construct an unstarted daemon after reserving its permit."""
    return threading.Thread(target=target, name="cuprum-output-delivery", daemon=True)


class _WorkerPool:
    """Reserve before construction and reclaim only after confirmed thread exit."""

    def __init__(
        self,
        capacity: int,
        *,
        thread_factory: cabc.Callable[
            [cabc.Callable[[], None]], threading.Thread
        ] = _delivery_thread,
        start_thread: cabc.Callable[[threading.Thread], None] = threading.Thread.start,
    ) -> None:
        """Create a shared pool with no outstanding reservations."""
        self._thread_factory = thread_factory
        self._start_thread = start_thread
        self._permits = threading.BoundedSemaphore(capacity)
        self._lock = threading.Lock()
        self._starting = 0
        self._usage: dict[threading.Thread, _WorkerUsage] = {}
        self._started: set[threading.Thread] = set()

    def start(
        self, target: cabc.Callable[[], None], *, usage: _WorkerUsage | None = None
    ) -> threading.Thread:
        """Charge a daemon before construction, including during startup."""
        if not self._reclaim_and_reserve():
            msg = "bounded presentation worker capacity exhausted"
            raise _DeliveryCapacityError(msg)
        thread = None
        try:
            thread = self._thread_factory(target)
            self._start_thread(thread)
        finally:
            # A launcher can raise after start. Even an exited thread retains
            # its ident, so only a failed construction or launch rolls back.
            with self._lock:
                self._starting -= 1
                if thread is None or thread.ident is None:
                    self._permits.release()
                else:
                    self._started.add(thread)
                    if usage is not None:
                        self._usage[thread] = usage
        return thread

    def sample(self) -> tuple[int, int, int]:
        """Sample live reservations, abandoned owners and queued source bytes."""
        with self._lock:
            live = {thread for thread in self._started if thread.is_alive()}
            samples = [usage for thread, usage in self._usage.items() if thread in live]
            return (
                self._starting + len(live),
                sum(usage.abandoned for usage in samples),
                sum(usage.queued_bytes for usage in samples),
            )

    def _reclaim_and_reserve(self) -> bool:
        """Reclaim exited threads and transfer a permit to the next worker."""
        with self._lock:
            exited = {thread for thread in self._started if not thread.is_alive()}
            if exited:
                self._started, released = _retire_workers(self._started, exited)
                self._permits.release(released)
                for thread in exited:
                    self._usage.pop(thread, None)
            reserved = self._claim_permit()
            self._starting += int(reserved)
            return reserved

    def _claim_permit(self) -> bool:
        """Transfer a permit to the thread lifetime, beyond this critical section."""
        return self._permits.acquire(blocking=False)


def _retire_workers[T](charged: set[T], exited: set[T]) -> tuple[set[T], int]:
    """Return one credit per confirmed exit still owned by this pool."""
    survivors = charged - exited
    return survivors, len(charged) - len(survivors)


_DELIVERY_POOL = _WorkerPool(16)


def _payload_size(value: bytes | str) -> int:
    """Charge text at four bytes per code point regardless of representation."""
    return len(value) if isinstance(value, bytes) else 4 * len(value)


def _reserve_payload(
    capacity: int,
    queued: tuple[int, int],
    payload: tuple[int, int],
    items: int,
) -> tuple[int, int] | None:
    """Test prospective totals, including decoder tails without source bytes."""
    source_total = queued[0] + payload[0]
    retained_total = queued[1] + payload[1]
    if source_total > capacity or items >= capacity:
        return None
    if retained_total > 4 * (capacity + _MARKER_CHARS):
        return None
    return source_total, retained_total


def _transfer_payload(
    queued: tuple[int, int], active: tuple[int, int]
) -> tuple[int, int]:
    """Debit exactly the source and retained charges moving into active delivery."""
    return queued[0] - active[0], queued[1] - active[1]
