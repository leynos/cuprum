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
        children = hooks.scan()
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
    state.discovery_failed = False
    return children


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


def _should_stop_round(
    children: tuple[int, ...] | None,
    *,
    expired: bool,
    has_children: bool,
) -> bool:
    """Report whether discovery says the cleanup should end.

    An empty scan is proof of settlement only when the preceding ``wait4``
    round also reported no children. The kernel's ``children`` list can omit a
    living child while it exits concurrently, so trusting an empty scan alone
    could publish success with an unreaped descendant.

    Returns
    -------
    bool
        ``True`` when cleanup should end.
    """
    if expired:
        return True
    return children is not None and not children and not has_children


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


def _signal_for(
    pid: int,
    phase: _Phase,
    signalled: set[tuple[int, int]],
) -> int | None:
    """Return the signal this child should receive, or ``None`` if sent."""
    if phase.now < phase.graceful_until:
        number = signal.SIGTERM
    elif (pid, signal.SIGTERM) not in signalled:
        # A child adopted after the shared grace has not had its own graceful
        # chance yet; give it one before compelling it.
        number = signal.SIGTERM
    else:
        number = signal.SIGKILL
    return None if (pid, number) in signalled else number


def _signal_round(
    state: _CleanupState,
    children: tuple[int, ...],
    phase: _Phase,
    hooks: _CleanupHooks,
) -> None:
    """Signal this round's pending children and record the outcome."""
    pending = {
        pid: number
        for pid in children
        if (number := _signal_for(pid, phase, state.signalled)) is not None
    }
    for number in (signal.SIGTERM, signal.SIGKILL):
        pids = [pid for pid, chosen in pending.items() if chosen == number]
        if not pids:
            continue
        if number == signal.SIGKILL:
            state.escalated = True
        state.signals_failed.extend(_signal(pids, number, kill=hooks.kill))
        state.signalled.update((pid, number) for pid in pids)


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
    if ledger.wait_failed:
        # Match the unidentified wait4 failure recorded by _reap_round.
        state.reap_failures.append(-1)
    while True:
        has_children = _reap_round(ledger, state, hooks)
        if not has_children and not state.discovery_failed:
            break
        children, expired = _await_discovery(
            ledger,
            state,
            hooks,
            forced_until,
        )
        if _should_stop_round(
            children,
            expired=expired,
            has_children=has_children,
        ):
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
        # Signal history is retired when a child is reaped, not when it stops
        # appearing in a scan. A `/proc` children read can transiently omit a
        # live, unreaped child as its siblings exit, and forgetting that child's
        # history would send it a second SIGTERM mid-shutdown. `_reap` clears a
        # pid's history at the moment it is reaped, which is also the earliest
        # point its pid can be reused.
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
