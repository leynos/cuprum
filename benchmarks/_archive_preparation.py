"""Destination-local preparation for benchmark artefact publication.

Payloads and backups are prepared beside each destination so a later atomic
rename stays on the destination's filesystem. Preparation records every
temporary and created directory before a failure can strand it, validates that
a backup captured the version observed during preparation, and flushes the
prepared data before publication.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import _sync_directory, missing_directories
from benchmarks._archive_manifests import write_backup_manifest
from benchmarks._archive_state import (
    _file_signature,
    _FileSignature,
    _PublishProgress,
)

_COPY_CHUNK_BYTES = 64 * 1024
_TEMP_ATTEMPTS = 8

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _require_file_destination(destination: pth.Path) -> None:
    """Reject an existing destination entry that is not a regular file."""
    try:
        mode = destination.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        msg = f"extraction destination is not a regular file: {destination}"
        raise ValueError(msg)


def _discard_failed_temporary(path: pth.Path, descriptor: int) -> None:
    """Close *descriptor* and remove a partial file after a failed open."""
    with suppress(OSError):
        os.close(descriptor)
    with suppress(OSError):
        path.unlink(missing_ok=True)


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


def _apply_mode(path: pth.Path, descriptor: int, mode: int) -> None:
    """Apply *mode* to the open file, with a path fallback on Windows."""
    if os.name == "nt":
        path.chmod(mode)
    else:
        os.fchmod(descriptor, mode)


def _apply_metadata(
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
            _apply_metadata(backup, sink.fileno(), source_stat)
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
    """Return an unused temporary path beside *destination*."""
    for _ in range(_TEMP_ATTEMPTS):
        candidate = destination.parent / (f".cuprum-{secrets.token_hex(8)}{suffix}")
        if not candidate.exists():
            return candidate
    msg = f"cannot create a temporary path beside {destination}"
    raise ValueError(msg)


def _create_directory(path: pth.Path, *, progress: _PublishProgress) -> None:
    """Create one directory, claiming it only when this run created it."""
    try:
        path.mkdir()
    except FileExistsError:
        if not path.is_dir():
            raise
    else:
        progress.created.add(path)


def _create_directories(
    directory: pth.Path,
    *,
    output_root: pth.Path,
    progress: _PublishProgress,
) -> None:
    """Create missing ancestors individually, recording only this run's own."""
    missing = missing_directories(directory, output_root=output_root)
    for path in sorted(missing, key=lambda candidate: len(candidate.parts)):
        _create_directory(path, progress=progress)


def _prepare_payload(
    destination: pth.Path,
    staged: pth.Path,
    *,
    output_root: pth.Path,
    progress: _PublishProgress,
) -> None:
    """Copy *staged* to a temporary file on the destination filesystem."""
    _create_directories(
        destination.parent,
        output_root=output_root,
        progress=progress,
    )
    # TODO(#787): reject a destination whose parent now resolves outside root.
    expected = _file_signature(destination, follow_symlinks=False)
    progress.expected[destination] = expected
    temporary = _sibling_path(destination, ".payload")
    try:
        # A new destination keeps the staged payload's umask-derived mode; an
        # existing destination keeps the permissions observed in *expected*.
        mode = (
            stat.S_IMODE(staged.stat().st_mode) if expected is None else expected.mode
        )
        # Record the temporary only once it exists; `_open_exclusive` removes
        # its own partial file if the binary sink cannot be opened.
        sink = _open_exclusive(temporary)
        progress.prepared[destination] = temporary
        with sink, staged.open("rb") as source:
            shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
            _apply_mode(temporary, sink.fileno(), mode)
            sink.flush()
            os.fsync(sink.fileno())
    except OSError as exc:
        msg = f"cannot prepare the payload for {destination}"
        raise ValueError(msg) from exc


def _sync_file(path: pth.Path) -> None:
    """Sync a backup's inode, skipping platforms without read-fd flushing."""
    if os.name == "nt":
        return
    with path.open("rb") as source:
        os.fsync(source.fileno())


def _prepare_backup(destination: pth.Path, *, progress: _PublishProgress) -> None:
    """Create and validate a destination-local backup when one is needed."""
    expected = progress.expected.get(destination)
    if expected is None:
        return
    backup = _sibling_path(destination, ".backup")

    def record() -> None:
        """Claim the backup path only after this run has created it."""
        progress.backups[destination] = backup

    try:
        _link_destination(
            destination,
            backup,
            on_created=record,
            expected=expected,
        )
    except BaseException:
        # A partially copied backup stays registered so cleanup can retry; an
        # unclaimed candidate is never recorded in the first place.
        if destination not in progress.backups or not backup.exists():
            progress.backups.pop(destination, None)
        raise
    _require_backup_matches(destination, backup, expected)
    _sync_file(backup)


def _prepare_outputs(
    outputs: cabc.Mapping[pth.Path, pth.Path],
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
    progress: _PublishProgress,
) -> None:
    """Prepare destination-local payloads and backups before publishing."""
    for destination, staged in outputs.items():
        _require_file_destination(destination)
        _prepare_payload(
            destination,
            staged,
            output_root=output_root,
            progress=progress,
        )
        _prepare_backup(destination, progress=progress)
    for directory in {backup.parent for backup in progress.backups.values()}:
        _sync_directory(directory)
    write_backup_manifest(
        progress.backups,
        staging_dir=staging_dir,
        output_root=output_root,
    )
