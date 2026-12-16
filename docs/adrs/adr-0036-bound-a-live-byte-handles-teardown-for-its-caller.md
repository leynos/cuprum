# Architectural decision record (ADR) 036: Bound a live byte handle's teardown for its caller

## Status

Accepted on 2026-12-16. A caller sets `ExecutionContext.teardown_timeout`, and
a live byte handle's `async with` teardown returns control at that bound while
the same stop, reap, and settlement continue under a supervised task and report
the overrun on the `teardown_error` observe event with `operation="reap"`.

## Date

2026-12-16.

## Context and problem statement

`SafeCmd.start_bytes()` returns a `RunningBytesCommand` that owns one child.
Leaving the `async with` block tears that child down: `SIGTERM`, the
`ExecutionContext.cancel_grace` window, then `SIGKILL`, then a wait for the
child to be reaped. The grace window is bounded. The reap is not.

`cuprum/_process_lifecycle.py` shields the whole teardown, and that shield waits
`while not task.done()` with no ceiling. The escalation path waits on
`target.wait_for_exit()` with no ceiling either, and a handle's execution
bundle deliberately carries no deadline, so the settlement's own exit wait is
unbounded too. A child the kernel is holding in uninterruptible sleep — `D`
state, with `SIGKILL` delivered only when its kernel wait finishes — therefore
keeps every one of those waits outstanding, and keeps the caller with them.

The consequence is a stalled supervisor rather than a leaked process. A
long-lived observer or stream owner that cancels one generation of a child and
awaits its teardown cannot start the next generation until the reap returns.
The adopter that raised this had previously bounded that wait with a
seven-second backstop in its own adapter, and that backstop abandoned the reap
and leaked an unreaped child — the failure a caller must not cause. Neither
option is acceptable: an unbounded caller and an abandoned child are two ways
of losing the same guarantee.

[ADR-033](adr-0033-owned-handle-lifetime-budget.md) bounded a *different*
quantity: how long a held handle may keep a child alive at all, composed by the
caller from `wait(timeout=...)` with no runtime machinery. This decision is
about the teardown that follows a lifetime's end, which the caller cannot
compose from the public surface because the teardown is shielded and internal.

## Decision drivers

- A caller that supervises generations needs progress with a ceiling, without
  giving up the reaping guarantee.
- The child must still be reaped. Abandoning it is the defect this must not
  reintroduce.
- The default must not change. A caller that never asked for a bound keeps
  wait-through cleanup and keeps receiving teardown failures as exceptions.
- The arbitration the current teardown states — a cancellation outranks a
  failure, a stop's failure outranks a settle's, a block's exception suppresses
  an ordinary teardown failure — must be preserved exactly.
- The overrun must be observable, on the channels operators already read.

## Options considered

### Option A: abandon the reap at the bound

Bound the caller's wait and let a task nobody retains finish the reap. This is
what the adopter's in-house adapter did, and it is the option the issue
explicitly rejects: a task nothing awaits can be garbage-collected mid-flight,
leaving an unreaped child, and a failure in it surfaces later as an unretrieved
task exception attributed to loop shutdown.

### Option B: cancel the settlement at the bound

Cancel the settlement task so the caller can proceed. Rejected because the
settlement is the only thing that reaps the child and drains its streams. It is
shielded from every waiter's cancellation precisely so this cannot happen, and
cancelling it would trade the reap for the bound.

### Option C: bound each step separately

Give the stop and the settle their own bounds. Rejected because the two are one
arbitration unit: a bound expiring between them would skip the settle, which is
the half-owned state `_settle_teardown` exists to prevent.

### Option D: bound the pair, and supervise the remainder

Run the existing pair in one task, await it against one absolute deadline, and
when the deadline expires retain the task and report the handoff. The caller
proceeds; the child is still reaped; the overrun is visible.

### Option E: bound the child with a hard kill sequence

