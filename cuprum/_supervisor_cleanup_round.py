"""One cleanup attempt's rounds of discovery, signalling, and reaping.

The scan, signal, and ledger primitives live in
:mod:`cuprum._supervisor_cleanup`; this module owns the round loop that uses
them. Splitting the two keeps each inside the project's module-size ceiling and
gives the deadline and escalation decisions one local home.

The parent imports this module lazily from ``_cleanup`` so the two modules can
name each other's types without a cycle.

Only the standard library is used.
"""

from __future__ import annotations

import dataclasses as dc
import signal
import typing as typ

from cuprum._supervisor_cleanup import (
    _DEFAULT_HOOKS,
    _FORCED_SETTLEMENT_S,
    _POLL_INTERVAL_S,
    _Cleanup,
    _CleanupHooks,
    _CleanupState,
    _graceful_deadline,
    _Ledger,
    _reap,
    _signal,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class _Deadline:
    """The current clock reading and the cleanup's forced deadline."""

    now: float
    forced_until: float


@dc.dataclass(frozen=True, slots=True)
class _Phase:
    """The current clock reading and the graceful deadline."""

    now: float
    graceful_until: float


def _try_live_children(
    ledger: _Ledger,
    state: _CleanupState,
    hooks: _CleanupHooks,
) -> tuple[int, ...] | None:
    """Return the live children, or ``None`` when discovery failed.

    A failed read compels an unreaped command with ``SIGKILL`` and marks the
    cleanup escalated, but returns ``None`` so the caller can retry discovery
    until the deadline rather than abandon a subtree it cannot yet name.

    Returns
    -------
    tuple[int, ...] | None
        The live children, or ``None`` when discovery failed.
    """
    try:
        return hooks.scan()
    except (OSError, RuntimeError):
        state.discovery_failed = True
        if ledger.status is None:
            failures = _signal(
                (ledger.command_pid,),
                signal.SIGKILL,
                kill=hooks.kill,
            )
            state.signals_failed.extend(failures)
            state.escalated = True
        return None


def _retry_discovery(
    ledger: _Ledger,
    state: _CleanupState,
    deadline: _Deadline,
    hooks: _CleanupHooks,
) -> bool:
    """Record an undiscoverable round; report whether the deadline expired.

    Returns
    -------
    bool
        ``True`` when the forced deadline has passed.
    """
    if deadline.now >= deadline.forced_until:
        state.budget_expired = True
        state.survivors = () if ledger.status is not None else (ledger.command_pid,)
        return True
    hooks.sleep(
        min(
            _POLL_INTERVAL_S,
            max(0.0, deadline.forced_until - deadline.now),
        )
    )
    return False


def _record_escalation(
    state: _CleanupState,
    number: int,
    pending: cabc.Sequence[int],
) -> None:
    """Mark the cleanup escalated when SIGKILL is about to be delivered."""
    if number == signal.SIGKILL and pending:
        state.escalated = True


def _pending_signals(
    children: cabc.Sequence[int],
    number: int,
    signalled: set[tuple[int, int]],
) -> list[int]:
    """Return the children that have not yet received *number*."""
    return [pid for pid in children if (pid, number) not in signalled]


def _await_discovery(
    ledger: _Ledger,
    state: _CleanupState,
    hooks: _CleanupHooks,
    forced_until: float,
) -> tuple[tuple[int, ...] | None, bool]:
    """Return the discovered children and whether the cleanup should end.

    Returns
    -------
    tuple[tuple[int, ...] | None, bool]
        The live children (or ``None`` when discovery failed) and whether the
        forced deadline expired.
    """
    children = _try_live_children(ledger, state, hooks)
    if children is not None:
        return children, False
    return None, _retry_discovery(
        ledger,
        state,
        _Deadline(hooks.clock(), forced_until),
        hooks,
    )


def _reap_round(
    ledger: _Ledger,
    state: _CleanupState,
    hooks: _CleanupHooks,
) -> bool:
    """Reap one batch, recording a failed reap as remaining children."""
    try:
        return _reap(ledger, wait4=hooks.wait4, signalled=state.signalled)
    except OSError:
        state.reap_failures.append(-1)
        return True


def _should_stop_waiting(
    ledger: _Ledger,
    state: _CleanupState,
    deadline: _Deadline,
    hooks: _CleanupHooks,
) -> bool:
    """Decide whether a reap with no live children ends the cleanup.

    A cleanup that has lost discovery cannot conclude the subtree is empty;
    it retries until the forced deadline and reports the expired budget.

    Returns
    -------
    bool
        ``True`` when the cleanup should end.
    """
    if not state.discovery_failed:
        return True
    return _retry_discovery(ledger, state, deadline, hooks)


def _expire_budget(
    state: _CleanupState,
    children: tuple[int, ...],
    deadline: _Deadline,
) -> bool:
    """Record the forced deadline expiry; report whether it has passed.

    Returns
    -------
    bool
        ``True`` when the forced deadline has passed.
    """
    if deadline.now < deadline.forced_until:
        return False
    state.survivors = children
    state.budget_expired = True
    return True


def _signal_round(
    state: _CleanupState,
    children: tuple[int, ...],
    phase: _Phase,
    hooks: _CleanupHooks,
) -> None:
    """Signal this round's pending children and record the outcome."""
    number = signal.SIGKILL if phase.now >= phase.graceful_until else signal.SIGTERM
    pending = _pending_signals(children, number, state.signalled)
    _record_escalation(state, number, pending)
    state.signals_failed.extend(_signal(pending, number, kill=hooks.kill))
    state.signalled.update((pid, number) for pid in pending)


def _run_cleanup(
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
        has_children = _reap_round(ledger, state, hooks)
        deadline = _Deadline(hooks.clock(), forced_until)
        if not has_children:
            if _should_stop_waiting(ledger, state, deadline, hooks):
                break
            continue
        children, expired = _await_discovery(
            ledger,
            state,
            hooks,
            forced_until,
        )
        if expired:
            break
        if children is None:
            continue
        deadline = _Deadline(hooks.clock(), forced_until)
        graceful_until = _graceful_deadline(
            graceful_until,
            deadline.now,
            hooks.force_requested,
        )
        if _expire_budget(state, children, deadline):
            break
        live = set(children)
        state.signalled = {pair for pair in state.signalled if pair[0] in live}
        _signal_round(
            state,
            children,
            _Phase(deadline.now, graceful_until),
            hooks,
        )
        hooks.sleep(min(_POLL_INTERVAL_S, max(0.0, forced_until - deadline.now)))
    return _Cleanup(
        survivors=state.survivors,
        signals_failed=tuple(dict.fromkeys(state.signals_failed)),
        reap_failures=tuple(state.reap_failures),
        budget_expired=state.budget_expired,
        escalated=state.escalated,
        elapsed_s=max(0.0, hooks.clock() - started),
    )
