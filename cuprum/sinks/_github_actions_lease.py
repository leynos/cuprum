"""One stop-commands lease per runner-visible output destination.

GitHub Actions keeps one stop-commands state per workflow step's command
processor, shared by its stdout and stderr. Overlapping grouped sessions on
one destination share one lease: the first opens the group and stop command,
later sessions join without writing, and only the last close releases it.
Failure annotations are queued while the lease is active and drained in close
order when it ends; an annotation-only close that cannot acquire the lock
within its bound leaves its annotation queued for the active close.

Entries are keyed by destination identity and hold a strong reference, so a
live key cannot be reused. A module-level lock guards lookup and insertion;
each destination's lock serializes state transitions and frame writes.
Cooperating sessions never interleave a block; a bypassing writer still can.

A grouped session that never closes keeps its lease open: releasing it would
let child output be interpreted as workflow commands again. Transition and
failure events are captured under the locks and handed to an observer only
after release, so a logging handler cannot re-enter the lease while it waits
on a non-reentrant lock.
"""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import threading
import typing as typ

from cuprum.sinks._github_actions_lease_log import (
    _LOGGING_OBSERVER,
    LeaseObserver,
    _FailOpenObserver,
    _Failure,
    _retired,
    _Transition,
)

# The adapter owns the workflow-command syntax and hands complete blocks to
# this coordinator, which only decides when each block may be published.
type _FrameBlock = tuple[str, ...]
type _WriteFrames = cabc.Callable[[_FrameBlock], None]

# A synchronous open or annotation-only close must not wait forever behind a
# frame write that a stalled destination never completes. The bound is generous
# for two short command lines and a flush, while keeping an event-loop caller
# responsive. A grouped close instead waits for the publication to finish, so
# its holder share is never abandoned.
_LEASE_ACQUIRE_TIMEOUT_S = 1.0


class _DestinationLease:
    """The shared lease state for one output destination object."""

    __slots__ = (
        "deferred",
        "destination",
        "holders",
        "lock",
        "retired",
        "state_lock",
        "token",
    )

    def __init__(self, destination: typ.IO[str]) -> None:
        """Record the destination and start an unheld lease."""
        self.destination = destination
        # Serializes frame publication for this destination.
        self.lock = threading.Lock()
        # Guards the deferred queue and the retired flag; held only briefly.
        self.state_lock = threading.Lock()
        self.token = ""
        self.holders = 0
        self.deferred: list[_FrameBlock] = []
        self.retired = False


def _state(entry: _DestinationLease, operation: str) -> _Transition:
    """Capture the lease state for *operation*; the caller holds the locks."""
    return _Transition(
        operation=operation,
        holders=entry.holders,
        pending=len(entry.deferred),
        destination_type=type(entry.destination).__name__,
    )


def _failed(
    entry: _DestinationLease,
    operation: str,
    error: BaseException,
    *,
    dropped: int,
) -> _Failure:
    """Capture a lease failure; the caller holds the state lock."""
    return _Failure(
        operation=operation,
        error=error,
        holders=entry.holders,
        dropped=dropped,
        destination_type=type(entry.destination).__name__,
    )


