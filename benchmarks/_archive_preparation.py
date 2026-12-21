"""Destination-local backup preparation for benchmark artefact publication.

A backup is prepared beside each existing destination so a later atomic
restore stays on the destination's filesystem. Each backup is validated against
the version observed by the publication preflight, flushed before the first
replacement, and recorded before a failure can strand it.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import _sync_directories
from benchmarks._archive_state import _FileSignature, _PublishRecord

_COPY_CHUNK_BYTES = 64 * 1024
_TEMP_ATTEMPTS = 8

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def require_file_destination(destination: pth.Path) -> None:
    """Reject an existing destination entry that is not a regular file.

    The publication preflight checks each destination, but the transaction
    backs up afterwards, and the two steps are separate system calls. A writer
    that swaps in a FIFO, socket, device, directory, or symlink in between
    would otherwise be linked and read as a backup, and reading a FIFO blocks
    indefinitely, so the type is rechecked immediately before the backup.

    Raises
    ------
    ValueError
        If the destination exists and is not a regular file.
    OSError
        If the destination cannot be inspected.
    """  # ruff: ignore[docstring-extraneous-exception] - the caller surfaces this.
    try:
        mode = destination.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        msg = f"extraction destination is not a regular file: {destination}"
        raise ValueError(msg)


def _open_exclusive(path: pth.Path) -> typ.IO[bytes]:
    """Create *path* exclusively with owner-only permissions.

    A failure after creation removes the file, so a caller never has to
    record a partial temporary before the sink is usable.

    Returns
    -------
    typing.IO[bytes]
        The binary sink for the newly created file.
    """
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        return os.fdopen(descriptor, "wb")
    except BaseException:
        _discard_failed_temporary(path, descriptor)
        raise


def _discard_failed_temporary(path: pth.Path, descriptor: int) -> None:
    """Close *descriptor* and remove a partial file after a failed open."""
    with suppress(OSError):
        os.close(descriptor)
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _apply_mode(path: pth.Path, descriptor: int, mode: int) -> None:
    """Apply *mode* to the open file, with a path fallback on Windows."""
    if os.name == "nt":
        path.chmod(mode)
    else:
        os.fchmod(descriptor, mode)


def apply_source_metadata(
    path: pth.Path,
    descriptor: int,
    source_stat: os.stat_result,
) -> None:
    """Apply *source_stat*'s mode and times to the open file at *path*."""
    _apply_mode(path, descriptor, stat.S_IMODE(source_stat.st_mode))
    times = (source_stat.st_atime_ns, source_stat.st_mtime_ns)
    if os.name == "nt":
        os.utime(path, ns=times)
    else:
        os.utime(descriptor, ns=times)


def _require_backup_matches(
    destination: pth.Path,
    backup: pth.Path,
    expected: _FileSignature | None,
) -> None:
    """Reject a backup that captured a different version of the destination.

    Raises
    ------
    ValueError
        If the backup's content identity does not match the destination
        observed during preparation.
    """
    if expected is None:
        return
    file_stat = backup.stat()
    actual = _FileSignature(
        file_stat.st_ino,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        stat.S_IMODE(file_stat.st_mode),
    )
    matches = (
        actual.size == expected.size
        and actual.mtime_ns == expected.mtime_ns
        and actual.mode == expected.mode
    )
    # A copied backup has its own inode; only a hard link must share it.
    if file_stat.st_nlink > 1:
        matches = matches and actual.inode == expected.inode
    if not matches:
        msg = f"destination changed while it was being backed up: {destination}"
        raise ValueError(msg)


def _require_copied_source(
    destination: pth.Path,
    source_stat: os.stat_result,
    expected: _FileSignature | None,
) -> None:
    """Reject a copy whose opened source is not the recorded original.

    The copy opens the destination by path, so the window between recording
    the signature and opening the file can admit a replacement. Comparing the
    opened descriptor's identity closes that window: a copied backup can only
    claim to preserve the version observed during preparation.

    Raises
    ------
    ValueError
        If the opened source does not match the recorded original.
    """
    if expected is None:
        return
    actual = _FileSignature(
        source_stat.st_ino,
        source_stat.st_size,
        source_stat.st_mtime_ns,
        stat.S_IMODE(source_stat.st_mode),
    )
    if actual != expected:
        msg = f"destination changed while it was being backed up: {destination}"
        raise ValueError(msg)


def _copy_to_backup(
    destination: pth.Path,
    backup: pth.Path,
    *,
    on_created: cabc.Callable[[], None],
    expected: _FileSignature | None,
) -> None:
    """Copy, complete, and fsync one backup after claiming its name."""
    sink = _open_exclusive(backup)
    try:
        on_created()
        with sink, destination.open("rb") as source:
            source_stat = os.fstat(source.fileno())
            _require_copied_source(destination, source_stat, expected)
            shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
            sink.flush()
            # Apply the metadata read from the open source, so a path that
            # changes underneath the copy cannot contribute its mode or time.
            apply_source_metadata(backup, sink.fileno(), source_stat)
            os.fsync(sink.fileno())
    except BaseException:
        with suppress(OSError):
            backup.unlink(missing_ok=True)
        raise


