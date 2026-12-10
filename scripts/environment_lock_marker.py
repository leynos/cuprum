"""Decide whether a process may re-enter the worktree environment lock.

Re-entry must not deadlock a descendant that already belongs to the owning
process tree, and it must not admit a stale marker after its owner exits. On
POSIX the inherited lock descriptor is the proof: a retained descriptor that
still names the lock file and holds its lock belongs to the owner. A
descendant that closed the descriptor falls back to the recorded live holder,
which is the documented descriptor-lifetime limitation. An adopting descendant
republishes the record and marker so its own descriptor-closing children still
find a live holder. On Windows children do not inherit the byte-range lock, so
the recorded-holder check is always used.

The module imports only the standard library and the bootstrap siblings; it
loads before the protected project environment exists.
"""

from __future__ import annotations

import os
import typing as typ

from scripts.environment_lock_backend import (
    HolderState,
    HolderStatus,
    append_holder,
    holder_pids,
    read_holder,
)
from scripts.environment_lock_execution import (
    _DEFAULT_EXECUTION_HOOKS as _EXECUTION,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from scripts.environment_lock_execution import ExecutionHooks
    from scripts.environment_lock_request import LockRequest

#: Names the worktree environment lock in the guarded child environment.
MARKER_ENV = "CUPRUM_ENVIRONMENT_LOCK_HELD"

#: A marker carries the lock path, the holder pid, and the descriptor.
_MARKER_FIELD_COUNT = 3


def _marker_parts(
    environ: cabc.Mapping[str, str],
    request: LockRequest,
) -> tuple[int, int] | None:
    """Return the marker's holder pid and descriptor, if it is well formed."""
    identity = os.path.normcase(str(request.lock_path))
    marker = environ.get(MARKER_ENV)
    if marker is None:
        return None
    parts = marker.rsplit(":", 2)
    if len(parts) != _MARKER_FIELD_COUNT:
        return None
    recorded_path, pid_text, descriptor_text = parts
    if recorded_path != identity:
        return None
    if not pid_text.isdigit() or not descriptor_text.isdigit():
        return None
    return int(pid_text), int(descriptor_text)


def _live_marker_matches(
    marker_pid: int,
    request: LockRequest,
    hooks: ExecutionHooks,
) -> bool:
    """Trust a live inherited marker while the lock is held."""
    return hooks.is_alive(marker_pid) and not hooks.probe(request.lock_path)


def _recorded_owner_is_live(status: HolderStatus, hooks: ExecutionHooks) -> bool:
    """Return whether the record names at least one live owner."""
    return status.state is HolderState.RECORDED and any(
        hooks.is_alive(pid) for pid in holder_pids(status)
    )


def _confirmed_owner_matches(
    marker_pid: int,
    request: LockRequest,
    hooks: ExecutionHooks,
) -> bool:
    """Return whether the confirmation read still admits the marker owner."""
    confirmed = holder_pids(read_holder(request.lock_path, wait=False))
    if not confirmed:
        return hooks.is_alive(marker_pid)
    return marker_pid in confirmed and hooks.is_alive(marker_pid)


def _recorded_holder_matches(
    marker_pid: int,
    request: LockRequest,
    hooks: ExecutionHooks,
) -> bool:
    """Return whether the marker's owner is a live recorded lock owner.

    This is the Windows re-entry check and the POSIX fallback for a descendant
    that closed the descriptor. The record keeps the adopting ancestry, so a
    parent or sibling whose marker names an earlier live owner still matches
    after a descendant adopted the descriptor. The record is re-read after a
    failed probe, so an owner that exits and a new one that acquires in between
    cannot admit a stale marker.

    Returns
    -------
    bool
        Whether the marker's owner appears in the recorded ancestry and is
        alive.
    """
    status = read_holder(request.lock_path, wait=False)
    if not _recorded_owner_is_live(status, hooks):
        # An unavailable or stale record cannot name this owner. Trust the
        # live inherited marker while the lock is held; a dead marker owner is
        # still refused. The marker is internal state, not an external input.
        return _live_marker_matches(marker_pid, request, hooks)
    if marker_pid not in holder_pids(status) or not hooks.is_alive(marker_pid):
        return False
    if hooks.probe(request.lock_path):
        return False
    return _confirmed_owner_matches(marker_pid, request, hooks)


def _marker_matches(
    environ: cabc.Mapping[str, str],
    request: LockRequest,
    hooks: ExecutionHooks = _EXECUTION,
) -> bool:
    """Return whether this process descends from the lock holder.

    The marker carries the lock identity, the acquiring process identifier,
    and the inherited lock descriptor. On POSIX a descendant that kept the
    descriptor proves ownership by showing it names the lock file and already
    holds its lock, which is checked before any record. A descendant that
    closed the descriptor, as Python's ``close_fds`` default does, falls back
    to the recorded-owner ancestry; that fallback is the documented
    descriptor-lifetime limitation. On Windows the descriptor is not inherited
    with the lock, so re-entry always uses the recorded ancestry.

    Returns
    -------
    bool
        Whether this process can run without reacquiring the lock.
    """
    parts = _marker_parts(environ, request)
    if parts is None:
        return False
    holder, descriptor = parts
    if os.name != "nt" and hooks.holds(descriptor, request.lock_path):
        return True
    return _recorded_holder_matches(holder, request, hooks)


def _adopt_descriptor(
    environ: cabc.MutableMapping[str, str],
    request: LockRequest,
    command: cabc.Sequence[str],
    hooks: ExecutionHooks = _EXECUTION,
) -> bool:
    """Adopt the marker descriptor as this process's lock ownership.

    A descriptor that currently holds the lock proves ownership; it is made
    inheritable so the guarded command keeps it across ``exec``. The holder
    record gains this process at the front of its ancestry, and the marker is
    republished for it, so the new owner's descriptor-closing descendants find
    a live owner while the parent and siblings still match through the
    recorded ancestry. A descriptor that does not hold the lock (a closed or
    reused number, or one naming another owner's lock) is left alone, and no
    unrelated descriptor is inherited. Windows has no inherited byte lock, so
    nothing is adopted there.

    Returns
    -------
    bool
        Whether the marker descriptor currently holds the lock and was
        retained for the command.
    """
    if os.name == "nt":
        return False
    parts = _marker_parts(environ, request)
    if parts is None:
        return False
    _, descriptor = parts
    if not hooks.holds(descriptor, request.lock_path):
        return False
    try:
        os.set_inheritable(
            descriptor,
            True,  # ruff: ignore[boolean-positional-value-in-call] - C API flag.
        )
        append_holder(descriptor, command)
    except OSError:
        return False
    identity = os.path.normcase(str(request.lock_path))
    environ[MARKER_ENV] = f"{identity}:{os.getpid()}:{descriptor}"
    return True
