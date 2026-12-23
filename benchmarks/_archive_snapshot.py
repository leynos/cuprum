"""Bounded independent snapshot copies and SHA-256 evidence for backups.

Publication preserves each pre-existing destination by copying it into a
private sibling snapshot rather than hard-linking it. Copying is bounded by the
extraction's ``ArchiveLimits`` and uses at most 64 KiB of memory per read, so a
writer holding an old destination descriptor cannot mutate the saved bytes.
Restore copies the snapshot into its restore temporary while hashing the exact
bytes being installed.
"""

from __future__ import annotations

import dataclasses as dc
import hashlib
import stat
import typing as typ

if typ.TYPE_CHECKING:
    import os
    import pathlib as pth

    from benchmarks._archive_limits import ArchiveLimits

#: Largest read or write request used by snapshot and restore copies.
_COPY_CHUNK_BYTES = 64 * 1024


class _SnapshotVerificationError(ValueError):
    """A backup snapshot cannot be shown to hold the recorded bytes."""


class _SnapshotReadError(OSError):
    """Reading a snapshot source failed with an operating-system error."""


@dc.dataclass(frozen=True, slots=True)
class _SnapshotEvidence:
    """Identify the exact bytes and metadata captured in one snapshot."""

    length: int
    sha256: str
    mode: int
    atime_ns: int
    mtime_ns: int


@dc.dataclass(slots=True)
class _SnapshotBudget:
    """Charge logical snapshot bytes against the configured archive limits."""

    limits: ArchiveLimits
    total_bytes: int = 0

    def reserve(self, size: int, *, destination: pth.Path) -> None:
        """Charge *size* bytes before creating a snapshot."""
        if size > self.limits.max_member_bytes:
            msg = (
                f"existing destination {destination} is {size} bytes, exceeding "
                f"the snapshot limit of {self.limits.max_member_bytes} bytes"
            )
            raise ValueError(msg)
        if self.total_bytes + size > self.limits.max_total_bytes:
            msg = (
                f"snapshot bytes exceed the limit of "
                f"{self.limits.max_total_bytes} bytes for {destination}"
            )
            raise ValueError(msg)
        self.total_bytes += size


def _source_stamp(status: os.stat_result) -> tuple[int, ...]:
    """Return the status fields a snapshot copy must not observe changing."""
    return (
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        stat.S_IMODE(status.st_mode),
        status.st_ctime_ns,
    )


def _require_file_unchanged(
    before: os.stat_result,
    after: os.stat_result,
    *,
    path: pth.Path,
    message: str,
) -> None:
    """Reject a file whose identity or metadata moved during a copy."""
    if _source_stamp(before) != _source_stamp(after):
        raise ValueError(message.format(path=path))


def _write_chunk(sink: typ.IO[bytes], chunk: bytes) -> None:
    """Write every byte of *chunk* to *sink*."""
    written = sink.write(chunk)
    if written != len(chunk):
        msg = "snapshot sink accepted a partial write"
        raise OSError(msg)


def _read_chunk(source: typ.IO[bytes], size: int, subject: str) -> bytes:
    """Read from a snapshot source, marking source-read failures distinctly."""
    try:
        return source.read(size)
    except OSError as exc:
        msg = f"{subject} could not be read during copy"
        raise _SnapshotReadError(msg) from exc


def _copy_exact_bytes(
    source: typ.IO[bytes],
    sink: typ.IO[bytes],
    *,
    length: int,
    subject: str,
) -> str:
    """Copy exactly *length* bytes and return the SHA-256 hex digest.

    Returns
    -------
    str
        The hexadecimal SHA-256 digest of the copied bytes.

    Raises
    ------
    ValueError
        If the source ends before *length* bytes or has trailing bytes.
    """
    digest = hashlib.sha256()
    remaining = length
    while remaining:
        chunk = _read_chunk(source, min(_COPY_CHUNK_BYTES, remaining), subject)
        if not chunk:
            msg = f"{subject} changed during copy: short read"
            raise ValueError(msg)
        digest.update(chunk)
        _write_chunk(sink, chunk)
        remaining -= len(chunk)
    if _read_chunk(source, 1, subject):
        msg = f"{subject} changed during copy: unexpected trailing bytes"
        raise ValueError(msg)
    return digest.hexdigest()
