"""Bounded decompression of GitHub Actions artefact archive members.

Only STORED and DEFLATE members are accepted. DEFLATE is expanded with
``zlib.decompressobj`` using bounded input and output chunks, so a member that
declares a small size but expands further is rejected at the first byte beyond
its declaration rather than allocating the full expansion.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
import zipfile
import zlib

if typ.TYPE_CHECKING:
    from benchmarks._archive_limits import ExpansionBudget

    class _Decompressor(typ.Protocol):
        """Minimal structural type for ``zlib.decompressobj``."""

        @property
        def eof(self) -> bool:
            """Whether the compressed stream ended."""
            ...

        @property
        def unused_data(self) -> bytes:
            """Bytes following the compressed stream, if any."""
            ...

        @property
        def unconsumed_tail(self) -> bytes:
            """Input not consumed because the output buffer was capped."""
            ...

        def decompress(
            self,
            data: bytes | memoryview,
            /,
            max_length: int = 0,
        ) -> bytes:
            """Return at most *max_length* decompressed bytes."""
            ...

    class _BinarySink(typ.Protocol):
        """Minimal writable binary sink accepted by the streamer."""

        def write(self, chunk: bytes, /) -> int:
            """Write *chunk* and return the number of bytes written."""
            ...


_STREAM_CHUNK_BYTES = 64 * 1024
_DEFLATE_WBITS = -zlib.MAX_WBITS


def _new_decompressor(wbits: int) -> _Decompressor:
    """Create a decompressor through the extractor's own seam."""
    return zlib.decompressobj(wbits)


@dc.dataclass(slots=True)
class _MemberWrite:
    """Write a member's decompressed bytes while enforcing its declaration."""

    member: zipfile.ZipInfo
    sink: _BinarySink
    budget: ExpansionBudget
    written: int = 0
    crc: int = 0

    def write(self, chunk: bytes) -> None:
        """Charge and write one chunk, rejecting growth past the declaration."""
        new_size = self.written + len(chunk)
        if new_size > self.member.file_size:
            msg = (
                f"archive member {self.member.filename!r} expands beyond its "
                f"declared {self.member.file_size} bytes"
            )
            raise zipfile.BadZipFile(msg)
        # Extraction pre-checks bound declared sizes by the same ceilings, so
        # these charges normally accept every chunk there. Keeping them makes
        # direct users of the streaming API bounded even when declarations are
        # bypassed, and they reject an understated expansion before publication.
        self.budget.consume(
            member_name=self.member.filename,
            member_bytes=new_size,
            chunk_bytes=len(chunk),
        )
        offset = 0
        while offset < len(chunk):
            accepted = self.sink.write(chunk[offset:])
            if accepted <= 0:
                msg = f"archive member {self.member.filename!r} sink accepted no data"
                raise zipfile.BadZipFile(msg)
            offset += accepted
        self.written = new_size
        self.crc = zlib.crc32(chunk, self.crc)

    def finish(self) -> None:
        """Reject a member whose observed size or CRC misses its declaration."""
        if self.written != self.member.file_size:
            msg = (
                f"archive member {self.member.filename!r} expands to "
                f"{self.written} bytes, not its declared "
                f"{self.member.file_size}"
            )
            raise zipfile.BadZipFile(msg)
        if self.crc != self.member.CRC:
            msg = f"archive member {self.member.filename!r} has a bad CRC"
            raise zipfile.BadZipFile(msg)

    def max_next_chunk(self) -> int:
        """Return the largest output that can still be accepted, plus one."""
        remaining = min(
            self.member.file_size - self.written,
            self.budget.limits.max_member_bytes - self.written,
            self.budget.limits.max_total_bytes - self.budget.total_bytes,
        )
        return min(max(remaining, 0) + 1, _STREAM_CHUNK_BYTES)


