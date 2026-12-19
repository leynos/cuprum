"""Ownership checks that guard destructive rollback steps.

Rollback classifies each destination by a signature recorded at publication
time, and rechecks it immediately before each destructive step. A change the
recheck detects leaves the destination untouched and reported; a writer that
acts after the final recheck but before the rename or unlink can still lose its
file, because the check and the operation are not atomic. These helpers own
that read-side decision so the publication module keeps only the transaction
and its recovery.
"""

from __future__ import annotations

import dataclasses as dc
import pathlib as pth
import typing as typ

from benchmarks._archive_state import _file_signature

if typ.TYPE_CHECKING:
    from benchmarks._archive_state import _FileSignature, _RollbackState

__all__ = [
    "_OwnershipOutcome",
    "_OwnershipRecheck",
    "_classify_ownership",
    "_still_owned",
]

type _RecheckState = typ.Literal["owned", "changed", "unknown"]


@dc.dataclass(frozen=True, slots=True)
class _OwnershipRecheck:
    """Outcome of rechecking a destination before a destructive step.

    Attributes
    ----------
    state : _RecheckState
        ``"owned"`` when the destination still matches its published
        signature, ``"changed"`` when another writer replaced it, and
        ``"unknown"`` when the destination could not be inspected.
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


def _replace_path(source: pth.Path, destination: pth.Path) -> None:
    """Replace *destination* with *source* atomically."""
    pth.Path.replace(source, destination)


def _still_owned(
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
    destination : pathlib.Path
        Destination whose ownership is rechecked.
    signature : _FileSignature or None
        Ownership signature recorded when the destination was published.

    Returns
    -------
    _OwnershipRecheck
        The outcome and, when ownership was not established, the failure the
        caller must record against its rollback state.
    """
    try:
        current = _file_signature(destination, follow_symlinks=False)
    except OSError as exc:
        return _OwnershipRecheck("unknown", exc)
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
    temporary: pth.Path,
    expected: tuple[int, int] | None,
) -> bool:
    """Report whether *temporary* still names the claimed entry."""
    if expected is None:
        return False
    try:
        status = temporary.lstat()
    except FileNotFoundError:
        return False
    return (status.st_dev, status.st_ino) == expected


def _discard_restore_temporary(
    temporary: pth.Path,
    state: _RollbackState,
    *,
    expected: tuple[int, int] | None,
) -> None:
    """Remove a restore temporary this run created, recording a failure."""
    try:
        matches = _matches_claimed_entry(temporary, expected)
    except OSError as exc:
        state.failures.append(exc)
        return
    if not matches:
        return
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        _retry_restore_temporary(temporary, state, expected=expected)


def _retry_restore_temporary(
    temporary: pth.Path,
    state: _RollbackState,
    *,
    expected: tuple[int, int] | None,
) -> None:
    """Clear the read-only flag and retry, recording a named failure."""
    try:
        matches = _matches_claimed_entry(temporary, expected)
    except OSError as exc:
        state.failures.append(exc)
        return
    if not matches:
        return
    try:
        temporary.chmod(0o600)
        temporary.unlink(missing_ok=True)
    except OSError as exc:
        # The path is what the operator needs: an unlink error need not carry
        # a filename, and this temporary is not in `prepared`, so nothing else
        # would name it in the recovery report.
        msg = f"cannot remove restore temporary {temporary}"
        failure = OSError(msg)
        failure.__cause__ = exc
        state.failures.append(failure)
