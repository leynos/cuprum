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

A grouped session that never closes keeps its lease open. That is deliberate
fail-closed behaviour: releasing it on that session's behalf would let child
output be interpreted as workflow commands again.

Failure boundaries emit warnings under the sink's logger, and lease
transitions emit debug records. Neither kind records the stop token or any
frame content.
"""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import threading
import typing as typ

from cuprum.sinks import _github_actions_lease_log as _lease_log

__all__ = [
    "_acquire_grouped_lease",
    "_release_grouped_lease",
    "_submit_annotation",
]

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

    def names(self, destination: typ.IO[str]) -> bool:
        """Report whether this entry still names *destination*."""
        return self.destination is destination


class _StopCommandLeases:
    """Coordinate the single lease each destination can carry.

    The registry's own lock is never held while a destination lock is
    acquired: lookup and insertion finish before the caller takes the
    destination lock, and removal takes the registry lock while the
    destination lock is held. That one-way nesting cannot deadlock.
    """

    def __init__(self) -> None:
        """Start with no registered destinations."""
        self._entries: dict[int, _DestinationLease] = {}
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _locked_entry(
        self,
        destination: typ.IO[str],
    ) -> cabc.Iterator[_DestinationLease]:
        """Yield a live destination entry with its lock held.

        A waiter can reach an entry that retired before it acquired the lock;
        that entry is abandoned and the lookup is retried.

        Yields
        ------
        _DestinationLease
            The live entry, with its lock held until the caller's block ends.
        """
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
        """Open a grouped lease or join the destination's active one.

        Returns
        -------
        str
            The token shielding the destination: *token* for the first
            holder, or the active lease's token for a joining holder.
        """
        with self._locked_entry(destination) as entry:
            if entry.holders:
                entry.holders += 1
                _lease_log.transition("join", entry)
                return entry.token
            entry.token = token
            try:
                write(opening)
            except BaseException as error:
                # A partial opening cannot be closed safely, so retire the
                # entry and let the next session start a fresh lease.
                with entry.state_lock:
                    entry.retired = True
                self._remove(entry)
                _lease_log.failed("open", error, entry)
                raise
            entry.holders = 1
            _lease_log.transition("open", entry)
            return entry.token

    def release(
        self,
        destination: typ.IO[str],
        *,
        closing: _FrameBlock,
        annotation: _FrameBlock | None,
        write: _WriteFrames,
    ) -> None:
        """Release one grouped holder, publishing frames on the final close.

        A non-final close writes nothing and defers its failure annotation.
        The final close publishes the closing block and every deferred
        annotation in close order.

        Raises
        ------
        RuntimeError
            If no live lease is registered for *destination*, or if this
            release does not correspond to one of its grouped holders.
        """  # ruff: ignore[docstring-extraneous-exception] - raised by the release helpers.
        entry = self._release_entry(destination)
        # A grouped close must not abandon its holder share: decrementing only
        # after publication keeps a timed-out waiter from becoming a phantom
        # holder that would keep the destination's lease open forever. Bounded
        # delivery already runs this wait off the event loop.
        entry.lock.acquire()
        try:
            self._validate_release(entry)
            entry.holders -= 1
            if annotation is not None:
                with entry.state_lock:
                    entry.deferred.append(annotation)
            if entry.holders:
                return
            _lease_log.transition("release", entry)
            self._publish_release(entry, closing, write)
        finally:
            entry.lock.release()

    @staticmethod
    def _acquire_bounded(entry: _DestinationLease) -> None:
        """Acquire a destination lock within the bounded wait.

        Raises
        ------
        TimeoutError
            If the lock is still held after ``_LEASE_ACQUIRE_TIMEOUT_S``.
        """  # ruff: ignore[docstring-extraneous-exception] - raised through a local for the record.
        if not entry.lock.acquire(timeout=_LEASE_ACQUIRE_TIMEOUT_S):
            error = TimeoutError("the destination's lease is still publishing a frame")
            _lease_log.failed("acquire_lock", error, entry)
            raise error

    def _release_entry(self, destination: typ.IO[str]) -> _DestinationLease:
        """Return the destination's live lease, or reject the release.

        Returns
        -------
        _DestinationLease
            The registered lease for *destination*.

        Raises
        ------
        RuntimeError
            If no lease is registered for *destination*.
        """
        entry = self._lookup(destination)
        if entry is None:
            msg = "no stop-commands lease is open for this destination"
            raise RuntimeError(msg)
        return entry

    @staticmethod
    def _validate_release(entry: _DestinationLease) -> None:
        """Reject a release that no live grouped holder owns.

        Raises
        ------
        RuntimeError
            If the entry is retired or has no grouped holder.
        """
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
    ) -> None:
        """Publish the closing block and queued annotations, then retire."""
        operation = "release"
        try:
            write(closing)
            operation = "annotate"
            self._drain_deferred(entry, write)
        except BaseException as error:
            # Whether the release or a later annotation fails, the lease is
            # gone from the runner's point of view and must not be reused;
            # remaining deferred annotations are dropped.
            with entry.state_lock:
                entry.retired = True
            self._remove(entry)
            _lease_log.failed(operation, error, entry)
            raise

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
                if entry.holders:
                    return
            if not entry.lock.acquire(timeout=_LEASE_ACQUIRE_TIMEOUT_S):
                # The queued annotation waits for the holder's final close.
                return
            try:
                with entry.state_lock:
                    if entry.retired:
                        # The retiring close already owns this annotation: it
                        # either drained it or failed and dropped it. Do not
                        # enqueue the same work on a fresh entry.
                        return
                self._drain_deferred(entry, write)
            except BaseException as error:
                with entry.state_lock:
                    entry.retired = True
                self._remove(entry)
                _lease_log.failed("annotate", error, entry)
                raise
            finally:
                entry.lock.release()
            return

    def _drain_deferred(
        self,
        entry: _DestinationLease,
        write: _WriteFrames,
    ) -> None:
        """Publish queued annotations in order, then retire the entry."""
        while True:
            with entry.state_lock:
                if entry.holders:
                    return
                if not entry.deferred:
                    entry.retired = True
                    self._remove(entry)
                    return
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
        if entry is None or not entry.names(destination):
            return None
        return entry

    def _remove(self, entry: _DestinationLease) -> None:
        """Remove *entry* from the registry if it is still the registered one."""
        _lease_log.transition("retire", entry)
        with self._lock:
            if self._entries.get(id(entry.destination)) is entry:
                del self._entries[id(entry.destination)]


_LEASES = _StopCommandLeases()


def _acquire_grouped_lease(
    destination: typ.IO[str],
    token: str,
    *,
    opening: _FrameBlock,
    write: _WriteFrames,
) -> str:
    """Open a grouped lease or join the destination's active one."""
    return _LEASES.acquire(destination, token, opening=opening, write=write)


def _release_grouped_lease(
    destination: typ.IO[str],
    *,
    closing: _FrameBlock,
    annotation: _FrameBlock | None,
    write: _WriteFrames,
) -> None:
    """Release a grouped holder, publishing the frame on the final close."""
    _LEASES.release(
        destination,
        closing=closing,
        annotation=annotation,
        write=write,
    )


def _submit_annotation(
    destination: typ.IO[str],
    *,
    annotation: _FrameBlock,
    write: _WriteFrames,
) -> None:
    """Publish an annotation now, or defer it behind an active lease."""
    _LEASES.annotate(destination, annotation=annotation, write=write)
