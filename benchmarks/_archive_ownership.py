"""Read-side ownership checks for destructive rollback steps.

Rollback classifies each destination by its publication-time signature through
the verified parent descriptor. This module reports ownership and inspection
outcomes without changing files or rollback state. Restore-temporary mutation
is kept in :mod:`benchmarks._archive_temporary_cleanup`.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

from benchmarks._archive_state import _signature_of

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature

__all__ = [
    "_OwnershipOutcome",
    "_OwnershipRecheck",
    "_classify_ownership",
    "_still_owned",
    "leaf_signature",
]

type _RecheckState = typ.Literal["owned", "changed", "unknown", "absent"]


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
