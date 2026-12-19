"""Rendering a built capture into the value the caller reads.

A file-backed capture is either still on the heap or spilled to a file, and
the two produce the same `CaptureFinal` shape with a different payload and a
different `CapturedStream`. This mixin is the read-back half of
`_FileAccumulator`: it opens and reads a spill after a single flush, and it
never mutates the spill's ownership, so it can run while the result is being
assembled without racing the teardown that closes the file.

`_FileAccumulator` supplies the attributes this reads; they are declared here
so the mixin type-checks on its own.
"""

from __future__ import annotations

import abc
import typing as typ

from cuprum._capture_decode import _DecodeSettings, _render
from cuprum._capture_types import CaptureFinal, SpillHandle
from cuprum.capture_events import CaptureEventCategory
from cuprum.capture_policy import (
    CapturedStream,
    CaptureStreamName,
    FileBackedCapture,
    policy_kind,
)

if typ.TYPE_CHECKING:
    import pathlib

    from cuprum._capture_spill_io import _SpillIo

__all__ = ["_SpillFinalize"]


class _SpillFinalize(abc.ABC):
    """Render a spilled or buffered capture, owning neither's cleanup.

    An abstract base rather than a plain mixin: ``_fail_storage`` is the seam
    every storage failure reports through, so a subclass that forgot it must
    fail at construction rather than at the first failed write. This base
    declares the slots its own methods read so a concrete subclass adds only
    the storage it introduces, and every accumulator instance stays free of a
    ``__dict__``.
    """

    __slots__ = (
        "_buffer",
        "_failed",
        "_file",
        "_flushed_bytes",
        "_handle",
        "_io",
        "_policy",
        "_settings",
        "_spilled_bytes",
        "_stream",
        "_total",
    )

    _buffer: bytearray | None
    _failed: str | None
    _file: typ.IO[bytes] | None
    _flushed_bytes: int
    _handle: SpillHandle | None
    _io: _SpillIo
    _policy: FileBackedCapture
    _settings: _DecodeSettings
    _spilled_bytes: int
    _stream: CaptureStreamName
    _total: int

    @abc.abstractmethod
    def _fail_storage(
        self,
        exc: OSError,
        category: CaptureEventCategory,
    ) -> None:
        """Record a failed storage call against the stream.

        `_FileAccumulator` implements this; the mixin declares it because its
        own read-back and flush report their failures through it.
        """

    async def _read_back(self, path: pathlib.Path) -> bytes | None:
        """Return the spill file's bytes, or ``None`` when they cannot be read.

        A byte-exact run asked for the child's own bytes, and a spilled capture
        is the only way to hand back a stream the parent never held whole.
        Reading it does not consume the file, which still outlives the run when
        a policy kept it — and which the caller may, as the documented owner,
        have already read and removed. Because this runs while the result is
        being built, an unreadable file is absorbed here as every other storage
        call is: the record reports ``storage_failed`` and the caller gets the
        path it was pointed at, rather than an exception where a result belongs.

        Returns
        -------
        bytes | None
            The file's contents, or ``None`` when the read failed.
        """
        try:
            return await self._io.run(path.read_bytes)
        except OSError as exc:
            self._fail_storage(exc, CaptureEventCategory.STORAGE_READ_FAILED)
            return None

    def _finalize_buffered(self) -> CaptureFinal:
        """Render a capture that never spilled, as a full capture would."""
        buffered = self._buffer
        retained = b"" if buffered is None else bytes(buffered)
        return CaptureFinal(
            payload=_render(retained, self._settings),
            capture=CapturedStream(
                stream=self._stream,
                policy=policy_kind(self._policy),
                total_bytes=self._total,
                storage_failed=self._failed is not None,
            ),
        )

    async def _flush_before_reading(self) -> None:
        """Flush once, so a read-back sees every byte that was written.

        ``_append`` does not flush per chunk, so this one flush must happen
        even after a failed append: bytes accepted before that failure are
        still buffered, and the byte-mode read-back opens the path separately,
        so skipping it would hide them. A failure is still reported under
        :attr:`~cuprum.capture_events.CaptureEventCategory.STORAGE_FLUSH_FAILED`
        only when no earlier failure explains the capture, and is never raised.
        """
        file = self._file
        if file is None:
            return
        try:
            await self._io.run(file.flush)
        except OSError as exc:
            # The writes since the last flush never reached the file; report
            # the count that did, not every byte handed to ``write``.
            self._spilled_bytes = self._flushed_bytes
            if self._failed is None:
                self._fail_storage(exc, CaptureEventCategory.STORAGE_FLUSH_FAILED)
            return
        self._flushed_bytes = self._spilled_bytes

    async def _finalize_spilled(self, path: pathlib.Path) -> CaptureFinal:
        """Report the spill file in place of text, or its bytes in byte mode."""
        await self._flush_before_reading()
        payload = await self._read_back(path) if self._settings.capture_bytes else None
        handle = self._handle
        return CaptureFinal(
            payload=payload,
            capture=CapturedStream(
                stream=self._stream,
                policy=policy_kind(self._policy),
                total_bytes=self._total,
                storage="file",
                path=path,
                # ``handle is not None`` would be true for every spill, which
                # is not what the field means: a kept file is handed to the
                # caller, so this run is no longer the one that must remove it.
                owned=handle is not None and handle.owned,
                storage_failed=self._failed is not None,
            ),
            handle=handle,
        )
