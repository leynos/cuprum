"""One stop-commands lease per runner-visible output destination.

GitHub Actions keeps one stop-commands state per workflow step's command
processor, shared by its stdout and stderr. Overlapping grouped sessions on
one destination share one lease: the first opens the group and stop command,
later sessions join without writing, and only the last close releases it.
Failure annotations are deferred while the lease is active; an annotation-only
close that cannot acquire the lock within its bound hands the annotation to a
daemon retry.

Entries are keyed by destination identity and hold a strong reference, so a
live key cannot be reused. A module-level lock guards lookup and insertion;
each destination's lock serializes state transitions and frame writes.
Cooperating sessions never interleave a block; a bypassing writer still can.

A grouped session that never closes keeps its lease open. That is deliberate
fail-closed behaviour: releasing it on that session's behalf would let child
output be interpreted as workflow commands again.
"""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import logging
import threading
import typing as typ

_LOGGER = logging.getLogger(__name__)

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

    __slots__ = ("deferred", "destination", "holders", "lock", "retired", "token")

    def __init__(self, destination: typ.IO[str]) -> None:
        """Record the destination and start an unheld lease."""
        self.destination = destination
        # Serializes state transitions and frame writes for this destination.
        self.lock = threading.Lock()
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
                if entry.retired:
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
                return entry.token
            entry.token = token
            try:
                write(opening)
            except BaseException:
                # A partial opening cannot be closed safely, so retire the
                # entry and let the next session start a fresh lease.
                entry.retired = True
                self._remove(entry)
                raise
            entry.holders = 1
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
                entry.deferred.append(annotation)
            if entry.holders:
                return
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
        """
        if not entry.lock.acquire(timeout=_LEASE_ACQUIRE_TIMEOUT_S):
            msg = "the destination's lease is still publishing a frame"
            raise TimeoutError(msg)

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
        if entry.retired:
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
        """Publish the closing block and deferred annotations, then retire."""
        try:
            write(closing)
            for block in entry.deferred:
                write(block)
        finally:
            # Whether the release or a later annotation fails, the lease is
            # gone from the runner's point of view and must not be reused;
            # remaining deferred annotations are dropped.
            entry.retired = True
            self._remove(entry)

    def annotate(
        self,
        destination: typ.IO[str],
        *,
        annotation: _FrameBlock,
        write: _WriteFrames,
    ) -> None:
        """Publish an annotation now, defer it behind a lease, or retry it."""
        try:
            with self._locked_entry(destination) as entry:
                self._annotate_locked(entry, annotation, write)
        except TimeoutError:
            # An annotation must not be lost because another close is still
            # publishing; a daemon waits for the lock and publishes it then.
            _LOGGER.warning(
                "github_actions_annotation_retry_scheduled",
                extra={"cuprum_operation": "retry_annotation"},
            )
            self._retry_annotation(destination, annotation=annotation, write=write)

    def _annotate_locked(
        self,
        entry: _DestinationLease,
        annotation: _FrameBlock,
        write: _WriteFrames,
    ) -> None:
        """Publish or defer the annotation while the entry lock is held."""
        if entry.holders:
            entry.deferred.append(annotation)
            return
        try:
            write(annotation)
        finally:
            entry.retired = True
            self._remove(entry)

    def _retry_annotation(
        self,
        destination: typ.IO[str],
        *,
        annotation: _FrameBlock,
        write: _WriteFrames,
    ) -> None:
        """Publish a contended annotation once the destination lock frees."""

        def retry() -> None:
            """Publish the annotation with a blocking lock acquisition."""
            try:
                self._annotate_blocking(
                    destination,
                    annotation=annotation,
                    write=write,
                )
            except BaseException as error:  # ruff: ignore[blind-except] - daemon boundary
                _LOGGER.warning(
                    "github_actions_annotation_retry_failed",
                    extra={
                        "cuprum_operation": "retry_annotation",
                        "cuprum_error_type": type(error).__name__,
                    },
                )

        threading.Thread(
            target=retry,
            name="cuprum-gha-annotation",
            daemon=True,
        ).start()

    def _annotate_blocking(
        self,
        destination: typ.IO[str],
        *,
        annotation: _FrameBlock,
        write: _WriteFrames,
    ) -> None:
        """Publish or defer an annotation while waiting for the destination lock."""
        while True:
            entry = self._entry_for(destination)
            entry.lock.acquire()
            try:
                if entry.retired:
                    continue
                self._annotate_locked(entry, annotation, write)
                return
            finally:
                entry.lock.release()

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
