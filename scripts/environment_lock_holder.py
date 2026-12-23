"""Read and write the lock file's holder record.

The record holds the newest owner first and keeps the adopting ancestry of
live owners, so a parent or sibling marker still matches after a descendant
adopted the lock descriptor. Updates are serialized with a byte-range metadata
lock beyond the primary lock byte, and dead owners are pruned before the live
ancestry is capped. Only the standard library is imported, so the module loads
before the protected environment exists.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import enum
import importlib
import os
import pathlib as pth
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = (
    "HolderState",
    "HolderStatus",
    "append_holder",
    "describe_holder",
    "holder_pid",
    "holder_pids",
    "read_holder",
    "write_holder",
)

#: Upper bound for the holder record read from the lock file.
_HOLDER_LIMIT = 4096

#: Longest program name written to the lock file.
_HOLDER_LABEL_LIMIT = 200

#: How many live adopting owners the record keeps; 400 pids fit the read
#: bound, and a deeper live tree is beyond the supported entrypoints.
_HOLDER_LINEAGE_LIMIT = 400

#: Upper bound for one metadata-lock acquisition, in seconds.
_METADATA_LOCK_TIMEOUT = 1.0

#: Interval between metadata-lock attempts, in seconds.
_METADATA_LOCK_POLL = 0.01

#: Byte zero carries the byte-range lock on Windows; metadata starts after it.
_HOLDER_OFFSET = 1


def _holder_label(command: cabc.Sequence[str]) -> str:
    """Return the guarded program's name, never its argument values."""
    if not command:
        return ""
    return pth.Path(command[0]).name[:_HOLDER_LABEL_LIMIT]


def _pid_alive(pid: int) -> bool:
    """Return whether a recorded owner still exists, conservatively."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _merged_lineage(previous: cabc.Sequence[int], newest: int) -> tuple[int, ...]:
    """Return a deduplicated, live-only ancestry with *newest* first."""
    lineage: list[int] = [newest]
    for pid in previous:
        if pid == newest or pid in lineage:
            continue
        if not _pid_alive(pid):
            continue
        lineage.append(pid)
        if len(lineage) >= _HOLDER_LINEAGE_LIMIT:
            break
    return tuple(lineage)


@contextlib.contextmanager
def _metadata_lock(fd: int) -> cabc.Generator[bool, None, None]:
    """Serialize record access, reporting whether the lock was acquired."""
    if os.name == "nt":
        yield True
        return
    fcntl = importlib.import_module("fcntl")
    deadline = time.monotonic() + _METADATA_LOCK_TIMEOUT
    while True:
        try:
            fcntl.lockf(
                fd,
                fcntl.LOCK_EX | fcntl.LOCK_NB,
                _HOLDER_LIMIT,
                _HOLDER_OFFSET,
            )
        except OSError:
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(_METADATA_LOCK_POLL)
            continue
        break
    try:
        yield True
    finally:
        with contextlib.suppress(OSError):
            fcntl.lockf(fd, fcntl.LOCK_UN, _HOLDER_LIMIT, _HOLDER_OFFSET)


def _pids_from_fd(fd: int) -> tuple[int, ...]:
    """Read the recorded ancestry from an open lock descriptor."""
    try:
        os.lseek(fd, _HOLDER_OFFSET, os.SEEK_SET)
        data = os.read(fd, _HOLDER_LIMIT)
    except OSError:
        return ()
    line = data.decode("utf-8", "replace").strip()
    pid_field, _, _label = line.partition(" ")
    pid_texts = pid_field.split("+")
    if not all(text.isdigit() for text in pid_texts):
        return ()
    return tuple(int(text) for text in pid_texts)


def _write_lineage(
    fd: int,
    lineage: cabc.Sequence[int],
    command: cabc.Sequence[str],
) -> None:
    """Write the lineage and guarded program name as the holder record."""
    pid_field = "+".join(str(pid) for pid in lineage)
    record = f"{pid_field} {_holder_label(command)}\n".encode()
    os.ftruncate(fd, _HOLDER_OFFSET)
    os.lseek(fd, _HOLDER_OFFSET, os.SEEK_SET)
    os.write(fd, record)


def _report_holder_unsynchronized() -> None:
    """Warn that a record update was skipped rather than written unserialized."""
    print(
        "[cuprum env-lock] warning: could not serialize the lock holder record; "
        "the update was skipped",
        file=sys.stderr,
        flush=True,
    )


def _report_holder_failure(error: OSError) -> None:
    """Warn that the diagnostic record could not be written."""
    print(
        f"[cuprum env-lock] warning: could not record the lock holder: {error}",
        file=sys.stderr,
        flush=True,
    )


def write_holder(
    fd: int,
    command: cabc.Sequence[str],
    *,
    previous_pids: cabc.Sequence[int] = (),
) -> None:
    """Record this process as the newest holder, ahead of *previous_pids*.

    The newest owner comes first. The lock file is diagnostic metadata; the
    advisory lock itself remains the exclusion mechanism. A failed write warns
    rather than failing the command.
    """
    try:
        with _metadata_lock(fd) as locked:
            if not locked:
                _report_holder_unsynchronized()
                return
            _write_lineage(fd, _merged_lineage(previous_pids, os.getpid()), command)
    except OSError as error:
        _report_holder_failure(error)


def append_holder(fd: int, command: cabc.Sequence[str]) -> None:
    """Add this process to the holder ancestry under the metadata lock.

    A concurrent adopter cannot drop another live owner: the read and write
    happen while the metadata range is held, and dead pids are pruned before
    the live ancestry is capped. A failed write warns rather than failing the
    command.
    """
    try:
        with _metadata_lock(fd) as locked:
            if not locked:
                _report_holder_unsynchronized()
                return
            previous = _pids_from_fd(fd)
            _write_lineage(fd, _merged_lineage(previous, os.getpid()), command)
    except OSError as error:
        _report_holder_failure(error)


class HolderState(enum.Enum):
    """The outcome of reading a lock file's holder record."""

    RECORDED = "recorded"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