class _StopCommandLeases:
    """Coordinate the single lease each destination can carry.

    The registry's own lock is never held while a destination lock is
    acquired: lookup and insertion finish before the caller takes the
    destination lock, and removal takes the registry lock while the
    destination lock is held. That one-way nesting cannot deadlock.
    """

    def __init__(
        self,
        *,
        acquire_timeout_s: float = _LEASE_ACQUIRE_TIMEOUT_S,
        observer: LeaseObserver = _LOGGING_OBSERVER,
    ) -> None:
        """Start with no destinations, the bounded wait, and the observer."""
        self.acquire_timeout_s = acquire_timeout_s
        self._observer = _FailOpenObserver(observer)
        self._entries: dict[int, _DestinationLease] = {}
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _locked_entry(
        self,
        destination: typ.IO[str],
    ) -> cabc.Generator[_DestinationLease, None, None]:
        """Yield a live entry with its lock held, retrying one that retired."""
        while True:
            entry = self._entry_for(destination)
            self._acquire_bounded(entry)
            try:
                with entry.state_lock:
                    retired = entry.retired
                if retired:
                    continue
                yield entry
                return
            finally:
                entry.lock.release()

    def acquire(
        self,
        destination: typ.IO[str],
        token: str,
        *,
        opening: _FrameBlock,
        write: _WriteFrames,
    ) -> str:
        """Open a grouped lease or join the destination's active one."""
        failure: _Failure | None = None
        event: _Transition | None = None
        with self._locked_entry(destination) as entry:
            if entry.holders:
                entry.holders += 1
                event = _state(entry, "join")
            else:
                entry.token = token
                try:
                    write(opening)
                except BaseException as error:  # ruff: ignore[blind-except] - retire and report
                    # A partial opening cannot be closed safely, so retire the
                    # entry and let the next session start a fresh lease.
                    failure = self._retire_failed(entry, "open", error)
                else:
                    entry.holders = 1
                    event = _state(entry, "open")
            shielding = entry.token
        if failure is not None:
            self._report_failure(failure)
            raise failure.error
        if event is not None:
            self._observer.record(event)
        return shielding

    def release(
        self,
        destination: typ.IO[str],
        *,
        closing: _FrameBlock,
        annotation: _FrameBlock | None,
        write: _WriteFrames,
    ) -> None:
        """Release one grouped holder, publishing frames on the final close."""
        entry = self._release_entry(destination)
        event: _Transition | None = None
        retired: _Transition | None = None
        failure: _Failure | None = None
        # A grouped close must not abandon its holder share: decrementing
        # after publication avoids a phantom holder. Bounded delivery runs
        # this wait off the event loop.
        if not entry.lock.acquire(blocking=False):
            with entry.state_lock:
                contend = _state(entry, "contend")
            self._observer.record(contend)
            entry.lock.acquire()
        try:
            self._validate_release(entry)
            entry.holders -= 1
            with entry.state_lock:
                if annotation is not None:
                    entry.deferred.append(annotation)
                event = _state(entry, "release")
            if not entry.holders:
                retired, failure = self._publish_release(entry, closing, write)
        finally:
            entry.lock.release()
        self._finish((event, retired), failure)

    def _finish(
        self,
        events: tuple[_Transition | None, ...],
        failure: _Failure | None,
    ) -> None:
        """Emit captured events, then report a failure and re-raise it."""
        for event in events:
            if event is not None:
                self._observer.record(event)
        if failure is not None:
            self._report_failure(failure)
            raise failure.error

    def _report_failure(self, failure: _Failure) -> None:
        """Emit the retire transition and warning for *failure*, lock-free."""
        self._observer.record(_retired(failure))
        self._observer.record(failure)

    def _acquire_bounded(self, entry: _DestinationLease) -> None:
        """Acquire a destination lock within the bounded wait."""
        if not entry.lock.acquire(timeout=self.acquire_timeout_s):
            error = TimeoutError("the destination's lease is still publishing a frame")
            with entry.state_lock:
                failure = _failed(entry, "acquire_lock", error, dropped=0)
            self._observer.record(failure)
            raise error

    def _release_entry(self, destination: typ.IO[str]) -> _DestinationLease:
        """Return the destination's live lease, or reject the release."""
        entry = self._lookup(destination)
        if entry is None:
            msg = "no stop-commands lease is open for this destination"
            raise RuntimeError(msg)
        return entry

    @staticmethod
    def _validate_release(entry: _DestinationLease) -> None:
        """Reject a release that no live grouped holder owns."""
        with entry.state_lock:
            retired = entry.retired
        if retired:
            msg = "the destination's stop-commands lease is already retired"
            raise RuntimeError(msg)
        if entry.holders < 1:
            msg = "the stop-commands lease has no open grouped session"
            raise RuntimeError(msg)

    def _publish_release(
        self,
        entry: _DestinationLease,
        closing: _FrameBlock,
        write: _WriteFrames,
    ) -> tuple[_Transition | None, _Failure | None]:
        """Publish the closing block and annotations, reporting the outcome."""
        operation = "release"
        try:
            write(closing)
            operation = "annotate"
            retired = self._drain_deferred(entry, write)
        except BaseException as error:  # ruff: ignore[blind-except] - retire and report
            # Whether the release or a later annotation fails, the lease is
            # gone from the runner's point of view and must not be reused;
            # remaining deferred annotations are dropped.
            return None, self._retire_failed(entry, operation, error)
        return retired, None

    def _retire_failed(
        self,
        entry: _DestinationLease,
        operation: str,
        error: BaseException,
    ) -> _Failure:
        """Retire a failed lease and capture the failure event."""
        with entry.state_lock:
            entry.retired = True
            failure = _failed(
                entry,
                operation,
                error,
                dropped=len(entry.deferred),
            )
        self._remove(entry)
        return failure

    def annotate(
        self,
        destination: typ.IO[str],
        *,
        annotation: _FrameBlock,
        write: _WriteFrames,
    ) -> None:
        """Queue an annotation and drain it when the destination is idle."""
        while True:
            entry = self._entry_for(destination)
            with entry.state_lock:
                if entry.retired:
                    continue
                entry.deferred.append(annotation)
                queued = _state(entry, "queue")
                holders = entry.holders
            self._observer.record(queued)
            if holders:
                return
            if not self._acquire_annotation_lock(entry):
                with entry.state_lock:
                    deferred = _state(entry, "defer")
                self._observer.record(deferred)
                return
            outcome: _Transition | None = None
            failure: _Failure | None = None
            try:
                with entry.state_lock:
                    if entry.retired:
                        # The retiring close already owns this annotation.
                        outcome = _state(entry, "abandon")
                if outcome is None:
                    outcome = self._drain_deferred(entry, write)
            except BaseException as error:  # ruff: ignore[blind-except] - retire and report
                failure = self._retire_failed(entry, "annotate", error)
            finally:
                entry.lock.release()
            self._finish((outcome,), failure)
            return

    def _acquire_annotation_lock(self, entry: _DestinationLease) -> bool:
        """Acquire the destination lock, recording contention before waiting."""
        if entry.lock.acquire(blocking=False):
            return True
        with entry.state_lock:
            contend = _state(entry, "contend")
        self._observer.record(contend)
        return entry.lock.acquire(timeout=self.acquire_timeout_s)

    def _drain_deferred(
        self,
        entry: _DestinationLease,
        write: _WriteFrames,
    ) -> _Transition | None:
        """Publish queued annotations in order, then retire the entry."""
        while True:
            with entry.state_lock:
                if entry.holders:
                    return None
                if not entry.deferred:
                    entry.retired = True
                    retired = _state(entry, "retire")
                    self._remove(entry)
                    return retired
                block = entry.deferred.pop(0)
            write(block)

    def _entry_for(self, destination: typ.IO[str]) -> _DestinationLease:
        """Return the destination's entry, inserting a fresh one if needed."""
        with self._lock:
            entry = self._registered(destination)
            if entry is None:
                entry = _DestinationLease(destination)
                self._entries[id(destination)] = entry
            return entry

    def _lookup(self, destination: typ.IO[str]) -> _DestinationLease | None:
        """Return the destination's live entry without creating one."""
        with self._lock:
            return self._registered(destination)

    def _registered(
        self,
        destination: typ.IO[str],
    ) -> _DestinationLease | None:
        """Return the registered entry for *destination*; the lock must be held."""
        entry = self._entries.get(id(destination))
        if entry is None or entry.destination is not destination:
            return None
        return entry

    def _remove(self, entry: _DestinationLease) -> None:
        """Remove *entry* from the registry if it is still the registered one."""
        with self._lock:
            if self._entries.get(id(entry.destination)) is entry:
                del self._entries[id(entry.destination)]


_LEASES = _StopCommandLeases()


def _default_leases() -> _StopCommandLeases:
    """Return the process-wide lease registry."""
    return _LEASES
