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


@dc.dataclass(slots=True)
class _Launch:
    """Bind one entry signal to one launch attempt, including retries."""

    usage: _WorkerUsage
    bootstrapped: threading.Event = dc.field(default_factory=threading.Event)

    def wrap(self, target: cabc.Callable[[], None]) -> cabc.Callable[[], None]:
        """Record bootstrap completion before invoking the worker."""

        def run() -> None:
            """Publish entry even when the owner rejects an interrupted start."""
            self.bootstrapped.set()
            target()

        return run


def _launch_refused(thread: threading.Thread, error: BaseException) -> bool:
    """Distinguish synchronous start refusal from ambiguous interruption."""
    # CPython registers starting threads before native launch and removes
    # failed starts. Check membership first so a racing exit retains its ident.
    if not isinstance(error, Exception) or isinstance(error, InterruptedError):
        return False
    return thread not in threading.enumerate() and thread.ident is None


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
        self._launches: dict[threading.Thread, _Launch] = {}
        self._started: set[threading.Thread] = set()

    def start(
        self, target: cabc.Callable[[], None], *, usage: _WorkerUsage | None = None
    ) -> threading.Thread:
        """Charge a daemon before construction, including during startup."""
        if not self._reclaim_and_reserve():
            msg = "bounded presentation worker capacity exhausted"
            raise _DeliveryCapacityError(msg)
        try:
            state = _Launch(usage if usage is not None else _WorkerUsage())
            thread = self._thread_factory(state.wrap(target))
        except BaseException:
            self._rollback()
            raise
        self._launch_reserved(thread, state)
        return thread

    def _launch_reserved(self, thread: threading.Thread, state: _Launch) -> None:
        """Transfer a constructed thread's reservation even on interruption."""
        try:
            self._start_thread(thread)
        except BaseException as error:
            if _launch_refused(thread, error):
                self._rollback()
            else:
                self._retain(thread, state)
            raise
        # A normal start confirms bootstrap even if a trace hook prevents run.
        state.bootstrapped.set()
        self._retain(thread, state)

    def _rollback(self) -> None:
        """Release one reservation after confirmed refusal."""
        with self._lock:
            self._starting -= 1
            self._permits.release()

    def _retain(self, thread: threading.Thread, launch: _Launch) -> None:
        """Transfer a reservation to a launched or possibly launched thread."""
        with self._lock:
            self._starting -= 1
            self._started.add(thread)
            self._launches[thread] = launch

    def _exited(self, thread: threading.Thread) -> bool:
        """Require bootstrap confirmation before interpreting a liveness sample."""
        return self._launches[thread].bootstrapped.is_set() and not thread.is_alive()

    def sample(self) -> tuple[int, int, int]:
        """Sample live reservations, abandoned owners and queued source bytes."""
        with self._lock:
            live = {thread for thread in self._started if not self._exited(thread)}
            samples = [self._launches[thread].usage for thread in live]
            return (
                self._starting + len(live),
                sum(usage.abandoned for usage in samples),
                sum(usage.queued_bytes for usage in samples),
            )

    def _reclaim_and_reserve(self) -> bool:
        """Reclaim exited threads and transfer a permit to the next worker."""
        with self._lock:
            exited = {thread for thread in self._started if self._exited(thread)}
            if exited:
                self._started, released = _retire_workers(self._started, exited)
                self._permits.release(released)
                for thread in exited:
                    self._launches.pop(thread, None)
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
