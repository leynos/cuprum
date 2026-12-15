"""The accumulator that spills a captured stream to a temporary file.

This is the one policy whose storage is not the parent heap, so it is the only
one that owns a file and, with it, a cleanup obligation. It carries its own
module because that obligation — creating, appending to, and eventually
removing a file without ever letting a storage failure reach the child path —
is most of what the class does.

The invariant this module exists to hold: **a storage failure is absorbed**.
The accumulator reports it, emits a
:class:`~cuprum.capture_events.CaptureEvent`, and lets the run complete. The
child is still reaped and the caller still receives a result, because a failure
to *retain* output is not a failure of the command that produced it. What the
caller can still read differs by when the failure struck, and both choices
prefer keeping their data:

- A failure to *create* the spill file leaves the stream on the parent heap.
  Nothing was written anywhere else, so buffering continues in memory and the
  caller still reads complete text from ``stdout``/``stderr``; the record
  reports ``storage`` of ``"memory"`` beside ``storage_failed``.
- A failure to *append* after the spill stops accepting new writes and marks
  the capture failed, but bytes accepted before it still reach the file:
  finalization flushes them before a byte-mode read-back. Cleanup still removes
  the file, and ``storage_failed`` tells the caller the retained capture is
  incomplete rather than merely short.

Every filesystem call is made on a worker thread through
:mod:`cuprum._capture_spill_io`, and the calls for one accumulator are
serialized, so the file's contents are the order the child wrote rather than
the order the executor happened to run them in.
"""

from __future__ import annotations

import pathlib
import typing as typ

from cuprum._capture_file_finalize import _SpillFinalize
from cuprum._capture_spill_io import (
    _close_and_unlink_spill,
    _create_published_spill,
    _publish_spill,
    _SpillIo,
)
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum.capture_events import CaptureEvent, CaptureEventCategory
from cuprum.capture_observation import _emit_capture_event

if typ.TYPE_CHECKING:
    from cuprum._capture_decode import _DecodeSettings
    from cuprum._capture_types import CaptureFinal, SpillHandle
    from cuprum.capture_policy import CaptureStreamName, FileBackedCapture

__all__ = [
    "_FileAccumulator",
]


