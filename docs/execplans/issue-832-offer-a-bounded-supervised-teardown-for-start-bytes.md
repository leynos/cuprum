# Offer a bounded, supervised teardown for `start_bytes` (#832)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE

## Purpose / big picture

`SafeCmd.start_bytes()` returns a `RunningBytesCommand` that owns a child
process. Leaving the `async with` block tears the child down: `SIGTERM`, a
grace window (`ExecutionContext.cancel_grace`), then `SIGKILL`, then a wait for
the child to be reaped. The grace window is bounded. The reap is not. A child
that does not act on `SIGKILL` — a process in uninterruptible sleep, `D` state,
whose kernel wait has not yet finished — leaves the teardown waiting with no
ceiling, and the caller with it.

That matters for a caller that owns a long-lived child one generation at a
time. An observer or stream owner that cancels one generation and awaits its
teardown cannot start the next generation until the reap returns. The adopter's
previous in-house adapter bounded that wait with a seven-second backstop, but
the backstop abandoned the reap and leaked an unreaped child, which is the
failure a caller must not cause.

After this change, a caller can set a *caller-facing* bound on the teardown of
a live byte handle:

```python
context = ExecutionContext(cancel_grace=3.0, teardown_timeout=5.0)
async with await command.start_bytes(context=context) as handle:
    ...  # the caller can now cancel this block and still make progress
```

When the bound expires, Cuprum reports the handoff on the existing
`teardown_error` observe event, keeps a supervised background task driving the
same stop, reap, and settlement to completion, and returns control to the
caller. Both halves of the current guarantee survive: the caller's wait is
bounded, and the child is still reaped, so no waiter is leaked. The trade is
explicit and documented: a teardown failure discovered after the bound reaches
an operator through the event and log channels rather than being raised to the
caller.

Nothing changes by default. `teardown_timeout` is `None` unless a caller sets
it, and `None` means today's wait-through-cleanup contract, unchanged for both
`RunningCommand` and `RunningBytesCommand`.

Observable success looks like this. In a repository checkout, after the change:

```plaintext
make check-fmt && make lint && make typecheck && make test
...
all gates pass
```

and the new unit tests show, with a gated child double that never publishes an
exit, that `__aexit__` returns while the reap gate is still closed, that
exactly one `teardown_error` event carrying `operation="reap"` was emitted, and
that opening the gate afterwards lets the supervised task record the settled
result. The same tests show that with `teardown_timeout=None` no handoff event
appears at all.

## Conformance basis

