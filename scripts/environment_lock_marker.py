"""Decide whether a process may re-enter the worktree environment lock.

Re-entry must not deadlock a descendant that already belongs to the owning
process tree, and it must not admit a stale marker after its owner exits. On
POSIX the inherited lock descriptor is the proof: a retained descriptor that
still names the lock file and holds its lock belongs to the owner. A
descendant that closed the descriptor falls back to the recorded live holder,
which is the documented descriptor-lifetime limitation. On Windows children do
not inherit the byte-range lock, so the recorded-holder check is always used.

The module imports only the standard library and the bootstrap siblings; it
loads before the protected project environment exists.
"""

from __future__ import annotations

import os
import typing as typ

from scripts.environment_lock_backend import holder_pid, read_holder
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


def _recorded_holder_matches(
    holder: int,
    request: LockRequest,
    hooks: ExecutionHooks,
) -> bool:
    """Return whether the recorded holder is live and still owns the lock.

    This is the Windows re-entry check. The parent survives as the lock owner,
    children do not inherit the byte-range lock, and a killed parent's job
    takes its descendants with it. The record is re-read after a failed probe,
    so an owner that exits and a new one that acquires in between cannot admit
    a stale marker.

    Returns
    -------
    bool
        Whether the recorded holder is the live owner of the lock.
    """
    if holder_pid(read_holder(request.lock_path)) != holder:
        return False
    if not hooks.is_alive(holder):
        return False
    if hooks.probe(request.lock_path):
        return False
    confirmed = holder_pid(read_holder(request.lock_path))
    return confirmed == holder and hooks.is_alive(confirmed)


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
    to the recorded-holder check; that fallback is the documented
    descriptor-closing limitation. On Windows the descriptor is not inherited
    with the lock, so re-entry always uses the recorded-holder check.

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


def _retain_descriptor(
    environ: cabc.Mapping[str, str],
    request: LockRequest,
) -> None:
    """Make the marker's descriptor survive the command's process replacement.

    The POSIX proof also acquires the lock when the marker names a fresh
    descriptor for a now-free lock file. The command must inherit that
    descriptor, or the lock would be released at ``exec`` and the command would
    run unprotected. A closed or unrelated descriptor cannot be retained; the
    recorded-holder fallback covers the live owner in that case. Windows has no
    inherited byte lock, so nothing is retained there.
    """
    if os.name == "nt":
        return
    parts = _marker_parts(environ, request)
    if parts is None:
        return
    _, descriptor = parts
    try:
        os.set_inheritable(
            descriptor,
            True,  # ruff: ignore[boolean-positional-value-in-call] - C API flag.
        )
    except OSError:
        return