class _FileAccumulator(_SpillFinalize):
    """Keep the stream on the heap, then spill it to a temporary file.

    The parent holds the stream only until it passes ``spill_threshold_bytes``;
    past that point the bytes already buffered are written to a file and every
    later chunk is appended there, so retention stops tracking the child's
    output. A stream that never crosses the threshold finalizes from memory,
    exactly as :class:`~cuprum.capture_policy.FullCapture` would have finalized
    it, so raising the threshold is a memory decision and never changes what
    the caller reads.
    """

    __slots__ = (
        "_buffer",
        "_failed",
        "_file",
        "_flushed_bytes",
        "_handle",
        "_io",
        "_path",
        "_policy",
        "_provisional",
        "_released",
        "_settings",
        "_spilled_bytes",
        "_stream",
        "_total",
    )

    def __init__(
        self,
        *,
        policy: FileBackedCapture,
        stream: CaptureStreamName,
        settings: _DecodeSettings,
    ) -> None:
        """Start an empty capture of *stream* that spills once *policy* allows."""
        self._policy = policy
        self._stream = stream
        self._settings = settings
        # The ordering seam and its worker calls. One per accumulator, so two
        # streams spilling at once do not wait for each other, and one per
        # *file*, so this capture's own calls cannot be reordered.
        self._io = _SpillIo()
        self._buffer: bytearray | None = bytearray()
        self._released = False
        # Whichever type `_create_spill` hands back — the temporary-file wrapper,
        # not the buffered file it forwards to; the two annotations must agree
        # or every assignment between them fails the typechecker.
        self._file: typ.IO[bytes] | None = None
        # One handle for the capture's life, not one per query: the finalized
        # result closes it while teardown may also close it from the sink, and
        # a fresh object each time would give those paths independent flags.
        self._handle: SpillHandle | None = None
        # The same handle while it is still provisional: published so teardown
        # can remove a half-made file, and not yet carrying the caller's keep
        # policy. Cleared by `_promote_provisional_spill` once the prefix has
        # landed.
        self._provisional: SpillHandle | None = None
        self._path: pathlib.Path | None = None
        self._total = 0
        self._spilled_bytes = 0
        # What has reached the file, as opposed to what has been handed to the
        # buffered writer. `_append` defers its flush, so the two diverge until
        # `_flush_before_reading`; a failed flush there reports this count
        # rather than the larger one the writes added up to.
        self._flushed_bytes = 0
        # The *name* of the class behind a storage failure, never the
        # exception: it is reported through an event channel whose consumers
        # treat fields as low-cardinality labels.
        self._failed: str | None = None

    async def absorb(self, chunk: bytes) -> None:
        """Buffer, spill, or append the chunk; ignore it once released."""
        self._total += len(chunk)
        # Before the spill branch: a released accumulator that already spilled
        # would otherwise hand this chunk to `_append`'s closed file.
        if self._released:
            return
        if self._path is not None:
            await self._append(chunk)
            return
        buffered = self._buffer
        if buffered is None:
            return
        buffered.extend(chunk)
        if self._should_spill(len(buffered)):
            await self._spill()

    async def finalize(self) -> CaptureFinal:
        """Render spilled or in-memory bytes, with the record describing them."""
        # Everything this capture handed to a worker has landed by the time
        # each `await` above returned, so both branches read state no worker
        # can still be changing. `absorb` and `finalize` are awaited by the
        # same drain task in order, never concurrently.
        path = self._path
        if path is not None:
            return await self._finalize_spilled(path)
        return self._finalize_buffered()

    async def cleanup(self) -> None:
        """Close this run's spill file, removing it unless the caller kept it."""
        self._released = True
        handle = self._handle
        if handle is not None:
            # ``handle.keep`` rather than the policy: a handle published
            # provisionally, before a spill finished, carries ``keep=False``
            # even under ``keep_file=True``. See :meth:`_spill`.
            await handle.close(remove=not handle.keep)

    def _should_spill(self, buffered: int) -> bool:
        """Whether *buffered* bytes have outgrown the threshold."""
        # A failed spill leaves ``_path`` unset, so the accumulator stays on
        # the heap rather than retrying a broken directory per chunk. Once a
        # spill succeeds ``absorb`` takes the append branch; later failures
        # never ask this predicate again.
        if self._failed is not None:
            return False
        threshold = self._policy.spill_threshold_bytes
        return threshold is None or buffered > threshold

    async def _spill(self) -> None:
        """Move the buffered prefix into a new file and append there after.

        A failure here leaves the stream on the heap, so the caller still reads
        complete text and a read-only directory costs one syscall, not one per
        chunk. The handle is published before the prefix is written, so a
        cancellation during those awaits still leaves teardown a way to remove
        what was created; `_promote_provisional_spill` grants the keep policy
        once the prefix has landed.

        A spill this method does not adopt is released on the way out, whatever
        ended it: a release that ran mid-create, a failed write, or the
        recorded cancellation `_create_published_spill` re-raises after
        adopting. In each case the file exists and nothing else owns it.
        """
        buffered = self._buffer
        if buffered is None:
            return
        try:
            file = await _create_published_spill(
                self._io, self._policy.directory, self._adopt_spill
            )
        except OSError as exc:
            self._fail_storage(exc, CaptureEventCategory.STORAGE_WRITE_FAILED)
            return
        except BaseException:
            await self._release_if_already_released()
            raise
        written = await self._write_prefix(file, buffered)
        if not written:
            return
        self._spilled_bytes = len(buffered)
        self._flushed_bytes = len(buffered)
        self._file = file
        path = pathlib.Path(file.name)
        self._path = path
        self._promote_provisional_spill()
        self._buffer = None
        _emit_capture_event(
            CaptureEvent(
                stream=self._stream,
                category=CaptureEventCategory.SPILLED_TO_FILE,
                spilled_bytes=self._spilled_bytes,
            )
        )

    def _adopt_spill(self, file: typ.IO[bytes]) -> None:
        """Publish *file*'s handle to both slots teardown reads.

        Called from inside the shielded create, before a cancellation can be
        raised; that is why it exists as one callable rather than two
        assignments at the call site.
        """
        handle = _publish_spill(file)
        self._handle = handle
        self._provisional = handle

    def _promote_provisional_spill(self) -> None:
        """Give the published handle the keep policy the spill has now earned."""
        provisional = self._provisional
        if provisional is not None:
            provisional.keep = self._policy.keep_file
            self._provisional = None

    async def _release_spill(self, handle: typ.IO[bytes]) -> None:
        """Close, unlink, and unpublish a spill this accumulator will not keep."""
        await _close_and_unlink_spill(self._io, handle)
        if self._handle is self._provisional:
            self._handle = None
        self._provisional = None

    async def _write_prefix(
        self,
        file: typ.IO[bytes],
        buffered: bytearray,
    ) -> bool:
        """Write and flush the buffered prefix, or release the spill instead.

        Returns
        -------
        bool
            ``True`` once the prefix has landed. ``False`` when the spill was
            released, either because cleanup ran during the create or because
            the write failed; either way the caller has nothing more to do.
        """
        try:
            if self._released:
                # Cleanup ran during the create and saw no handle; release it.
                await self._release_spill(file)
                return False
            # ``bytes`` rather than the live buffer: the worker must see the
            # prefix as it stood when the spill was decided, not whatever a
            # later read appends before the worker is scheduled.
            await self._io.run(file.write, bytes(buffered))
            await self._io.run(file.flush)
        except OSError as exc:
            await self._discard_failed_spill(file, exc)
            return False
        except BaseException:
            await self._release_if_already_released()
            raise
        return True

    async def _release_if_already_released(self) -> None:
        """Release the provisional spill only when cleanup has already run.

        A create that adopted its file and then raised, or a prefix write that
        was cancelled, leaves the handle published for `cleanup` to remove —
        which is the contract when cleanup has not run. When it *has* run, it
        saw no handle and will not look again, so the spill is released here.
        """
        if self._released:
            await self._release_unadopted_spill()

    async def _release_unadopted_spill(self) -> None:
        """Release the provisional spill this accumulator has no owner for.

        Reached when `_spill` ends without adopting its file: the create raised
        the cancellation it recorded after adopting, or the prefix write was
        cancelled. `SpillHandle.close` sets its ``closed`` flag before awaiting
        the file close, so a second cancellation landing inside that await would
        skip the unlink and leave a closed file on disk with no reference to it.
        The close-and-unlink is therefore shielded: a cancellation arriving
        during it is re-raised only once both steps have finished. `close` is
        idempotent, so a cleanup that reached the handle first makes this a
        no-op.
        """
        provisional = self._provisional
        if provisional is None:
            return
        self._provisional = None
        if self._handle is provisional:
            self._handle = None
        await _shielded_cleanup(provisional.close(remove=True))

    async def _discard_failed_spill(
        self,
        handle: typ.IO[bytes],
        exc: OSError,
    ) -> None:
        """Remove a spill file that never took the prefix, and stop retrying."""
        await self._release_spill(handle)
        self._fail_storage(exc, CaptureEventCategory.STORAGE_WRITE_FAILED)

    def _fail_storage(
        self,
        exc: OSError,
        category: CaptureEventCategory,
    ) -> None:
        """Record a failed storage call and report it against the stream.

        One emitter for both halves of the storage contract — a spill that never
        took the prefix and an append that stopped halfway — because what the
        channel reports is the same either way: which stream, which call
        failed, how much the child had written, and how much had reached the
        file. ``spilled_bytes`` is zero before the transition, so the one body
        states the same fact for both.

        Reporting is also where the failure is absorbed. The caller continues
        down whichever recovery applies; this method never raises, because a
        failure to *retain* output must not become a failure of the command.
        """
        self._failed = type(exc).__name__
        _emit_capture_event(
            CaptureEvent(
                stream=self._stream,
                category=category,
                total_bytes=self._total,
                spilled_bytes=self._spilled_bytes,
                error_type=self._failed,
            )
        )

    async def _append(self, chunk: bytes) -> None:
        """Append one chunk to the spill file, absorbing a write failure.

        The write is all this does; the flush is deferred to
        :meth:`_flush_before_reading`. Nothing reads the file before
        finalization and the handle's own close flushes whatever is left, so a
        flush per chunk would buy nothing and cost a worker round trip per
        read. Running the write off the loop is the whole point of
        :class:`~cuprum._capture_spill_io._SpillIo`: the drain waits for it,
        but the loop stays free to read the child's other stream, honour the
        deadline, and deliver a cancellation.
        """
        if self._failed is not None:
            return
        file = self._file
        if file is None:
            return
        try:
            await self._io.run(file.write, chunk)
        except OSError as exc:
            self._fail_storage(exc, CaptureEventCategory.STORAGE_WRITE_FAILED)
            return
        self._spilled_bytes += len(chunk)
