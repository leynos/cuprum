"""Ownership checks that guard destructive rollback steps.

Rollback classifies each destination by a signature recorded at publication
time, reading it through the verified parent descriptor that also anchors every
restore and removal. A change the recheck detects leaves the destination
untouched and reported; a writer that acts after the final recheck but before
the rename or unlink can still lose its file, because the check and the
operation are not atomic. These helpers own that read-side decision so the
publication module keeps only the transaction and its recovery.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _signature_of

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature, _RollbackState

__all__ = [
    "_OwnershipOutcome",
    "_OwnershipRecheck",
    "_classify_ownership",
    "_still_owned",
    "leaf_signature",
]

type _RecheckState = typ.Literal["owned", "changed", "unknown", "absent"]


@dc.dataclass(frozen=True, slots=True)
class _RestoreTemporary:
    """Identify a restore temporary through its verified parent descriptor.

    Attributes
    ----------
    parent_fd : int
        Borrowed descriptor for the verified destination parent.
    name : str
        Single sibling basename of the temporary below *parent_fd*.
    destination : pathlib.Path
        Destination restored by the temporary, used in diagnostics.
    expected : tuple[int, int] or None
        Device and inode identity claimed for the temporary at creation.
    """

    parent_fd: int
    name: str
    destination: pth.Path
    expected: tuple[int, int] | None


@dc.dataclass(frozen=True, slots=True)
class _OwnershipRecheck:
    """Outcome of rechecking a destination before a destructive step.

    Attributes
    ----------
    state : _RecheckState
        ``"owned"`` when the destination matches its signature, ``"absent"``
        when confirmed missing, ``"changed"`` when replaced, and ``"unknown"``
        when it could not be inspected.
    error : OSError or None
        The failure that prevented ownership from being established, or
        ``None`` when the destination is still owned.
    """

    state: _RecheckState
    error: OSError | None = None

    @property
    def is_owned(self) -> bool:
        """Whether the destination still matches the published signature."""
        return self.state == "owned"


def leaf_signature(parent_fd: int, name: str) -> _FileSignature | None:
    """Return *name*'s signature below *parent_fd* without following links.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the directory containing the entry.
    name : str
        Single relative basename. ``dir_fd`` does not anchor an absolute path,
        and ``follow_symlinks=False`` applies only to the final component.

    Returns
    -------
    _FileSignature or None
        The entry's signature, or ``None`` only when it is absent.

    Raises
    ------
    OSError
        If the entry cannot be inspected for another reason.
    """  # ruff: ignore[docstring-extraneous-exception] - os.stat propagates.
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _signature_of(status)


def _still_owned(
    parent_fd: int,
    name: str,
    *,
    destination: pth.Path,
    signature: _FileSignature | None,
) -> _OwnershipRecheck:
    """Recheck that *destination* still matches its published signature.

    A check immediately before a destructive step narrows the window in which
    a writer that ignores the advisory lock could be overwritten; it does not
    close it. The rename itself remains the only atomic step. This is a pure
    query: it performs no writes and mutates no rollback state.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the verified destination parent.
    name : str
        Single component of the destination below *parent_fd*.
    destination : pathlib.Path
        Destination named in diagnostics and ownership failures.
    signature : _FileSignature or None
        Ownership signature recorded when the destination was published.

    Returns
    -------
    _OwnershipRecheck
        The outcome and, when ownership was not established, the failure the
        caller must record against its rollback state.
    """
    try:
        current = leaf_signature(parent_fd, name)
    except OSError as exc:
        return _OwnershipRecheck("unknown", exc)
    if current is None:
        return _OwnershipRecheck("absent")
    if current == signature:
        return _OwnershipRecheck("owned")
    return _OwnershipRecheck(
        "changed",
        OSError(f"destination changed during rollback: {destination}"),
    )


type _OwnershipOutcome = typ.Literal["owned", "unchanged", "foreign", "absent"]


def _classify_ownership(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> _OwnershipOutcome:
    """Classify whether rollback still owns the destination at *current*.

    Returns
    -------
    _OwnershipOutcome
        ``"owned"`` when the published file is still in place,
        ``"unchanged"`` when the replacement never took effect,
        ``"foreign"`` when another writer owns a path with a backup, and
        ``"absent"`` when another writer owns a path with no backup.
    """
    if current == published:
        return "owned"
    if current == previous:
        return "unchanged"
    return "foreign" if has_backup else "absent"


def _matches_claimed_entry(
    parent_fd: int,
    name: str,
    expected: tuple[int, int] | None,
) -> bool:
    """Report whether *name* below *parent_fd* still names the claimed entry."""
    if expected is None:
        return False
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (status.st_dev, status.st_ino) == expected


def _unlink_restore_entry(parent_fd: int, name: str) -> None:
    """Unlink a restore temporary through its verified parent descriptor."""
    os.unlink(name, dir_fd=parent_fd)


def _discard_restore_temporary(
    temporary: _RestoreTemporary,
    state: _RollbackState,
) -> None:
    """Remove a restore temporary this run created, recording a failure."""
    try:
        matches = _matches_claimed_entry(
            temporary.parent_fd,
            temporary.name,
            temporary.expected,
        )
    except OSError as exc:
        state.failures.append(exc)
        return
    if not matches:
        return
    try:
        _unlink_restore_entry(temporary.parent_fd, temporary.name)
    except FileNotFoundError:
        return
    except OSError:
        _retry_restore_temporary(temporary, state)


def _require_temporary_identity(
    descriptor: int,
    temporary: _RestoreTemporary,
) -> None:
    """Reject an opened temporary whose identity is unrecorded or changed."""
    if temporary.expected is None or identity(descriptor) != temporary.expected:
        msg = f"restore temporary changed before clearing mode: {temporary.destination}"
        raise OSError(msg)


def _close_temporary_descriptor(
    descriptor: int,
    state: _RollbackState,
) -> None:
    """Close a temporary descriptor, recording a close failure."""
    try:
        os.close(descriptor)
    except OSError as exc:
        state.failures.append(exc)


def _open_claimed_temporary(
    temporary: _RestoreTemporary,
    state: _RollbackState,
) -> int | None:
    """Open the temporary without following links if it is still the claimed entry."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(
            temporary.name,
            flags,
            dir_fd=temporary.parent_fd,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        state.failures.append(exc)
        return None
    try:
        _require_temporary_identity(descriptor, temporary)
    except OSError as exc:
        state.failures.append(exc)
        _close_temporary_descriptor(descriptor, state)
        return None
    return descriptor


