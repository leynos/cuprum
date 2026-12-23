"""Account for cross-run delivery worker permits and payload admission.

The bounded worker reserves a shared interpreter-wide permit before thread
creation and uses the pure payload reducers here to refuse queue growth
atomically.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ

from cuprum._delivery_bootstrap import _undo_pending_start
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


@dc.dataclass(slots=True, eq=False)
class _Launch:
    """Bind one entry signal to one launch attempt, including retries."""

    usage: _WorkerUsage
    thread: threading.Thread | None = None
    bootstrapped: threading.Event = dc.field(default_factory=threading.Event)

    def wrap(self, target: cabc.Callable[[], None]) -> cabc.Callable[[], None]:
        """Record bootstrap completion before invoking the worker."""

        def run() -> None:
            """Publish entry even when the owner rejects an interrupted start."""
            self.bootstrapped.set()
            target()

        return run

    def try_undo_registration(self, error: BaseException) -> bool:
        """Roll back registration only after a confirmed failure before launch."""
        thread = self.thread
        if thread is None:
            return True
        # CPython registers starting threads before native launch and removes
        # failed starts. Check membership first so a racing exit retains its ident.
        if thread not in threading.enumerate():
            return thread.ident is None
        return _undo_pending_start(thread, error)

    def exited(self) -> bool:
        """Require bootstrap confirmation before interpreting a liveness sample."""
        if not self.bootstrapped.is_set():
            return False
        return self.thread is not None and not self.thread.is_alive()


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
        self._capacity = capacity
        self._lock = threading.Lock()
        self._launches: set[_Launch] = set()

    def start(
        self, target: cabc.Callable[[], None], *, usage: _WorkerUsage | None = None
    ) -> threading.Thread:
        """Charge a daemon before construction, including during startup."""
        state = _Launch(usage if usage is not None else _WorkerUsage())
        try:
            self._reserve(state)
            thread = self._thread_factory(state.wrap(target))
            state.thread = thread
            self._start_thread(thread)
            # A normal start confirms bootstrap even if a trace hook prevents run.
            state.bootstrapped.set()
        except BaseException as error:
            if state.try_undo_registration(error):
                with self._lock:
                    self._launches.discard(state)
            raise
        return thread

    def sample(self) -> tuple[int, int, int]:
        """Sample live reservations, abandoned owners and queued source bytes."""
        with self._lock:
            samples = [state.usage for state in self._launches if not state.exited()]
            return (
                len(samples),
                sum(usage.abandoned for usage in samples),
                sum(usage.queued_bytes for usage in samples),
            )

    def _reserve(self, state: _Launch) -> None:
        """Make set membership the only charge, including during construction."""
        with self._lock:
            exited = {launch for launch in self._launches if launch.exited()}
            self._launches, _ = _retire_workers(self._launches, exited)
            if len(self._launches) >= self._capacity:
                msg = "bounded presentation worker capacity exhausted"
                raise _DeliveryCapacityError(msg)
            self._launches.add(state)


def _retire_workers[T](charged: set[T], exited: set[T]) -> tuple[set[T], int]:
    """Return one credit per confirmed exit still owned by this pool."""
    survivors = charged - exited
    return survivors, len(charged) - len(survivors)


# One deliberate singleton per interpreter bounds all event loops together.
# Tests can inject a private pool through _DeliveryResources.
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
