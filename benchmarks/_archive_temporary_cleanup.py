"""Remove restore temporaries created by rollback.

Mutations are anchored to the verified parent descriptor and guarded by the
temporary's recorded device and inode. Destination ownership queries live in
:mod:`benchmarks._archive_ownership`.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_ownership import _matches_claimed_entry

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import _RollbackState

__all__ = ["_RestoreTemporary", "_discard_restore_temporary"]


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