def _copy_destination(
    destination: pth.Path,
    backup: pth.Path,
    *,
    on_created: cabc.Callable[[], None],
    expected: _FileSignature | None,
) -> None:
    """Copy *destination* to *backup* with bounded memory and metadata."""
    try:
        _copy_to_backup(
            destination,
            backup,
            on_created=on_created,
            expected=expected,
        )
    except OSError as exc:
        msg = f"cannot preserve existing destination {destination}: copy failed"
        raise ValueError(msg) from exc


def _link_destination(
    destination: pth.Path,
    backup: pth.Path,
    *,
    on_created: cabc.Callable[[], None],
    expected: _FileSignature | None,
) -> None:
    """Hard-link *destination* to *backup*, or copy where unsupported."""
    try:
        os.link(destination, backup)
    except OSError:
        _copy_destination(
            destination,
            backup,
            on_created=on_created,
            expected=expected,
        )
    else:
        on_created()


def _sibling_path(destination: pth.Path, suffix: str) -> pth.Path:
    """Return an unused temporary path beside *destination*.

    Returns
    -------
    pathlib.Path
        A path in the destination's own directory that does not exist yet.

    Raises
    ------
    ValueError
        If no unused name could be found within the attempt budget.
    """
    for _ in range(_TEMP_ATTEMPTS):
        candidate = _random_sibling(destination, suffix)
        if not candidate.exists():
            return candidate
    msg = f"cannot create a temporary path beside {destination}"
    raise ValueError(msg)


def _random_sibling(destination: pth.Path, suffix: str) -> pth.Path:
    """Return one random sibling path, whether or not it is free."""
    name = f".cuprum-{secrets.token_hex(8)}{suffix}"
    return destination.parent / name


def sibling_candidate_factory(
    destination: pth.Path,
    suffix: str,
) -> cabc.Callable[[], pth.Path]:
    """Return a source of random sibling paths, one per call.

    A caller that must retry a name collision needs a fresh candidate for each
    attempt, but the naming policy stays here so every temporary carries the
    same prefix and a caller never invents one.

    Returns
    -------
    collections.abc.Callable[[], pathlib.Path]
        A source that yields a fresh candidate path on each call.
    """

    def candidate() -> pth.Path:
        """Return one fresh candidate path."""
        return _random_sibling(destination, suffix)

    return candidate


def _sync_file(path: pth.Path) -> None:
    """Sync a backup's inode, skipping platforms without read-fd flushing."""
    if os.name == "nt":
        return
    with path.open("rb") as source:
        os.fsync(source.fileno())


def _prepare_backup(destination: pth.Path, *, record: _PublishRecord) -> None:
    """Create and validate a destination-local backup when one is needed.

    A destination with no recorded signature is new, so nothing is taken.

    Raises
    ------
    ValueError
        If the destination changed while it was being backed up, or the copy
        could not be completed.
    OSError
        If the backup cannot be created or flushed.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these errors.
    expected = record.expected.get(destination)
    if expected is None:
        return
    backup = _sibling_path(destination, ".backup")

    def claim() -> None:
        """Claim the backup path only after this run has created it."""
        record.backups[destination] = backup

    try:
        _link_destination(
            destination,
            backup,
            on_created=claim,
            expected=expected,
        )
    except BaseException:
        # A partially copied backup stays registered so cleanup can retry; an
        # unclaimed candidate is never recorded in the first place.
        if destination not in record.backups or not backup.exists():
            record.backups.pop(destination, None)
        raise
    _require_backup_matches(destination, backup, expected)
    _sync_file(backup)


def prepare_backups(
    destinations: cabc.Iterable[pth.Path],
    *,
    record: _PublishRecord,
) -> None:
    """Prepare a destination-local backup for every replaced destination.

    The caller must have recorded each destination's existing signature in
    ``record.expected``; a destination with no recorded signature is new, so
    it needs no backup. A backup taken after every preflight check also
    captures the version that preflight accepted, rather than one the caller
    accepted and a later check re-observed.

    Parameters
    ----------
    destinations : collections.abc.Iterable[pathlib.Path]
        Destinations about to be replaced, in publication order.
    record : _PublishRecord
        Publication record receiving the confirmed backups.

    Raises
    ------
    ValueError
        If a destination changed while it was being backed up.
    OSError
        If a backup cannot be created, flushed, or made durable.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these errors.
    for destination in destinations:
        _prepare_backup(destination, record=record)
    _sync_directories({backup.parent for backup in record.backups.values()})
