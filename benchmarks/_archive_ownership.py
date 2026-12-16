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

import pathlib as pth
import typing as typ

from benchmarks._archive_state import (
    _file_signature,
    _RollbackState,
)

if typ.TYPE_CHECKING:
    from benchmarks._archive_state import _FileSignature

__all__ = ["_OwnershipOutcome", "_classify_ownership", "_still_owned"]


def _replace_path(source: pth.Path, destination: pth.Path) -> None:
    """Replace *destination* with *source* atomically."""
    pth.Path.replace(source, destination)


def _still_owned(
    destination: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> bool:
    """Recheck that *destination* still matches its published signature.

    A check immediately before a destructive step narrows the window in which
    a writer that ignores the advisory lock could be overwritten; it does not
    close it. The rename itself remains the only atomic step.

    Returns
    -------
    bool
        Whether *destination* still matches the published signature.
    """
    try:
        current = _file_signature(destination, follow_symlinks=False)
    except OSError as exc:
        state.failures.append(exc)
        state.unknown.add(destination)
        state.failed.add(destination)
        return False
    if current == signature:
        return True
    msg = f"destination changed during rollback: {destination}"
    state.failures.append(OSError(msg))
    state.failed.add(destination)
    return False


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


def _discard_restore_temporary(
    temporary: pth.Path,
    state: _RollbackState,
) -> None:
    """Remove a restore temporary this run created, recording a failure."""
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        _retry_restore_temporary(temporary, state)
    else:
        return


def _retry_restore_temporary(
    temporary: pth.Path,
    state: _RollbackState,
) -> None:
    """Clear the read-only flag and retry, recording a named failure."""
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