def _stream_stored_member(compressed: memoryview, write: _MemberWrite) -> None:
    """Stream a STORED member in bounded chunks."""
    if len(compressed) != write.member.file_size:
        msg = f"archive member {write.member.filename!r} has inconsistent STORED sizes"
        raise zipfile.BadZipFile(msg)
    for offset in range(0, len(compressed), _STREAM_CHUNK_BYTES):
        write.write(bytes(compressed[offset : offset + _STREAM_CHUNK_BYTES]))


def _decompress(
    decompressor: _Decompressor,
    data: bytes | memoryview,
    limit: int,
    member: zipfile.ZipInfo,
) -> bytes:
    """Decompress one bounded step, translating zlib failures."""
    try:
        return decompressor.decompress(data, limit)
    except zlib.error as exc:
        msg = f"archive member {member.filename!r} has invalid DEFLATE data"
        raise zipfile.BadZipFile(msg) from exc


def _drain_deflate(
    decompressor: _Decompressor,
    pending: bytes | memoryview,
    write: _MemberWrite,
) -> None:
    """Drain one bounded input chunk, including buffered output."""
    while pending and not decompressor.eof:
        limit = write.max_next_chunk()
        output = _decompress(decompressor, pending, limit, write.member)
        pending = decompressor.unconsumed_tail
        write.write(output)
        while len(output) == limit and not decompressor.eof:
            limit = write.max_next_chunk()
            output = _decompress(decompressor, pending, limit, write.member)
            pending = decompressor.unconsumed_tail
            write.write(output)


def _require_deflate_complete(
    decompressor: _Decompressor,
    member: zipfile.ZipInfo,
    *,
    unread_bytes: int,
) -> None:
    """Reject a truncated stream or one with unread compressed data."""
    has_trailing = bool(unread_bytes or decompressor.unused_data)
    if has_trailing or not decompressor.eof:
        msg = (
            f"archive member {member.filename!r} has a truncated or trailing "
            "DEFLATE stream"
        )
        raise zipfile.BadZipFile(msg)


def _stream_deflate_member(compressed: memoryview, write: _MemberWrite) -> None:
    """Decompress a DEFLATE member with bounded input and output chunks."""
    decompressor = _new_decompressor(_DEFLATE_WBITS)
    cursor = 0
    while cursor < len(compressed) and not decompressor.eof:
        chunk = compressed[cursor : cursor + _STREAM_CHUNK_BYTES]
        cursor += len(chunk)
        _drain_deflate(decompressor, chunk, write)
    _require_deflate_complete(
        decompressor,
        write.member,
        unread_bytes=len(compressed) - cursor,
    )


def stream_member_to_disk(
    compressed: memoryview,
    member: zipfile.ZipInfo,
    sink: _BinarySink,
    budget: ExpansionBudget,
) -> None:
    """Stream one archive member's compressed data into *sink*.

    The member's compression method and flags must already have passed
    :func:`benchmarks._archive_members.require_supported_compression`, and
    *compressed* must be the bounded view returned by
    :func:`benchmarks._archive_members.member_data`. A failure may leave bytes
    written so far in *sink*; the caller owns cleanup of that partial output.

    Parameters
    ----------
    compressed : memoryview
        Bounded view of the member's compressed data.
    member : zipfile.ZipInfo
        Central-directory record whose declaration bounds the stream.
    sink : _BinarySink
        Writable sink that receives the decompressed bytes.
    budget : ExpansionBudget
        Shared counters enforcing the per-member and aggregate ceilings.

    Raises
    ------
    ValueError
        If the member exceeds its expanded-byte budget.
    zipfile.BadZipFile
        If the size, CRC, or DEFLATE stream does not match the declaration.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    write = _MemberWrite(member=member, sink=sink, budget=budget)
    if member.compress_type == zipfile.ZIP_STORED:
        _stream_stored_member(compressed, write)
    else:
        _stream_deflate_member(compressed, write)
    write.finish()
