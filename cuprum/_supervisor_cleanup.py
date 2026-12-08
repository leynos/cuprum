"""Stop and reap a supervised run's whole descendant subtree.

Every signal here targets an unreaped direct child. A process identifier cannot
be recycled while its process is waitable, and the supervisor is the only reaper
of its own children, so a ``/proc`` scan for them cannot name a stranger.
Killing a child makes its children the supervisor's children, and the next scan
finds them. Process groups are never signalled, so the reuse window ADR-021
records for a group name does not apply.

The scan and the signalling are injectable so the identity and failure rules can
be tested deterministically without racing a real process tree.
"""

from __future__ import annotations

import dataclasses as dc
import os
import signal
import time
import typing as typ
from pathlib import Path

from cuprum._supervisor_protocol import _Final, _Usage

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# Bounds the wait after every remaining child has been compelled with SIGKILL.
# SIGKILL cannot be ignored, so this covers scheduler latency and an
# unreapable (D-state) child only.
_FORCED_SETTLEMENT_S = 1.0
_POLL_INTERVAL_S = 0.01
# Bound each reap batch so a stream of exiting children cannot keep the loop
# from returning to its deadline check and signalling.
_MAX_REAP_BATCH = 64


def _default_wait4(pid: int, options: int) -> tuple[int, int, object]:
    """Reap a child with the POSIX ``wait4`` available on this host.

    The indirection keeps module import safe where ``os.wait4`` is absent; the
    supervisor itself only runs on Linux.

    Returns
    -------
    tuple[int, int, object]
        The reaped pid, its wait status, and its resource usage.
    """
    return os.wait4(pid, options)


@dc.dataclass(slots=True)
class _Ledger:
    """The command's own status and usage, recorded once by ``wait4``."""

    command_pid: int
    status: int | None = None
    usage: _Usage | None = None