def _set_temporary_mode(descriptor: int) -> None:
    """Set the open temporary to owner-writable mode."""
    chmod = getattr(os, "fchmod", None)
    if chmod is not None:
        chmod(descriptor, 0o600)
        return
    # Windows exposes only a pathname chmod; this fallback runs only when
    # fchmod is unavailable.
    os.chmod(descriptor, 0o600)


def _clear_read_only_temporary(
    temporary: _RestoreTemporary,
    state: _RollbackState,
) -> bool:
    """Clear a temporary's read-only mode through an identity-checked handle."""
    descriptor = _open_claimed_temporary(temporary, state)
    if descriptor is None:
        return False
    try:
        try:
            _set_temporary_mode(descriptor)
        except OSError as exc:
            state.failures.append(exc)
            return False
    finally:
        _close_temporary_descriptor(descriptor, state)
    return True


def _retry_restore_temporary(
    temporary: _RestoreTemporary,
    state: _RollbackState,
) -> None:
    """Clear a platform read-only flag, then retry unlink, reporting failure."""
    try:
        matches = _matches_claimed_entry(
            temporary.parent_fd,
            temporary.name,
            temporary.expected,
        )
    except OSError as exc:
        state.failures.append(exc)
        return
    if not matches:
        return
    if os.name == "nt" and not _clear_read_only_temporary(temporary, state):
        return
    try:
        _unlink_restore_entry(temporary.parent_fd, temporary.name)
    except FileNotFoundError:
        return
    except OSError as exc:
        # The path is what the operator needs: an unlink error need not carry
        # a filename, and this temporary is not in `prepared`, so nothing else
        # would name it in the recovery report.
        msg = f"cannot remove restore temporary {temporary.destination}"
        failure = OSError(msg)
        failure.__cause__ = exc
        state.failures.append(failure)