@dc.dataclass(frozen=True, slots=True)
class HolderStatus:
    """One read-only observation of the lock file's holder record.

    Attributes
    ----------
    state : HolderState
        Whether a holder was recorded, absent, or unreadable.
    pid : int or None
        The newest recorded process identifier, when a holder was recorded.
    label : str
        The recorded program name, when a holder was recorded.
    pids : tuple of int
        The recorded ancestry, newest first, when a holder was recorded.
    """

    state: HolderState
    pid: int | None = None
    label: str = ""
    pids: tuple[int, ...] = ()


def _parse_holder(data: bytes) -> HolderStatus:
    """Parse one holder record into its state, newest pid, and ancestry."""
    line = data.decode("utf-8", "replace").strip()
    pid_field, _, label = line.partition(" ")
    pid_texts = pid_field.split("+")
    if not all(text.isdigit() for text in pid_texts):
        return HolderStatus(HolderState.ABSENT)
    pids = tuple(int(text) for text in pid_texts)
    return HolderStatus(HolderState.RECORDED, pids[0], label, pids)


def _acquire_shared(fd: int, *, wait: bool = True) -> bool:
    """Take the shared metadata lock, optionally within the bounded wait."""
    if os.name == "nt":
        return True
    fcntl = importlib.import_module("fcntl")
    deadline = time.monotonic() + (_METADATA_LOCK_TIMEOUT if wait else 0.0)
    while True:
        try:
            fcntl.lockf(
                fd,
                fcntl.LOCK_SH | fcntl.LOCK_NB,
                _HOLDER_LIMIT,
                _HOLDER_OFFSET,
            )
        except OSError:
            if not wait or time.monotonic() >= deadline:
                return False
            time.sleep(_METADATA_LOCK_POLL)
            continue
        return True


def read_holder(lock_path: pth.Path, *, wait: bool = True) -> HolderStatus:
    """Read the lock file's holder record without taking the primary lock.

    Parameters
    ----------
    lock_path : pathlib.Path
        The lock file to read.
    wait : bool, optional
        Whether a shared metadata lock may be awaited for the bounded time.
        Diagnostics pass ``False`` so a paused writer cannot delay them.

    Returns
    -------
    HolderStatus
        The recorded holder, an explicit absence, or an unreadable record.
    """
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return HolderStatus(HolderState.ABSENT)
    except OSError:
        return HolderStatus(HolderState.UNREADABLE)
    if not _acquire_shared(fd, wait=wait):
        os.close(fd)
        return HolderStatus(HolderState.UNREADABLE)
    try:
        os.lseek(fd, _HOLDER_OFFSET, os.SEEK_SET)
        data = os.read(fd, _HOLDER_LIMIT)
    except OSError:
        return HolderStatus(HolderState.UNREADABLE)
    finally:
        os.close(fd)
    return _parse_holder(data)


def holder_pid(status: HolderStatus) -> int | None:
    """Return the newest recorded holder pid, or ``None`` when none exists."""
    return status.pid if status.state is HolderState.RECORDED else None


def holder_pids(status: HolderStatus) -> tuple[int, ...]:
    """Return the recorded holder ancestry, newest first, or an empty tuple."""
    return status.pids if status.state is HolderState.RECORDED else ()


def describe_holder(status: HolderStatus) -> str:
    """Render a bounded holder description for a diagnostic."""
    if status.state is not HolderState.RECORDED or status.pid is None:
        return "holder unknown"
    suffix = f" ({status.label})" if status.label else ""
    return f"held by pid {status.pid}{suffix}"