def _reap(
    ledger: _Ledger,
    *,
    wait4: cabc.Callable[[int, int], tuple[int, int, object]] = _default_wait4,
    signalled: set[tuple[int, int]] | None = None,
) -> bool:
    """Reap every exited child without blocking; report whether any remain.

    *signalled* carries the one-signal-per-child history. A reaped child's
    entries are retired at once, because its identifier can be reused by a
    newly adopted descendant before the next scan; keeping the old entries
    would suppress that child's signal.

    Returns
    -------
    bool
        ``True`` when at least one child still exists.
    """
    for _ in range(_MAX_REAP_BATCH):
        try:
            pid, status, usage = wait4(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True
        if signalled is not None:
            signalled.difference_update({pair for pair in signalled if pair[0] == pid})
        if pid == ledger.command_pid and ledger.status is None:
            ledger.status = status
            ledger.usage = _usage_from_wait4(usage)
    # The batch bound was reached. Report that children remain so the caller
    # returns to its deadline check and signalling before draining more.
    return True


def _usage_from_wait4(usage: object) -> _Usage:
    """Normalize a ``wait4`` record for the Linux protocol.

    Returns
    -------
    _Usage
        The normalized usage.
    """
    return _Usage(
        max_rss_bytes=max(0, int(getattr(usage, "ru_maxrss", 0)) * 1024),
        user_cpu_seconds=max(0.0, float(getattr(usage, "ru_utime", 0.0))),
        system_cpu_seconds=max(0.0, float(getattr(usage, "ru_stime", 0.0))),
    )


def _scan_children(proc_root: str = "/proc") -> tuple[int, ...]:
    """Return this process's live direct children.

    The kernel's per-task ``children`` file names exactly this process's
    children. Reading it avoids walking every ``/proc`` entry and reading
    unrelated processes, so a ``hidepid`` mount cannot hide or deny a child
    that this supervisor owns, and no directory-versus-read race exists. The
    task directories are unioned because each task lists the children it
    created.

    Returns
    -------
    tuple[int, ...]
        The child identifiers, in arbitrary order.

    Raises
    ------
    RuntimeError
        If the kernel exposes no per-task children list. The policy cannot
        discover its subtree without it, so this is reported rather than
        treated as an empty child set.
    """
    task_root = Path(proc_root) / "self" / "task"
    children: set[int] = set()
    available = False
    for task in task_root.iterdir():
        try:
            raw = (task / "children").read_text(encoding="ascii")
        except FileNotFoundError:
            # The task has exited; its children are listed by its reaper.
            continue
        available = True
        children.update(int(part) for part in raw.split())
    if not available:
        msg = f"the kernel exposes no children list under {task_root}"
        raise RuntimeError(msg)
    return tuple(children)


def _signal(
    children: cabc.Iterable[int],
    number: int,
    *,
    kill: cabc.Callable[[int, int], None] = os.kill,
) -> tuple[int, ...]:
    """Signal direct children, returning those the kernel refused.

    Returns
    -------
    tuple[int, ...]
        The identifiers the kernel refused to signal.
    """
    failed: list[int] = []
    for pid in children:
        try:
            kill(pid, number)
        except ProcessLookupError:
            continue
        except OSError:
            failed.append(pid)
    return tuple(failed)


def _never_force() -> bool:
    """Report that no forced termination request has arrived."""
    return False


@dc.dataclass(frozen=True, slots=True)
class _CleanupHooks:
    """The kernel and clock operations cleanup uses, replaceable in tests."""

    wait4: cabc.Callable[[int, int], tuple[int, int, object]] = _default_wait4
    scan: cabc.Callable[[], tuple[int, ...]] = _scan_children
    kill: cabc.Callable[[int, int], None] = os.kill
    clock: cabc.Callable[[], float] = time.monotonic
    sleep: cabc.Callable[[float], None] = time.sleep
    force_requested: cabc.Callable[[], bool] = _never_force


_DEFAULT_HOOKS = _CleanupHooks()


@dc.dataclass(frozen=True, slots=True)
class _Cleanup:
    """What one cleanup attempt achieved and what it left behind."""

    survivors: tuple[int, ...]
    signals_failed: tuple[int, ...]
    reap_failures: tuple[int, ...]
    budget_expired: bool
    escalated: bool
    elapsed_s: float


@dc.dataclass(slots=True)
class _CleanupState:
    """The accumulators one cleanup attempt fills."""

    signals_failed: list[int] = dc.field(default_factory=list)
    reap_failures: list[int] = dc.field(default_factory=list)
    survivors: tuple[int, ...] = ()
    budget_expired: bool = False
    escalated: bool = False
    # A child that handles SIGTERM slowly would otherwise receive it on every
    # poll of the grace window. Each (pid, signal) pair is delivered once; a
    # child adopted in a later round still receives its first SIGTERM because
    # its pid is new to the set.
    signalled: set[tuple[int, int]] = dc.field(default_factory=set)


def _graceful_deadline(
    graceful_until: float,
    now: float,
    force_requested: cabc.Callable[[], bool],
) -> float:
    """Return the graceful deadline, forfeiting it when cleanup is forced.

    A forced request never moves the overall deadline: it only collapses what
    remains of the graceful window, so the total budget stays bounded.

    Returns
    -------
    float
        The deadline before which only ``SIGTERM`` is sent.
    """
    return min(graceful_until, now) if force_requested() else graceful_until


def _live_children(
    ledger: _Ledger,
    hooks: _CleanupHooks,
) -> tuple[int, ...]:
    """Return the live children, stopping an unreaped command if scanning fails.

    Returns
    -------
    tuple[int, ...]
        The live direct children.

    Raises
    ------
    OSError
        If the child list cannot be read.
    RuntimeError
        If the kernel exposes no child list.
    """
    try:
        return hooks.scan()
    except (OSError, RuntimeError):
        # The list is unavailable, but an unreaped command is still a known
        # direct child. Stop it before the failure escapes rather than leave
        # it running without a supervisor.
        if ledger.status is None:
            _signal((ledger.command_pid,), signal.SIGKILL, kill=hooks.kill)
        raise


def _record_escalation(
    state: _CleanupState,
    number: int,
    pending: cabc.Sequence[int],
) -> None:
    """Mark the cleanup escalated when SIGKILL is about to be delivered."""
    if number == signal.SIGKILL and pending:
        state.escalated = True


def _cleanup(
    ledger: _Ledger,
    *,
    grace: float,
    force: bool,
    hooks: _CleanupHooks = _DEFAULT_HOOKS,
) -> _Cleanup:
    """Stop and reap the supervisor's whole descendant subtree.

    Children are signalled directly, never as a group. Killing a child makes
    its children this process's children, so every round rescans: a worker that
    started its own session is reached one level after the parent that orphaned
    it. The graceful window is shared across the whole tree, and a forced
    request that arrives once cleanup has started forfeits what remains of it
    without moving the overall deadline.

    Returns
    -------
    _Cleanup
        The children still present, the signals refused, and whether either
        window expired.
    """
    started = hooks.clock()
    graceful_until = started if force else started + grace
    forced_until = graceful_until + _FORCED_SETTLEMENT_S
    state = _CleanupState()
    while True:
        try:
            has_children = _reap(
                ledger,
                wait4=hooks.wait4,
                signalled=state.signalled,
            )
        except OSError:
            state.reap_failures.append(-1)
            has_children = True
        if not has_children:
            break
        children = _live_children(ledger, hooks)
        now = hooks.clock()
        graceful_until = _graceful_deadline(
            graceful_until,
            now,
            hooks.force_requested,
        )
        if now >= forced_until:
            state.survivors = children
            state.budget_expired = True
            break
        live = set(children)
        state.signalled = {pair for pair in state.signalled if pair[0] in live}
        number = signal.SIGKILL if now >= graceful_until else signal.SIGTERM
        pending = [pid for pid in children if (pid, number) not in state.signalled]
        _record_escalation(state, number, pending)
        state.signals_failed.extend(_signal(pending, number, kill=hooks.kill))
        state.signalled.update((pid, number) for pid in pending)
        hooks.sleep(min(_POLL_INTERVAL_S, max(0.0, forced_until - now)))
    return _Cleanup(
        survivors=state.survivors,
        signals_failed=tuple(dict.fromkeys(state.signals_failed)),
        reap_failures=tuple(state.reap_failures),
        budget_expired=state.budget_expired,
        escalated=state.escalated,
        elapsed_s=max(0.0, hooks.clock() - started),
    )


def _final(ledger: _Ledger, cleanup: _Cleanup) -> _Final:
    """Build the final record for the host.

    Returns
    -------
    _Final
        The record describing the command and the cleanup.
    """
    status = ledger.status
    return _Final(
        status=status,
        exit_code=None if status is None else os.waitstatus_to_exitcode(status),
        usage=ledger.usage,
        survivors=cleanup.survivors,
        signals_failed=cleanup.signals_failed,
        reap_failures=cleanup.reap_failures,
        budget_expired=cleanup.budget_expired,
        escalated=cleanup.escalated,
        elapsed_s=cleanup.elapsed_s,
    )


__all__ = ["_Cleanup", "_CleanupHooks", "_Ledger", "_cleanup", "_final"]
