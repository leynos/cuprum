# Architectural decision record (ADR) 033: Bound an owned handle's lifetime independently of wait

Renumbered from 0032 on 2026-12-06 (duplicate number).

## Status

Accepted on 2026-12-04. A caller that holds a `RunningCommand` bounds the
child's lifetime with a caller-owned watchdog task that calls
`handle.wait(timeout=remaining)` against a spawn-inclusive monotonic deadline.
Cuprum adds no public option and no runtime machinery; the contract is
published here, in the users' guide, and in the design document, and it is
proved by tests.

## Date

2026-12-04.

## Context and problem statement

`SafeCmd.start()` spawns a child and returns an owned `RunningCommand` before
the child exits. The handle's `wait(timeout=...)` bounds one `wait()` call, and
a `timeout` passed to `start()` is only the default deadline for later waits:
the clock is measured from the wait that asks for one, not from the spawn. The
handle therefore enforces no deadline while it is merely held. A caller that
performs other work inside the ownership scope — a handshake with the child, a
barrier, a callback, or any long operation — can leave a wedged child running
without ever arming the wait-relative timeout.

The documented contract is not defective, and the gap is not
[#647](https://github.com/leynos/cuprum/issues/647)'s detached lifetime
transfer: the child stays owned throughout, and the question is only what
bounds it while the owner is not waiting. The owned handle was introduced in
[#437](https://github.com/leynos/cuprum/issues/437), process-group ownership in
[#438](https://github.com/leynos/cuprum/issues/438),
and post-exit drain deadlines in
[#533](https://github.com/leynos/cuprum/issues/533); all three retain their
existing contracts.

The concrete consumer is scripted-fake testing. A test deliberately holds a
child at a barrier, keeps its streams open, and pauses readers; the owner must
interact with the live child, yet still bound the child's total lifetime if the
next handshake never arrives. Without this contract every adopter builds a
watchdog of its own and has to reconcile that watchdog's cancellation, signals,
pipe draining, partial output, and final result with Cuprum's existing owner.
The related adoption is
[leynos/cmd-mox#469](https://github.com/leynos/cmd-mox/issues/469).

An outer `asyncio.timeout` around the whole interaction is the obvious
alternative. It cancels the caller's entire interaction scope, not just the
child, so it cannot preserve the interaction's partial state or distinguish
"the budget expired" from "the interaction failed" without additional
bookkeeping. It also does not compose with the handle's own teardown ordering:
the timeout's cancellation reaches the `async with` block, whose teardown is
shielded and completes, but the interaction that was making progress is gone.

The question is therefore narrower than "add a lifetime parameter". It is
whether the existing owner can be composed into a bounded lifetime that reuses
its settlement, stop serialization, draining, and terminal-outcome reporting —
or whether Cuprum needs a new lifecycle mechanism.

## Decision

The supported contract is a composition, stated here and published as an
executable recipe in the users' guide. It adds no runtime code.

### Deadline origin

The caller samples an absolute monotonic deadline before awaiting
`SafeCmd.start()`:

```python
deadline = time.monotonic() + budget
handle = await command.start(context=ExecutionContext(cancel_grace=grace))
```

The budget therefore includes admission, process creation, the `start` event,
and task attachment. The budget does not bound `start()` itself: a `start()`
that blocks for longer than the budget returns a handle whose first watchdog
wait has already elapsed, and the composition expires deterministically once
the handle exists. A caller that needs `start()` itself bounded needs an outer
deadline around that call, which is a separate question.

The watchdog coroutine computes its remaining budget as
`max(0.0, deadline - time.monotonic())` when it starts. The budget is read at
coroutine start rather than when the task is created, because a task may wait
for its first scheduling step; computing at creation would overstate the
remaining budget by that delay and let the run overshoot the deadline. Flooring
at zero is required because a non-positive timeout means "already elapsed" to
`wait()`, and preserves the deterministic expiry the streamed path documents
for the same value.

### The watchdog

The caller creates one named task before beginning the interaction:

```python
async def _watchdog_wait() -> CommandResult:
    return await handle.wait(timeout=max(0.0, deadline - time.monotonic()))


watchdog = asyncio.create_task(
    _watchdog_wait(),
    name="owned-handle-lifetime-watchdog",
)
```

The watchdog is the authoritative expiry signal. Its `wait()` expiry is an
ordinary wait-relative expiry: it stops the child down the existing `SIGTERM`,
cancel-grace, `SIGKILL` path, drains the streams exactly once, records the
`CommandResult`, and raises `TimeoutExpired` to the task that called it. No
separate watchdog, timer, signal, or teardown path is introduced, so the
existing stop serialization, settlement, and process-group policy all apply
unchanged.

The watchdog must not be cancelled. Cancelling the task cancels only that
caller's await of the shared settlement; the settlement is shielded and keeps
driving the run, and the child keeps running. A caller that wants to stop early
should leave the ownership context or call `terminate()` or `kill()`, not
cancel the watchdog.

### Observation rules

The terminal outcome and the exception are deliberately separate:

- The settlement publishes one `CommandResult`. Its `exit_code` is the real
  status the stop produced (`-15` for a cooperative `SIGTERM`, `-9` for an
  escalation or a `kill()`), and its captured streams are the output drained
  after the stop.
- The settlement's one terminal event is `settled`, whose `terminal_outcome`
  is `timeout`. The `exit` event is retained because the child was reaped
  through the ordinary path.
- The handle path emits no ancillary `timeout` event and writes no
  `cuprum.timeout` record. Those belong to the streamed `run()`, `run_sync()`,
  `lines()`, and pipeline paths, which report the expiry before their `exit` and
  `settled` events. An observer of a handle run therefore learns about the
  lifetime expiry from `terminal_outcome` on `settled`, and from the
  `TimeoutExpired` the watchdog task raised.
- A later `wait()`, `terminate()`, `kill()`, or `__aexit__` reads the recorded
  `CommandResult`; none of them re-raises the expiry. A concurrent unbounded
  `wait()` also receives the recorded result rather than the expiry, because
  the deadline belongs to the caller that named it.
- A positive deadline that fires after the child has already exited is not
  recorded as a timeout. The settlement may still be draining, and reporting
  `timeout` there would misdescribe a child that ended on its own. The watchdog
  then completes with the recorded result instead of raising. A non-positive
  deadline is exempt and always expires deterministically.
- A natural exit and an explicit `terminate()` or `kill()` are not separate
  outcomes. Each settles the child, and the watchdog then completes with the
  recorded result rather than raising. When the stop and the watchdog wake from
  the same settlement, the composition may reap the interaction task after the
  stop has already been delivered; the recorded result remains authoritative,
  and a later stop reads it. No expiry is recorded in either race.

### Precedence

When the interaction and the watchdog resolve together, the composition applies
this order:

1. The caller's cancellation, if one arrived.
2. The watchdog's lifetime `TimeoutExpired`, with the interaction's or block's
   exception chained as `__cause__` when one exists.
3. The interaction's or block's own exception.
4. Any other watchdog failure.
5. A foreground `wait(timeout=...)` is an interaction operation, not a fifth
   source of authority. If its clock expires first, it stops the child and
   unwinds; when the watchdog completes without expiring, the composition joins
   the interaction rather than reaping it, so that expiry is delivered as the
   block error under rule 3. The interaction must finish once the child has
   settled. The join is cancellation-resistant, so a caller that cannot
   guarantee the interaction finishes must bound it itself. If the watchdog's
   own expiry wins, it is authoritative; a foreground wait that has not yet
   raised may be reaped, and the recorded result is authoritative. A caller
   that must observe its own wait expiry issues that wait as the raced
   interaction.

The watchdog is always joined before any of these is raised, so its exception
is retrieved and no "Task exception was never retrieved" report is left behind.
The join retries `asyncio.shield(watchdog)` after every cancellation until the
task is done, then re-raises the first cancellation. Successful early
completion is not a cancellation: the watchdog completes with the recorded
result once the context exit has settled the child, and that result is joined
and reaped in the same way.

The interaction is cancelled before the ownership context is left when the
watchdog expires or the caller cancels, and joined after it. A cleanup that
awaits the child's settlement therefore cannot keep the child alive until the
deadline: the context exit stops the child first, and only then is the cleanup
awaited. When the watchdog completes without expiring, the child has already
settled, so the interaction is joined without being cancelled and its own
outcome is delivered. Neither the context exit nor the outer cancellation
handler cancels the interaction a second time, because a second cancellation
would interrupt a cleanup that is still unwinding and could discard the failure
it was about to raise. A caller cancellation still reaches the caller after
both tasks are joined, including when it coincides with the interaction
finishing as cancelled: a `Task.cancelling()` count sampled before the join is
the witness, because the surfaced `CancelledError` alone cannot distinguish the
two sources, and a count the caller already kept is history rather than a new
request. A caller that catches `CancelledError` and continues must clear the
count with `Task.uncancel()`; otherwise the precondition for that distinction
does not hold. A kept interaction that ends on its own as cancelled is an
outcome, not a successful value.

### Overshoot and containment

The budget is a stop deadline for a child that is still running, not a minimum
lifetime: early completion can stop the child sooner, and cleanup can finish
later. It is not a wall-clock promise. Expiry is a request to stop; the actual
end can overshoot by at least the following, and the run cannot finish before
the cleanup those steps require:

- the `cancel_grace` window between `SIGTERM` and `SIGKILL` (0.5 s by default);
- the uncapped direct reap (`_await_process_exit`) after the forced signal;
- the one-second cap on owned-group settlement after `SIGKILL`
  (`_POST_KILL_SETTLEMENT_S`);
- the 0.25 s capture end-of-file (EOF) grace (`_CAPTURE_EOF_GRACE_S`) when a
  descendant still holds a pipe;
- the stdin writer's reclaim budget, derived from the 0.5 s close grace and
  the 0.25 s settle steps (`_STDIN_RECLAIM_BUDGET_S`, 1.25 s in total);
- event-loop scheduling delays.

No code path in the composition can enforce a hard wall-clock bound, and none
claims to. The join is cancellation-resistant, so an outer cancellation cannot
bound it. A caller that needs a hard limit must treat the expiry as the start
of cleanup and provide a separately enforceable supervision boundary, such as
the external process watchdog the tests use.

The published recipe fixes `INHERIT`, so the composition itself has no
group-signalling path and cannot signal an unrelated process group. `OWN_GROUP`
is an existing opt-in policy on the handle; the composition neither introduces
nor widens its residual, and the recipe does not use it. The `OWN_GROUP`
lifetime cases exercise the existing teardown policy rather than a group signal
added by this decision.

Containment is unchanged from the existing policy:

- `ProcessGroupPolicy.INHERIT` never signals a process group. Expiry stops the
  direct child only. A descendant that inherited the pipes can survive and hold
  them open; the EOF grace bounds the wait, not the descendant.
- `ProcessGroupPolicy.OWN_GROUP` signals the group the child led. A
  descendant that calls `setsid()` or `setpgid()` escapes the group and is
  outside the guarantee.
- `OWN_GROUP` retains both process-group identifier (PGID) reuse windows:
  the group can empty and the identifier be recycled onto an unrelated group
  before the liveness probe, and again between the probe and the signal. The
  probe is a veto, never a licence; see the identity addenda in
  [ADR-021](adr-0021-process-group-ownership.md). A lifetime expiry adds no new
  group-signalling path, so it neither widens nor narrows that residual.
- `OWN_GROUP` remains unavailable on Windows, where the policy is rejected at
  spawn. `INHERIT` works on Windows, but the composition's real-child tests are
  POSIX-only because they need real signals and process groups.

## Consequences

- Adopters gain a documented, tested recipe for a spawn-inclusive lifetime
  without a new public option or a second lifecycle implementation.
- The wait-relative contract is untouched: `start(timeout=T)` still supplies
  a default duration for each `wait()`, and `wait(timeout=T)` still bounds one
  call. Compatibility tests pin both.
- Expiry is observed as `TimeoutExpired` by the watchdog task and as
  `terminal_outcome: timeout` on `settled`; it is not reported through the
  streamed path's ancillary `timeout` event or `cuprum.timeout` record. That
  asymmetry is now documented rather than implied.
- The composition depends on four handle guarantees: one shared settlement,
  per-caller deadlines, settlement surviving a cancelled waiter, and recorded
  results remaining readable after expiry. Those are stated as maintenance
  requirements in the developers' guide.
- Callers remain responsible for joining the watchdog and for their own
  interaction's cancellation. The library does not own the watchdog task and
  will not reap it on the caller's behalf.
- No hard wall-clock guarantee is made, and the documented overshoot sources
  bound what a caller may infer from the budget.

## Rejected options

1. **A new `start(lifetime=...)` option.** Rejected for this increment. It
   would duplicate deadline propagation, watchdog ownership, telemetry, and
   cancellation semantics that the existing wait already provides, and it would
   create a second lifetime mechanism whose interaction with
   `wait(timeout=...)`, teardown, and control operations would need its own
   precedence rules. The composition is sufficient for the concrete consumer.
   Reopen this option if at least two independent adopters need a lifetime
   bound that the composition cannot express, or if the join itself proves
   error-prone enough that a library-owned watchdog is justified.
2. **An outer `asyncio.timeout` around the interaction.** Rejected. It
   cancels the caller's whole interaction scope rather than stopping the child,
   so partial interaction state and the distinction between expiry and
   interaction failure are lost. It also composes poorly with the handle's
   shielded teardown, which completes after the interaction has already been
   cancelled. Reopen only if the interaction is a single await with no state to
   preserve, in which case the outer timeout is a caller's local choice and not
   a Cuprum contract.
3. **A library-owned watchdog armed at spawn.** Rejected. It would change the
   documented ownership model: a caller that holds a handle without waiting
   would acquire a deadline it did not ask for, and `start(timeout=...)` would
   silently become a lifetime bound. That is the compatibility break this
   decision exists to avoid.
4. **Reusing `start(timeout=...)` as a lifetime bound.** Rejected for the same
   reason. The existing parameter is documented and tested as a per-wait
   default; changing its origin would alter every existing handle's semantics.
5. **Detached lifetime transfer
   ([#647](https://github.com/leynos/cuprum/issues/647)).** Not applicable. The
   child remains owned by the handle; the composition adds a bound during the
   period the owner is not waiting, not a way to give the child away.