- Governing issue: [#832](https://github.com/leynos/cuprum/issues/832), whose
  body carries the coding plan this document elaborates (Tasks 1–3).
- Accepted decisions the work must respect: [ADR-032][adr-032-gh] (owned live
  byte streams and the settlement contract), [ADR-033][adr-033-gh] (a
  caller-owned bound on lifetime, added by composition rather than runtime
  machinery), and [ADR-021][adr-021-gh] (what a teardown signals).
- `AGENTS.md`, "Architecture and operational boundaries": for streams,
  subprocesses, retries and background tasks, define size limits, deadlines,
  ownership, cancellation and cleanup; a timeout does not bound accumulated
  bytes; include waiting and cleanup in the operation's budget; keep locks
  narrow and ordered.
- `AGENTS.md`, "Refactoring heuristics & workflow", abstraction policy: sweep
  for equivalent behaviour before adding a helper, document its scope and reuse
  policy, and record the decision in the design documentation.
- `docs/users-guide.md`, the live-byte-stream and teardown-diagnostics
  contracts, which this change extends.

Trace chain:

```plaintext
ISSUE-832 -> ADR-037 -> EP-M1..EP-M5 -> cuprum/unittests/test_byte_teardown_bound.py
```

## Context and orientation

Cuprum is a Python package at the repository root (`cuprum/`), with in-package
unit tests under `cuprum/unittests/`, behavioural tests under
`tests/behaviour/` driven by `pytest-bdd` features in `tests/features/`, and
documentation under `docs/`. The gates are Make targets: `make check-fmt`,
`make lint`, `make typecheck`, `make test`, `make markdownlint`, and
`make nixie`. The documentation example gate executes every fenced Python block
preceded by `<!-- tested-example: name -->` in `README.md`,
`docs/users-guide.md`, `docs/v0-2-0-migration-guide.md`, and
`docs/scripting-standards.md`; the parser is
`tests/behaviour/_documentation_examples_support.py` and the runner is
`tests/behaviour/test_documentation_examples_behaviour.py`. A fence marked
`<!-- illustrative-example: name -->` is not executed, but the document must
justify it in a bullet that names it.

The teardown path this change touches runs in this order.

`RunningBytesCommand` (`cuprum/_byte_stream/handle.py`) subclasses
`_OwnedCommandHandle` (`cuprum/_process_handle/base.py`). That base class
implements `__aexit__` as one call:

```plaintext
await _settle_teardown(self._stop(None), self._settlement.outcome, exc)
```

`_settle_teardown` (`cuprum/_process_handle/settle.py`) runs two shielded steps
and arbitrates between them: a cancellation outranks an ordinary failure, and
the stop's failure outranks the settle's. `_run_shielded_step` and
`_settle_shielded` (`cuprum/_process_lifecycle.py`) implement the shield. They
create a task, `await asyncio.shield(task)`, and on cancellation re-enter
`while not task.done(): await asyncio.wait((task,))` — an unbounded wait. That
loop is the issue's first piece of evidence.

`_stop` acquires `_HandleRun.stop_lock` and calls `_terminate_shielded`
(`cuprum/_process_handle/control.py`), which wraps `_terminate_process`
(`cuprum/_process_lifecycle.py`). `_terminate_process_with_wait` probes, sends
`SIGTERM`, waits `cancel_grace` for the target to settle, and on expiry calls
`_escalate_after_grace` (`cuprum/_process_signal.py`), which sends `SIGKILL`
and then `_settle_after_escalation` awaits `target.wait_for_exit()`. For a
handle that target is `_await_process_exit(process)` — an unbounded wait for
the child's status. That is the second, and decisive, unbounded wait.

The settle step is `_Settlement.outcome`
(`cuprum/_process_handle/settlement.py`), which starts (once) and awaits the
one settlement task. For a byte handle that task is `_settle_bytes_handle_run`
(`cuprum/_byte_stream/settlement.py`), which waits for the exit again through
`_wait_for_exit_code_within_timeout` (`cuprum/_subprocess_deadline.py`),
reconciles the run's tasks, publishes the readers' terminal states, and records
the `BytesCommandResult`. A handle's execution bundle carries no deadline
(`_build_handle_execution` clears it in `cuprum/_process_handle/tasks.py`), so
this wait is unbounded too.

Two facts about that machinery shape the design.

First, the settlement task is *already* a supervisor. It is created once,
shielded from every waiter's cancellation, and retained on the `_Settlement`
record until it records an outcome. If a caller stops awaiting it, nothing
cancels it and it keeps running. So "hand the outstanding reap to a supervised
background task" does not mean writing a new reaper; it means the existing work
must not be cancelled and must be kept reachable until it finishes.

Second, the two steps are ordered by `_settle_teardown`, which exists because
"reaping without settling is the half-owned state the handle exists to
prevent". A bounded teardown must therefore bound the *pair*, not each step
independently, or a bound expiring between them would skip the settle.

`ExecutionContext` (`cuprum/sh/execution.py`) is the natural home for the new
option: it already carries `cancel_grace` and `native_pump_cleanup_grace`, both
of which bound a caller's wait for cleanup. Its fields are appended, never
inserted, because a positional construction would otherwise rebind an existing
argument — a hazard the module already documents.

Two bounded-teardown precedents exist and neither fits. The capture EOF grace
(`docs/users-guide.md`, "Timeouts") bounds a drain and then *cancels* the
readers, which is right for readers nothing else owns. The native-pump cleanup
grace cancels a caller's wait and defers descriptor cleanup to a completion
callback, but it governs a descriptor, not a child process that must be reaped.
This change needs the reaping guarantee kept, not traded.

Sizing survey. The touched production files are `cuprum/sh/execution.py` (388
lines, 12 to add), `cuprum/_process_handle/settle.py` (222 lines, ~45 to add),
`cuprum/_process_handle/base.py` (335 lines, 0 to 5),
`cuprum/_byte_stream/handle.py` (178 lines, ~20 to add), and one new module
(`cuprum/_teardown_supervisor.py`, ~110 lines). `cuprum/_process_lifecycle.py`
is exactly at the 400-line ceiling and cannot grow; that is why the supervisor
is its own module. Tests go to one new support module (~130 lines) and one new
test module (~230 lines, under the 400-line test ceiling but kept focused on
the new contract). Documentation is the largest surface by line count: an ADR,
a design subsection, a users' guide section, a migration-guide subsection, a
changelog entry, a roadmap entry, and index updates. Comparable recent plans
(`docs/execplans/issue-820-...md`) were dominated by documentation too, and
their budgets were not revised, so the initial budgets below are set from this
survey rather than from a small estimate.

## Constraints

- `cuprum/_process_lifecycle.py` must not grow; it is at the 400-line ceiling.
  The shared shield helpers (`_shielded_cleanup`, `_run_shielded_step`,
  `_settle_shielded`) keep their current contracts: they are used by more than
  twenty call sites, and none of them may change behaviour.
- The default contract must not change. With `ExecutionContext.teardown_timeout`
  left at `None`, `RunningBytesCommand.__aexit__` must run exactly the path it
  runs today, with no extra task, event, log record, or clock read.
- `RunningCommand` (the text handle) keeps its documented wait-through-cleanup
  teardown. The bound is opt-in and lives at the byte handle boundary.
- The supervised work must reuse the existing stop and settlement arbitration.
  No raw process waiter, no cancellation of the settlement or settlement
  driver, no synthesized `CommandResult`, and no reset of the budget after a
  cancellation.
- Every emitted diagnostic must be best-effort and must not displace the
  exception the caller is unwinding (`_safe_emit`, `_emit_record`).
- The `teardown_error` `operation` label must stay inside the bounded set the
  metrics adapter reads, and the drift guard in
  `cuprum/unittests/test_reclaim_reporting.py` must be extended deliberately
  rather than loosened.
- `ExecutionContext` fields are appended, never inserted; the new field is the
  last one.
- All prose is en-GB-oxendict; all code follows the repository's NumPy
  docstring, typing, CQRS, and 400-line rules.

## Tolerances (exception triggers)

- Scope: escalate if the change needs more than 6 production files or more
  than 700 net production lines (excluding ExecPlan files).
- Scope: escalate if the change needs a new public export beyond
  `ExecutionContext.teardown_timeout` and the `reap` operation label.
- Tests: escalate if proving the bound requires a privileged kernel stall, a
  `D`-state child, or a wall-clock sleep longer than 0.5 s inside the suite.
- Design: escalate if the supervisor cannot reuse `_settle_teardown`, or if
  the existing shield helpers would have to change contract.
- Dependencies: any new runtime or development dependency is out of scope; stop
  and escalate.
- Documentation: escalate if a published example cannot be executed and the
  illustrative-exclusion rule cannot honestly justify it.
- Iteration: escalate after three failed attempts to make one gate pass for
  reasons that are not obviously mechanical.
- Budgets are enforced per category and independently. Code (production plus
  tests) 700 net lines, configuration 0 net lines, documentation 900 net lines.
  ExecPlan files are excluded from every budget and from file counts.

## Risks

- Abandoning the caller's wait may leave the child unreaped when the event loop
  itself ends. Mitigation: document the limitation plainly — the bound bounds
  the caller, not the loop's lifetime; a supervised task that outlives
  `asyncio.run()` is cancelled by the runner, which is the same state a
  cancelled caller would have produced before this change.
- A supervised task that nobody awaits is a classic source of "Task exception
  was never retrieved". Mitigation: a strong-reference registry plus a done
  callback that retrieves the outcome, checks `cancelled()` before
  `exception()`, and reports failures on the log channel.
- The bound could mask a real teardown failure that arrives late. Mitigation:
  report it on the `cuprum.lifecycle` log channel with a stable action name,
  and state the trade in the users' guide, the migration guide, and the ADR.
- A bound shorter than `cancel_grace` returns control before `SIGKILL` is sent.
  Mitigation: document that the supervised task still escalates; the bound
  bounds the caller, not the child.
- Reusing `stop_lock` across the handoff could deadlock a later public stop.
  Mitigation: the handoff changes no locking; the supervised task keeps the
  lock exactly as the inline path does. A later `terminate()` or `kill()`
  therefore queues behind the same lock and can stay blocked for as long as the
  post-`SIGKILL` reap does — the bound bounds the *caller that set it*, not a
  later control call, and that reap has no ceiling. State this plainly in the
  users' guide; it is a limitation the change neither introduces nor resolves.
- The byte handle's settlement needs a real drain to exercise end to end.
  Mitigation: reuse the existing stub consumers and the production record
  assembly, as `cuprum/unittests/_running_command_support.py` already does for
  the text handle.
- `teardown_timeout` joins the reserved builder keywords automatically (it is
  derived from `dc.fields(ExecutionContext)`), so a child flag of that name is
  now refused. Mitigation: name it in the users' guide's field list; the change
  is additive and fails loudly with the documented message.

## Plan of work

### EP-M1: the opt-in field and its validation

Add `teardown_timeout: float | None = None` as the last field of
`ExecutionContext` in `cuprum/sh/execution.py`, validated by the existing
`_validate_timeout` helper in `__post_init__` (finite, non-negative, coerced to
float), with a NumPy `Attributes` entry stating that it bounds the caller's
wait for a live byte handle's teardown, that `None` waits through cleanup, and
that it does not bound the child. Extend
`cuprum/unittests/test_context_timeouts.py` with a parametrized table over
accepted (`None`, `0`, `0.25`, an int) and rejected (`inf`, `-0.1`) values.

End state: the field exists, validates, and is inert. Acceptance: the new table
passes; `make lint` for the touched modules passes.

### EP-M2: the supervised teardown primitive

New module `cuprum/_teardown_supervisor.py` owning one thing: a teardown the
caller has stopped waiting for. It holds a module-level strong-reference set of
supervised tasks, a `_TeardownHandoff` frozen record (observation, pid, bound),
and two commands: `adopt` (retain the task, attach a done callback) and the
done callback itself (retrieve the outcome, log completion or failure on the
`cuprum.lifecycle` logger with stable `cuprum_action` values). It also owns
`report_handoff`, which emits the single `teardown_error` event with
`operation="reap"`, `pid`, `error_type="TimeoutError"`, and a `note` naming the
bound, through `_safe_emit`.

`cuprum/_process_handle/settle.py` gains `_settle_teardown_bounded`, which
mirrors `_settle_teardown` but runs the pair in one task and bounds the
caller's await of it. It must: create the task once; await
`asyncio.wait((task,))` against an absolute deadline computed once, so a
cancellation cannot reset the budget; absorb `CancelledError` while the task is
still running and re-raise the captured cancellation once it finishes or the
bound expires; on expiry adopt the task and report the handoff; on completion
use the existing `_arbitrate` rule unchanged. Cancellation therefore still
outranks an ordinary failure, and the block's exception still suppresses a
teardown failure.

Add `"reap"` to `_TEARDOWN_OPERATIONS` in `cuprum/_reclaim_reporting.py` with a
comment naming its emitter and distinguishing it from the reclaim categories,
and extend the drift guard in `cuprum/unittests/test_reclaim_reporting.py`.

End state: a bounded teardown exists and is callable, with its seam tests
failing first and then passing. Acceptance: the new seam tests pass; the
existing `test_settle_arbitration.py` cases still pass unchanged.

### EP-M3: wire the bound to the byte handle's context exit

Override `__aexit__` in `cuprum/_byte_stream/handle.py`. When
`self._run.execution.ctx.teardown_timeout` is `None`, call
`super().__aexit__(exc_type, exc, traceback)` — the shared path, untouched.
Otherwise call `_settle_teardown_bounded` with the handle's stop, its
settlement, the block's exception, and the bound read from the context.
Document the override in the class docstring: what the bound covers, what it
does not, and that a late failure is reported rather than raised.

End state: the opt-in bound is reachable through the public API. Acceptance: a
handle-level test shows the block exiting before the reap gate opens, and the
supervised task settling after it does.

### EP-M4: documentation

- New ADR
  `docs/adrs/adr-0037-bound-a-live-byte-handles-teardown-for-its-caller.md`
  following the repository ADR template: status, date, context, drivers,
  options considered (abandon the reap; cancel the settlement; bound at the
  handle; bound the child), decision outcome, migration, risks, rationale.
- `docs/users-guide.md`: a new subsection under the live-byte-stream material
  stating the contract, with an illustrative fence plus its justifying bullet (a
  `D`-state child cannot be produced in a published example); update the
  `ExecutionContext` field list in "Execution options are not child flags"; add
  `reap` to both operation vocabularies (the teardown-diagnostics list and the
  `cuprum_teardown_errors_total` label list).
- `docs/v0-2-0-migration-guide.md`: a subsection under "Upgrading from
  0.2.0-beta3" describing the additive option and who should set it.
- `CHANGELOG.md`: an `### Added` entry under `## [0.2.0-beta4]`.
- `docs/roadmap.md`: an `## Unreleased` entry with sub-tasks, pointing at the
  ADR.
- `docs/cuprum-design.md`: a subsection in the teardown/settlement area
  recording the decision and referencing ADR-037.
- `docs/developers-guide.md` and `docs/repository-layout.md`: the new module's
  responsibility and the supervision convention.
- `docs/contents.md`: index the ADR and this ExecPlan.

End state: the change is documented where the repository expects it. Acceptance:
`make markdownlint`, `make nixie`, and the documentation example gate pass.

### EP-M5: gates and delivery

Run the full local gate sequence in order, then push and open a draft pull
request. Acceptance: `make check-fmt`, `make lint`, `make typecheck`,
`make test`, `make markdownlint`, `make nixie` all pass on the commit that is
pushed.

## Concrete steps

All commands run from the repository root of the worktree.

1. Write the red tests first: the seam tests in
   `cuprum/unittests/test_byte_teardown_bound.py` and the support doubles in
   `cuprum/unittests/_byte_teardown_support.py`. Run them and confirm they fail
   for the expected reason:

   ```plaintext
   uv run pytest cuprum/unittests/test_byte_teardown_bound.py -q
   E   AttributeError: ... has no attribute 'teardown_timeout'
   ```

2. Implement EP-M1, re-run the focused tests, then run:

   ```plaintext
   uv run pytest cuprum/unittests/test_context_timeouts.py -q
   ```

3. Implement EP-M2 and EP-M3, then re-run the focused module and the existing
   arbitration and teardown modules:

   ```plaintext
   uv run pytest cuprum/unittests/test_byte_teardown_bound.py \
       cuprum/unittests/test_settle_arbitration.py \
       cuprum/unittests/test_running_command_lifecycle_waits.py \
       cuprum/unittests/test_live_byte_stream_cancellation.py -q
   ```

4. Commit the code milestone, then write EP-M4 and run:

   ```plaintext
   make fmt
   make check-fmt
   make markdownlint
   make nixie
   ```

5. Run the full gates in order, capturing each to a log:

   ```bash
   set -o pipefail
   make check-fmt 2>&1 | tee /tmp/check-fmt-cuprum-issue-832.out
   make lint 2>&1 | tee /tmp/lint-cuprum-issue-832.out
   make typecheck 2>&1 | tee /tmp/typecheck-cuprum-issue-832.out
   make test 2>&1 | tee /tmp/test-cuprum-issue-832.out
   ```

   `pipefail` is what makes the transcript usable as evidence: without it a
   pipeline reports `tee`'s status, so a failing gate and a passing one look
   the same at the prompt. Read each gate as failed unless the shell said
   otherwise.

6. Push over SSH and open the draft pull request with `Closes #832` in the
   summary, `(#832)` in the title, and the Lody session link under
   `## References`.

## Validation and acceptance

The contract is proved at two seams and checked for non-interference at a third.

- Bounded caller wait. A seam test drives `_settle_teardown_bounded` with a
  stop that blocks on an `asyncio.Event` the test controls. The call returns
  while that event is still unset. The assertion is ordering, not a measured
  duration: a started-but-unreleased gate is conclusive, whereas a tolerance
  would be flaky.
- Supervision. After the returning call, the stop task is still pending; the
  test opens the gate and awaits a completion event the settle factory sets.
  The supervisee then finishes, and a subsequent turn shows no pending tasks
  and no unretrieved exception.
- Diagnostics. The call emits exactly one `teardown_error` event, with
  `operation == "reap"`, `pid` matching the child,
  `error_type == "TimeoutError"`, and a `note` naming the bound. `settled` is
  emitted later by the settlement, never at handoff.
- Non-interference. With `teardown_timeout=None` the same gated stop makes the
  caller wait, no `teardown_error` event appears, and no supervised task is
  retained — which is what stops the handoff path from firing on every teardown.
- Escalation survives. With a bound shorter than the grace, the gated stop
  still receives `SIGKILL` after the grace, proving the handoff does not
  truncate the escalation.
- Cancellation precedence. A cancelled caller still sees `CancelledError`
  after the task finishes, and still sees it when the bound expires first.
- Handle routing. `RunningBytesCommand.__aexit__` uses the shared path when
  the field is `None` and the bounded path when it is set, proved by driving a
  real handle assembled from the production record with a stub child and stub
  consumers.

## Idempotence and recovery

Every step is re-runnable. The new tests use `asyncio.run` per case and gates
that are always released in a `finally`, so a failed assertion cannot strand a
supervised task for the next case. The supervised-task registry is module-level
and drains itself through the done callback; a test that leaks an entry is
detected by the "no pending tasks" assertion rather than silently tolerated. If
a gate hangs, re-run the single test module with `uv run pytest ... -q -x`; the
suite's 30-second `pytest-timeout` reports the stalled case by name rather than
wedging the session. No destructive step is involved, and no persisted state is
touched.

## Progress

- [x] Survey the teardown path, the shield helpers, the settlement record, and
      the byte settlement task.
- [x] Draft this ExecPlan.
- [x] EP-M1: add and validate `ExecutionContext.teardown_timeout`.
- [x] EP-M2: add the supervisor module and `_settle_teardown_bounded`.
- [x] EP-M3: route `RunningBytesCommand.__aexit__` through the bound.
- [x] EP-M4: ADR, design, users' guide, migration guide, changelog, roadmap,
      indexes.
- [x] EP-M5: full gates, push, draft pull request.

## Surprises & Discoveries

- The settlement task is already a supervisor. It is created once, shielded
  from every waiter's cancellation, and retained on the `_Settlement` record.
  The handoff therefore adds retention and reporting, not a second reaper.
- `cuprum/_process_lifecycle.py` is exactly 400 lines, the repository ceiling,
  so the supervisor cannot live beside the shield helpers it complements.
- `teardown_timeout` joins the builder's reserved keywords automatically,
  because `_CONTEXT_OPTIONS` is derived from `dc.fields(ExecutionContext)`. The
  drift guard in `cuprum/unittests/test_sh.py` therefore needs no edit, but the
  users' guide's handwritten field list does.
- The 400-line ceiling bit harder than the survey predicted:
  `cuprum/sh/execution.py` was at 388 lines, and the field plus its
  `Attributes` entry and validation took it to 401. The surrounding docstrings
  were tightened to 399 rather than the contract trimmed; the class docstring's
  restatement of how the process-group policy is parsed moved into
  `__post_init__`, where a reader looking for the validation already is.
- The byte handle's settlement waits out the capture end-of-file grace after
  the child is reaped, so `settled` arrives several turns after the exit. The
  test waits on an event the recorder sets rather than polling for a fixed
  number of loop turns; a fixed count was the first attempt and failed under
  the real grace.
- A stub child needs `stdout` and `stderr` attributes, because reconciliation
  releases the output transports a real owner would have opened. Without them
  the supervised settlement failed with `AttributeError` — which the log
  channel reported cleanly, incidentally confirming the supervision's own
  failure path works.
- A handle's observation must have emitted `plan` before `settled` means
  anything: `emit_terminal` is a no-op for a run that never announced intent.
  The support module now emits `plan` where production preparation does.
- Two defects in the first draft were found by review and by mutation runs, not
  by a failing assertion. A caller that absorbed a cancellation raised it
  before the handoff was considered, so its wait ran to the full bound. And
  when the caller's cancellation won, the task's own failure was never
  retrieved, which the runtime reports at collection as "Task exception was
  never retrieved" — blaming loop shutdown for a teardown that really failed.
  Both are covered now: the two routes that stop waiting share one retention
  helper, and the outcome is retrieved and recorded before the cancellation
  propagates.
- A mutation that removes the bound does not fail a case quickly; it stalls,
  because the shielded wait absorbs the cancellation `pytest-timeout` delivers.
  The gated double now arms a safety release far longer than any bound a case
  uses, which turns that stall into the assertion failure the case already
  checks.

## Decision log

- Decision: bound the caller at the byte handle's `__aexit__`, not in the
  shared base class. Rationale: the issue and its coding plan scope the feature
  to `start_bytes()`, and `RunningCommand`'s published teardown is wait-through
  cleanup. Recorded in ADR-037.
- Decision: carry the bound on `ExecutionContext`, appended last. Rationale:
  the context already carries the two other cleanup bounds, and appending
  avoids rebinding a positional slot.
- Decision: one task for the stop-and-settle pair, bounded once at an absolute
  deadline. Rationale: the pair is already one arbitration unit, a bound
  between the steps could skip the settle, and an absolute deadline is what
  makes "the budget is not reset after cancellation" true by construction.
- Decision: `asyncio.wait` with a timeout rather than `asyncio.wait_for`.
  Rationale: `wait` never cancels the future it is given, which is exactly the
  property the handoff needs; `wait_for` would cancel the shield wrapper and
  obscure the intent.
- Decision: report the handoff as one `teardown_error` with
  `operation="reap"`, and a late failure only on the log channel. Rationale:
  the metric should count bounded-teardown overruns once per teardown; a late
  failure is diagnostic detail, and the `settled` event already reports how the
  run ended.
- Decision: record the decision in a new ADR-037 rather than amending
  ADR-032/ADR-033. Rationale: those ADRs are accepted and their decisions still
  hold; this adds a new option to one handle family and needs its own record.
- Decision amended in implementation: the supervised body is
  `_settle_teardown` itself, not a re-derived pair. The first implementation
  extracted a `_run_teardown_pair` helper for both paths to share; reusing
  `_settle_teardown` outright is simpler and makes the "identical arbitration"
  claim structural rather than a matter of two bodies staying in step, so the
  helper was removed and the unbounded path left untouched.
- Decision: the handoff's `error_type` is `"TimeoutError"`, the category of the
  overrun. It names what happened rather than an exception that was raised,
  which matches how the `timeout` phase already uses the field.
- Decision amended after review: the supervised task is started with no block
  exception, and suppression is applied at the waiting caller instead. Starting
  it with the block's exception let its own `_arbitrate` swallow a teardown
  failure discovered after the handoff, so the supervisor logged a clean
  completion for a teardown that failed. `_raise_teardown_outcome` now takes
  the pending exception and honours it only while the caller is still waiting.
  A named example covers it, and mutating the task back to `exc` reproduces the
  clean-completion report.
- Decision: the ADR is numbered 037, not 036. Rationale: `main` accepted its own
  ADR-036 (session leadership is inseparable from process-group ownership)
  while this branch was open, so the number this plan originally claimed was
  taken. The record was renamed and every reference retargeted.

## Outcomes & retrospective

Delivered. `ExecutionContext.teardown_timeout` bounds the caller's wait for a
live byte handle's `async with` teardown; when it expires the same stop, reap,
and settlement continue under a task `cuprum/_teardown_supervisor.py` retains
and reports on the `teardown_error` event with `operation="reap"`. With the
field unset, `RunningBytesCommand.__aexit__` delegates to the shared base and
nothing new runs.

The acceptance checks that carried the design were the ordering examples and
the property layer, not the volume counts: the default-path example and its
bounded counterpart distinguish supervision from cancellation, and the
post-handoff `settled` assertion is what proves settlement was not skipped.
Both mutation checks — swallowing the failure, and removing the bound — failed
the suite for the intended reason.

Two lessons are worth carrying forward, both from the rebase onto `main`:

- A long-lived branch can lose its ADR number. `main` accepted ADR-036 while
  this branch was open, so this record became ADR-037. The renumbering was
  mechanical because every reference pointed at the filename, not the number.
- The 400-line ceiling is a merge hazard, not just a per-commit one. Two
  branches can each pass the gate and still exceed it once their additions to
  the same module combine; `cuprum/sh/execution.py` went to 411 lines on the
  merge. Trimming prose is the fix, and it must not drop a contract clause.

Remaining gap, stated rather than omitted: the bound covers the caller's wait
only. A later `terminate()` or `kill()` on the same handle queues behind
`stop_lock`, which the supervised stop still holds while it waits for an
unbounded post-`SIGKILL` reap, so a second control call can stay blocked until
the child exits. That wait pre-exists this change and is documented in the ADR
rather than resolved here.

## Verification plan

Obligations introduced or preserved by this change, each with the evidence that
discharges it and the reason the evidence is not vacuous.

INV-1 (default untouched). With `teardown_timeout=None`, the byte handle's
context exit runs the shared `_settle_teardown` with no handoff event, no
supervised task, and no additional clock read. Method: a named example that
drives a gated stop through a handle with the field unset, asserts the caller
waited, asserts no `teardown_error` event exists in the observation log, and
asserts the module-level registry is empty afterwards. Non-vacuity: the same
harness with a bound set does produce the event and the registry entry, so the
assertion distinguishes the two paths rather than passing by construction.

INV-2 (bounded caller wait). With a positive bound, the context exit returns
while the reap is still gated. Method: named example; the gate is an
`asyncio.Event` the test alone releases, so a return can only come from the
bound. Non-vacuity: the companion case with a bound larger than the gate's
release time returns only after the test releases the gate, showing the bound
is what ended the wait when it did.

INV-3 (supervision). The abandoned work is neither cancelled nor lost: the stop
task remains pending across the handoff, completes when the gate opens, the
settlement records `handle.result`, the `settled` event is emitted after the
handoff and not before, the registry drains, and no task is left pending.
Method: named example with ordering assertions on an event list. Non-vacuity:
the assertion that `settled` is absent at handoff time is checked before the
gate opens, so an implementation that settled inline would fail it.

INV-4 (bounded label). Every `teardown_error` emitted by the handoff carries
`operation="reap"`, which is a member of the metric adapter's bounded set.
Method: the existing drift guard, extended to name `reap` beside `drain`, plus
a named example asserting the event's exact fields. Non-vacuity: the guard
compares the exported set against the `_ReclaimOperation` literal, so removing
`reap` from either side fails it.

INV-5 (cancellation precedence preserved). A caller cancelled during a bounded
teardown still receives `CancelledError`, whether the task finished or the
bound expired first; an ordinary teardown failure with a pending block
exception is still suppressed. Method: two named examples, plus the existing
`test_settle_arbitration.py` cases, which must pass unchanged. Non-vacuity: the
bounded path is asserted to propagate the cancellation rather than the
supervised task's later failure, which an implementation that raised the task's
exception would fail.

INV-6 (escalation survives the handoff). A bound shorter than the grace still
leads to `SIGKILL` being delivered once the grace elapses. Method: a named
example with a `SIGTERM`-immune double that records signals, asserting the
escalation arrives after the caller has already returned. Non-vacuity: the
double records the signal numbers it received, so an implementation that
abandoned the escalation shows an empty list.

Axioms on which the reasoning depends, all treated as external interfaces
rather than verified here: a task that is not cancelled keeps running while its
loop lives (asyncio's documented contract); `asyncio.wait` returns its pending
set without cancelling it; `asyncio.run` cancels tasks still pending when it
closes the loop; and a `SIGKILL` aimed at a process in uninterruptible sleep is
delivered when that kernel wait completes. The last is the issue's premise and
is why this defers the reap instead of retrying the signal.

The named examples are the primary methods, with one parametrized table for
`ExecutionContext` validation. Review added a property layer beyond that
proportionate baseline:
`cuprum/unittests/test_byte_teardown_bound_properties.py` generates orderings
of the stop's completion, the cancellation's arrival, and the bound's expiry,
and asserts that the caller's wait never exceeds its bound and that settlement
never runs twice. It is bounded — at most six yields and a 50 ms bound per case
— so no case can hang the suite, and it uses `asyncio.wait` rather than
`asyncio.wait_for` precisely so a broken implementation fails on the observed
timeout instead of stalling. Non-vacuity: removing the bound makes the property
fail with the overflow sentinel, and the live orderings are real `asyncio`
interleavings rather than a model.

No formal verification is selected for this work. There is no non-trivial
invariant over unbounded inputs to prove: the properties are lifecycle
orderings over bounded interleavings, and both the gated examples and the
property layer observe them directly.

## Revision note

- Initial draft, 2026-12-16: written before implementation, from a survey of
  the teardown, settlement, observation, and documentation surfaces. It records
  the design carried in issue #832's coding plan and the decisions above; the
  remaining work is EP-M1 through EP-M5.

[adr-021-gh]: https://github.com/leynos/cuprum/blob/main/docs/adrs/adr-0021-process-group-ownership.md
[adr-032-gh]: https://github.com/leynos/cuprum/blob/main/docs/adrs/adr-0032-owned-live-byte-streams.md
[adr-033-gh]: https://github.com/leynos/cuprum/blob/main/docs/adrs/adr-0033-owned-handle-lifetime-budget.md