Ask the kernel to reap faster, or retry the signal. Rejected: `SIGKILL` has
already been delivered, and a `D`-state child is not unkillable — the signal is
delivered when its kernel wait ends. There is nothing further to ask of the
child, so the only remaining question is how long the *caller* waits.

*Table 1: Options weighed against the reaping guarantee and the default.*

| Option | Bounds the caller | Keeps the reap | Default unchanged |
| ------ | ----------------- | -------------- | ----------------- |
| A      | Yes               | No             | Yes               |
| B      | Yes               | No             | Yes               |
| C      | Partly            | No             | Yes               |
| D      | Yes               | Yes            | Yes               |
| E      | No                | Yes            | Yes               |

## Decision outcome / proposed direction

Option D. `ExecutionContext` gains a trailing `teardown_timeout` field, and
`RunningBytesCommand.__aexit__` uses it when it is set. The supervised work is
`_settle_teardown` itself, run in a task the caller stops waiting for:

1. The pair runs in one task, so the stop and the settle cannot be separated.
2. The caller awaits that task through `asyncio.wait` against one absolute
   deadline. `asyncio.wait` never cancels the task it is given, which is what
   makes the wait a supervision rather than a cancellation, and one absolute
   deadline is what stops a cancellation from renewing the budget.
3. When the deadline expires, the task is retained in a module-level strong
   reference set with a done callback that retrieves its outcome, and the
   handoff is reported once on the `teardown_error` observe event with
   `operation="reap"` and on the `cuprum.lifecycle` log channel.
4. A cancellation the caller absorbed while waiting is re-raised, so the
   request is honoured rather than lost.
5. A teardown that finishes inside the bound raises exactly what the unbounded
   path raises. The bound is a ceiling, not a mode.

With the field left `None`, `__aexit__` delegates to the shared base and
nothing here runs.

## Goals and non-goals

The goal is a caller-facing ceiling on one handle family's teardown that keeps
the child supervised and reports the overrun.

Out of scope: bounding the child, replacing `cancel_grace`, changing
`RunningCommand`'s published teardown, bounding the settlement of a `wait()`
deadline, and any new public export beyond the context field and the `reap`
operation label.

## Known risks and limitations

- The bound bounds the caller, not the event loop, and not a later control
  call. `asyncio.run()` cancels every task still pending when it closes the
  loop and then *waits* for those cancellations to complete. A supervised task
  cancelled that way re-enters the shielded, unbounded wait of its own cleanup,
  so shutdown can block for as long as the post-`SIGKILL` reap does. The done
  callback records `teardown_abandoned` only if the task reaches completion; a
  reap that never completes keeps the task pending and the callback never runs.
  This wait already exists on the base path — a caller that awaited teardown
  indefinitely has the same exposure — and this change does not resolve it; it
  is stated here so the limitation is not mistaken for one the bound removes.
- By the same mechanism, a later `terminate()` or `kill()` on the same handle
  queues behind `stop_lock` and can stay blocked while a supervised reap is
  outstanding, even with a bound set.
- A failure discovered after the handoff is not raised to the caller. It reaches
  an operator on `teardown_error` and the log channel. This is the documented
  trade, and it is why the option is opt-in.
- A bound shorter than `cancel_grace` returns control before `SIGKILL` is sent.
  The escalation still happens; only the caller stopped waiting for it.
- `teardown_timeout` joins the builder's reserved keywords automatically, since
  the reserved set is derived from the dataclass fields. A child flag of that
  name is now refused, with the documented `TypeError`.

## Architectural rationale

The decision keeps the library's ownership story intact: one task reaps the
child, that task is never cancelled by a waiter, and whoever stops awaiting it
still leaves it reachable. It reuses the arbitration the teardown already
states rather than restating it, so the bounded and unbounded paths cannot
drift. And it reports the one fact the caller can no longer receive — the
eventual ending — on the channel the teardown vocabulary already owns, rather
than inventing a second one.
