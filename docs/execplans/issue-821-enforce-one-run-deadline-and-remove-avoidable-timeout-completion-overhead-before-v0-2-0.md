# Enforce one run deadline and remove avoidable timeout-completion overhead before v0.2.0 final

Status: IMPLEMENTED, in review as draft pull request
[#847](https://github.com/leynos/cuprum/pull/847).

Issue: [#821](https://github.com/leynos/cuprum/issues/821).

Tracking session:
<https://lody.ai/leynos/sessions/c5dbc27a-f42c-404e-a9b7-b4e83ac07924>.

## Purpose and observable outcome

A caller who passes `timeout=` to a Cuprum entry point must get one execution
budget, spent from a single start instant, across every phase the timeout
covers. Today that does not hold for the single-command execution boundary: the
exit wait begins a *fresh* full `execution.timeout` after the spawn, while the
post-exit boundary subtracts elapsed time from the run's earlier
`execution.started_at`. Both cannot be right, and the mismatch is the concrete
accounting defect the issue names.

After this change, an observer can read a phase trace from one run and see that
the remaining allowance never increases as monotonic time advances, is never
reset by a phase change, and that a configured timeout is reported as the
configured value (not the remaining duration) everywhere it surfaces. Public
`run_sync()` completion is measured separately from the in-loop phases, so
event-loop and executor shutdown cannot disappear from the reported result.

Observable acceptance, stated as behaviour:

1. A run with a slow spawn, so the whole remaining budget when the exit wait
   begins is smaller than `timeout`, expires at `started_at + timeout`, not at
   `spawn_returned_at + timeout`. Before the change the second term wins; after
   it the first does. The preparation before `started_at` is sampled — the
   catalogue checks and before hooks — is outside this budget by design.
2. A non-positive `timeout` still expires deterministically, including the race
   with an already-completed child, and still reports
   `"non_positive_immediate"`.
3. A cooperative child, a child that ignores `SIGTERM`, and a pipeline all
   return with reaping, group ownership and partial output preserved.
4. A phase whose work has already settled returns promptly; an allowance is a
   ceiling, not a compulsory sleep.

## Conformance basis

The governing artefacts, at their current revisions in this worktree:

- The repository's `AGENTS.md` code-style, testing, error-handling,
  observability, and commit rules.
- [`docs/cuprum-design.md`](../cuprum-design.md), especially its timeout
  section and its statements that a configure-time `timeout` is a wall-clock
  limit and that `.timeout` on `TimeoutExpired` carries the *configured* value.
- [ADR 0021](../adrs/adr-0021-process-group-ownership.md), which sets the rule
  that only exit paths already tearing a run down settle the group, and that a
  success path must not kill descendants a caller deliberately left running.
- [ADR 0032](../adrs/adr-0032-owned-live-byte-streams.md) and
  [ADR 0033](../adrs/adr-0033-owned-handle-lifetime-budget.md). ADR 0033 in
  particular establishes that an owned handle's `wait(timeout=...)` bounds *one
  wait call*, and that the handle enforces no deadline while merely held. This
  plan preserves that distinction explicitly (see `Constraints`).
- Issue [#757](https://github.com/leynos/cuprum/issues/757),
  [wireframe#987](https://github.com/leynos/wireframe/issues/987), and
  [netsuke#1205](https://github.com/leynos/netsuke/issues/1205) as the reuse
  precedents the issue requires the NIH decision to consult.

There is no separate Terms of Reference or technical-design revision for this
repository beyond the design document and its ADR set, so those are the
upstream artefacts. Requirement identifiers introduced by this plan are local
labels for traceability, not upstream identifiers:

```plaintext
EP821-R1  one execution deadline, spent from one start instant
EP821-R2  remaining allowance never increases as monotonic time advances
EP821-R3  a phase change never resets an exhausted or partly-spent budget
EP821-R4  the configured timeout, not the remaining duration, is reported
EP821-R5  already-exhausted budgets take a deterministic route
EP821-R6  reaping, group ownership and partial output are preserved
EP821-R7  public completion is measured separately from in-loop phases
EP821-R8  owned-handle per-wait semantics are preserved (ADR 0033)
```

## Context and orientation

A novice needs three maps to follow this plan.

The first is the request path. `SafeCmd.run_sync()` calls `SafeCmd.run()`,
which builds an `_ExecutionState` (the resolved inputs, including the effective
`timeout`) and calls `_run_prepared_command` in `cuprum/_command_internals.py`.
That opens the sink session, prepares a `_StageObservation`, emits `plan`, runs
the before hooks, and builds the `_SubprocessExecution` bundle in
`cuprum/_command_execution_config.py`. The bundle is a frozen dataclass defined
in `cuprum/_subprocess_spawn.py`; its `timeout` field carries the resolved
limit and its `started_at` field is the monotonic reference the run's duration
and per-line stamps are measured against.

The second is the execution path. `_execute_subprocess` in
`cuprum/_subprocess_execution.py` samples three pre-spawn readings through
`_sample_run_start`, of which `monotonic_started_at` is the deadline reference;
it spawns; it stamps the bundle's `started_at` with that same reading; then it
dispatches to one of two run shapes. The streamed shape is
`_run_subprocess_with_streams` in `cuprum/_subprocess_stream_run.py`. The
direct shape is `_run_subprocess_without_streams` in
`cuprum/_subprocess_direct_run.py`.

The third is the deadline path. `cuprum/_subprocess_deadline.py` holds the two
functions that must agree and currently do not.
`_wait_for_exit_code_within_timeout` wraps the exit wait in
`asyncio.timeout(execution.timeout)` — a full, fresh, relative timeout started
after the spawn. `_deadline_for_collection` returns
`execution.timeout - (monotonic_clock() - execution.started_at)` — a remainder
from the *pre-spawn* start. So in one run the exit wait is scheduled against
`spawn_returned_at` while the post-exit boundary is scheduled against
`started_at`, and the earlier phase's spending is invisible to the later one
unless the later one happens to be reached after the earlier one gives up.

### The measured avoidable delay, and what is left unexplained

The issue's provenance is BeatCue adoption
[beatcue#157](https://github.com/leynos/beatcue/issues/157), which reported
mean returns of 1.47 s and 1.40 s for a 1.0 s timeout, with a smaller
`cancel_grace` leaving a substantial residue. The checked-in cancellation
samples average approximately 1.296 s for Cuprum against 1.026 s for
`subprocess`, so the issue correctly says those raw figures need reconciliation
before being trusted and must not become a guaranteed return bound.

The mechanically identifiable components of the residue are Cuprum's own
discrete cleanup allowances, all of which are *ceilings* and all of which the
current shape can spend even when the work they bound has already settled:

- `_DEFAULT_CANCEL_GRACE = 0.5` in `cuprum/sh/execution.py`, the
  `SIGTERM`-to-`SIGKILL` escalation window.
- `_POST_KILL_SETTLEMENT_S = 1.0` in `cuprum/_process_group.py`, the capped wait
  for an owned group to empty after escalation.
- `_CAPTURE_EOF_GRACE_S = 0.25` in `cuprum/_stream_drain.py`, the capturing
  reader's bounded chance to reach EOF.
- `_STDIN_SETTLE_GRACE_S = 0.25` and the derived budgets in
  `cuprum/_subprocess_stdin_reclaim.py`.
- `_CLOSE_GRACE_S = 0.5` in `cuprum/_subprocess_stdin.py`.

A `SIGTERM`-ignoring child under `OWN_GROUP` therefore has a worst case of
`cancel_grace` (0.5) plus post-kill settlement (up to 1.0) plus the capture EOF
grace (0.25) before presentation and loop shutdown are added — which is
sufficient to explain the observed magnitudes without positing a new penalty,
but which has *not* been measured phase by phase in this worktree and must be
before any correction is claimed.

### The defect, measured

The disagreement is not hypothetical. A probe that builds a real
`_SubprocessExecution` with `timeout=1.0` and a `started_at` set 0.9 s in the
past, then calls `_wait_for_exit_code_within_timeout` against a child that
sleeps for 5 s, measures:

```plaintext
elapsed=0.0 remaining=+0.99 exit_wait=1.012s expected_if_one_budget=0.993s
elapsed=0.9 remaining=+0.06 exit_wait=1.010s expected_if_one_budget=0.065s
```

The second row is the defect. `_deadline_for_collection` correctly reports that
only 0.06 s of the budget remains, and the exit wait then spends a full fresh
1.010 s anyway — a 0.945 s overshoot. The control row shows the same wait is
correct when no time has been spent, so the probe is measuring the reset rather
than a general slowness.

This also explains a large part of the BeatCue report without any new penalty:
every millisecond a run spends *from the start the bundle records onwards* —
the spawn in particular — is supposed to debit the budget, and does debit it
for the post-exit boundary, but was silently refunded to the exit wait. The
preparation before that start is sampled (the catalogue checks and before
hooks) is outside the budget by design and is not part of this refund. On a
host where the spawn is slow — as this one is — the refund is the reported
residue.

A second, smaller inconsistency follows from the same shape. The post-exit
boundary and the line-stream collect both read `execution.started_at`, which
the production path does stamp pre-spawn, so those two agree with each other. A
hand-built bundle that leaves `started_at` at its `0.0` default makes the
subtraction `timeout - clock()`, a large negative number that reads as "already
spent" — which is why the existing `test_post_exit_deadline_budgets.py` fakes
supply an explicit `started_at`. The correction makes the one real deadline the
only reference anything reads, so that default stops mattering.

## Constraints

The following must not be violated, and a milestone that would violate one is a
stopping condition rather than something to work around.

Only a run that is already tearing down may settle an owned group. A success
path must not kill descendants a caller deliberately left running, per ADR 0021
and the docstring of `_settle_owned_group_before_draining`.

An owned handle's `wait(timeout=...)` continues to bound one wait call, and a
`timeout` passed to `start()` continues to be only the default deadline for
later waits. No silent redefinition of handle waits as lifetime limits; ADR
0033 is append-only and any change to that contract needs its own accepted
decision.

Returning early while silently abandoning a child, its pipes, or its output is
never an acceptable latency fix. Reaping, group ownership, partial-output
capture, and deterministic timeout/cancellation outcomes are preserved exactly.

Production code never reads the ambient environment outside the composition
root, and no test may manipulate the process environment in-process to make a
deadline observable; the existing injected `monotonic_clock` on
`_StageObservation` is the seam.

No new public API parameter and no parallel supervisor. The existing dataclass
bundles and observation seam carry the change.

Every assertion carries a diagnostic message stating the failed expectation,
and no file exceeds 400 lines (`make lint` enforces the latter via Pylint for
production and benchmark sources).

Phase traces and telemetry carry no argv, no child output, and no unbounded
per-reader detail beyond counts.

## Tolerances (exception triggers)

Size budgets, measured as net lines against `origin/main` with
`git diff --numstat`, excluding ExecPlan files entirely:

- Code (production `cuprum/**/*.py`, tests, and scripts): 1,400 net lines.
- Configuration (`.github/**`, `pyproject.toml`, `Makefile`): 150 net lines.
- Documentation (`docs/**` excluding `docs/execplans/**`, `CHANGELOG.md`): 400
  net lines.

There is no comparable historical ExecPlan in this worktree that raised a
budget, so these are initial estimates rather than revisions. They allow for a
new benchmark script with tests, a new deadline module or a substantial rewrite
of `cuprum/_subprocess_deadline.py`, sibling call-site updates across five
execution shapes, new deterministic regression tests, CrossHair contract
extensions, and documentation. Exceeding any one category independently is an
escalation, not a licence to borrow from another.

Time and evidence tolerances: if a phase trace cannot be produced without
either changing public behaviour or adding a dependency that is not already in
the dev group, stop and escalate. If the measured avoidable delay turns out to
be smaller than the measurement noise on this host, record that as the outcome
and do not invent a correction to justify the issue.

## Risks

The largest risk is that the reported latency is dominated by host scheduling
rather than by Cuprum's allowances. This host has shown multi-minute stalls in
`import cuprum` from filesystem pressure during this session, so benchmark runs
must be interleaved with the reference and reported with sample counts and
distributions rather than as point values. Mitigation: a reproducible CLI with
a documented schema, an immediate-kill reference next to the `SIGTERM`-then-
grace workload, and no latency assertion in CI.

The second risk is that tightening the deadline changes the intentionally
preserved zero/non-positive semantics and their race with an already-completed
task. Mitigation: those cases are pinned by existing tests
(`test_subprocess_timeout.py`, `test_timeout_ordering_contract.py`) and the
plan extends rather than replaces them.

The third risk is that a single clock domain is not achievable where a
`perf_counter()` observation timestamp would be handed to `asyncio.timeout_at`,
whose deadline is on the event-loop clock. Mitigation: the plan requires one
tested conversion or one clock domain, chosen explicitly and recorded in the
`Decision log`, and it forbids passing an observation timestamp blindly.

The fourth risk is that symbolic and model checking on the arithmetic is
mistaken for a wall-clock guarantee. Mitigation: the `Verification plan` states
in writing what each check does and does not establish, and the completion
criteria refuse to publish a sample mean or maximum as a return bound.

## Reuse decision (NIH)

Before writing any new budgeting abstraction, this plan records a
reuse/adapt/reject decision for each affected mechanism. The decision is made
against Cuprum's own helpers and Python's `asyncio` timeout primitives first,
and the outcome is recorded in the `Decision log` with the reviewed versions.

- One execution deadline with a monotonic start and an absolute deadline:
  **reuse**. `asyncio.timeout_at(deadline)` already provides an absolute
  event-loop-clock deadline, and `asyncio.timeout(remaining)` already accepts a
  remainder. Cuprum's `_StageObservation.monotonic_clock` is the existing
  injection seam. `qubit-budget::TimeBudget` is a Rust primitive that would
  require a native owner this change does not need; it is **rejected for this
  change** because the complete Python implementation must keep working and
  optional crate auditions must not delay the accounting correction.
- Hierarchical or multi-resource budgets: **rejected**. No shared hierarchical
  requirement has emerged from this work; time, bytes, worker counts and rates
  stay distinct.
- Presentation-sink isolation and resource accounting: owned by
  [#826](https://github.com/leynos/cuprum/issues/826). This plan coordinates
  with it so bounded session opening spends the agreed run budget, but does not
  duplicate its lifecycle model.

## Verification plan

The obligations, and what discharges each:

`EP821-R1` and `EP821-R2` (single start, non-increasing remainder) are pure
arithmetic over a clock and a deadline. They are discharged by CrossHair
contracts extending
`cuprum/unittests/test_subprocess_timeout_reducers_crosshair.py` and its
ownership companion, driven through a production reducer that the entry points
actually call, so the checked function is the shipped one. A model that
reimplements the subtraction in the test would be a vacuous proof and is
forbidden. Non-vacuity: at least one witness with a positive remaining budget
and a positive elapsed time, and a seeded defect in which the reducer restarts
the budget, must fail the contract.

`EP821-R3` (a phase change never resets the budget) is a property over phase
transitions and is discharged by deterministic integration tests with an
injected clock that advances between phases, asserting the scope budget given
to each successive phase is the same absolute deadline's remainder. It is not
discharged by CrossHair alone, because the transition is not pure.

`EP821-R4` (configured timeout is reported) is discharged by extending the
existing timeout telemetry and capture-contract tests; the assertion reads
`TimeoutExpired.timeout` and the emitted `cuprum_timeout_s` field and compares
them with the configured value while the remaining budget differs from it.

`EP821-R5` (already-exhausted budgets) is discharged by deterministic
regressions covering a non-positive timeout, an exhausted positive budget
reached at a phase boundary, and the race with an already-completed task.

`EP821-R6` (reaping, ownership, partial output) is discharged by the existing
`test_process_group_ownership.py`, `test_wait4_process_reaping.py` and
`test_stream_run_owned_group_deadline.py` continuing to pass unchanged, plus a
new case that a correction did not shorten the path that actually has to reap.

`EP821-R7` (public completion measured separately) is discharged by the phase
trace recording whole `run_sync()` duration alongside in-loop phase stamps, and
by a test that the two differ when loop shutdown is made slow by a controlled
fixture.

`EP821-R8` (handle semantics preserved) is discharged by the existing
`test_running_command_lifetime_budget_*` suite passing unchanged, with an
explicit note that this plan does not alter ADR 0033's contract.

Axioms relied on, and not verified here: CPython's `asyncio.timeout_at`
schedules on the loop's own clock; `perf_counter` is monotonic and never runs
backwards on the supported platforms; the kernel reports a child's exit to the
owning reaper. The clock-domain boundary between `perf_counter` and the loop
clock is *not* assumed away — it is tested separately, because an integer-clock
model does not establish production timestamp correctness.

Loom and Kani applicability is reviewed explicitly, and for this change both
boundaries are unaffected. The correction is pure Python: it changes which
relative duration the exit wait hands `asyncio.timeout`, and extracts the
subtraction into `_remaining_budget`. It adds no native-pump cancellation,
completion or ownership transition, so there is nothing for the Loom model to
explore that it does not already. Nothing in this change touches the Rust
extension, and `cuprum/unittests/test_loom_model_conformance.py` is *skipped*
in this worktree's venv because the Rust extension is not installed there; the
change neither enables nor disables it, and the CI lane that runs it with the
extension present is the authority. It changes no Rust accounting or ownership
kernel, so there is no Kani harness to extend; adding a Rust rewrite of a
two-term Python subtraction would be the disconnected assurance the issue warns
against. The Kani inventory therefore stays as it is.

No lifecycle model is required either. The orchestration grows no new protocol
— the state machine a run walks on expiry is the one that already existed, with
the same expired/terminated/reaped ordering — so a FizzBee model would
re-encode a protocol this change did not touch. The presentation transitions
remain [#826](https://github.com/leynos/cuprum/issues/826)'s model.

## Milestones

### EP821-M1 — Reproducible phase trace, no behaviour change

Deliver `scripts/bench_timeout_completion.py`, a typed CLI with a documented
invocation and output schema, driving the existing observation seam. It records
phase stamps (deadline due, first expiry handling, `TERM`/`KILL` decisions,
child exit/reaping, reader and stdin-writer settlement, presentation
settlement) and whole-`run_sync()` duration. Run the same script on both
revisions and keep the raw evidence outside production telemetry.

Acceptance:
`uv run --group dev python scripts/bench_timeout_completion.py --help` prints
usage; a documented invocation writes raw samples; the script's tests pass under
`uv run --group dev pytest -q scripts/tests/test_bench_timeout_completion.py`.
Exit criteria: a baseline record on `origin/main` and on this branch, with
interleaved reference runs and sample counts.

### EP821-M2 — One deadline, propagated

Introduce the single start/deadline pair and pass its remainder into every
covered wait, replacing the fresh full `execution.timeout` in
`_wait_for_exit_code_within_timeout` and unifying it with
`_deadline_for_collection`. Preserve non-positive semantics and configured
timeout reporting. Audit commands, pipelines, byte streams, lazy line streams
and owned handles at their actual execution boundaries, recording each API's
start point and covered phases, and preserving the owned handle's per-wait
semantics.

Acceptance: the deterministic regressions added in this milestone fail before
the production change and pass after, across the public sync and async, command
and pipeline, and stream and handle surfaces. The eight focused test modules
named by the issue pass.

### EP821-M3 — Measure, then remove only demonstrated avoidable delay

Using M1's trace, reconcile the BeatCue raw data, prose and grace settings, and
remove only those budget resets, redundant waits and serialized completion
steps the trace demonstrates. Record the exact Cuprum, Python, OS and child
versions, backend, source asset, timeout, capture, echo, ownership and grace
policies with every comparison.

Acceptance: a before/after phase table with sample counts and distributions,
explicitly separating startup cost, scheduling lag, actual grace consumption
and completion overhead; a note of any remaining unexplained delay. Each
removal names the trace evidence that justified it.

### EP821-M4 — Verification, CI lanes and documentation

Put the selected contracts and models in CI lanes that actually run them,
record tool versions, commands, domains, bounds, assumptions and results, and
demonstrate fault sensitivity with a representative budget-reset or
wrong-arbitration defect. Update the code-facing documentation, affected design
and ADR text, and release notes, and supply
[#836](https://github.com/leynos/cuprum/issues/836) with the implemented
contract table, evidence and remaining external-cooperation limits.

Acceptance: `make test-selection`, the focused suites, `make check-fmt`,
`make lint`, `make typecheck`, `make test`, `make markdownlint` and
`make nixie` all pass, and the documentation tests including
`cuprum/unittests/test_async_timeout_docs.py` pass.

## Progress

- [x] EP821-M1 phase trace: `scripts/bench_timeout_completion.py` runs, has a
  documented invocation and JSON schema, and produced the baseline and
  after-evidence in
  [the evidence document](../issue-821-timeout-completion-evidence.md).
- [x] EP821-M2 one deadline: `_wait_for_exit_code_within_timeout` now spends
  `_deadline_for_collection`'s remainder instead of a fresh
  `execution.timeout`. Non-positive configured timeouts are answered without
  reading a clock; an exhausted positive budget takes the same deterministic
  route and is reported as `elapsed_deadline`. The configured timeout, never
  the remainder, is what the diagnostic and `TimeoutExpired` carry.
- [x] EP821-M3 measured corrections: the budget reset is removed and measured
  (1.010 s to 0.102 s at 0.9 s of elapsed budget). No other correction was
  made, because the phase trace showed the remaining excess is the escalation
  allowance, not avoidable completion overhead. The evidence document states
  this rather than inventing a change to justify the issue.
- [x] EP821-M4 verification, CI and documentation: the deterministic
  regressions, the affected suites, the CrossHair contracts (confirmed via
  `check_states`, so an inconclusive result would fail) and the documentation
  are green locally. Both new test modules are collected by the existing
  `PYTEST_TARGETS` glob (`cuprum/unittests/test_*.py`), and the new script's
  tests are named explicitly in the selector, so no new CI lane was needed.

  Gate evidence gathered so far, each against a named commit:
  `git diff --check` clean; `make check-fmt` passes; the Python half of
  `make lint` passes end to end (pylint-classic, df12-pylint, the Skylos
  production dead-code gate, the nose duplication gate with 63 reasoned
  families, Ruff, and interrogate at 100%); `make spelling` passes;
  `make typecheck` passes; and the changed Markdown passes `markdownlint-cli2`.
  Three real defects were caught and fixed by these gates rather than by
  review: a duplication-family membership the deadline module joined by growing
  its type-only import block, two `-ise` spellings where the gate requires
  oxendict `-ize`, and five type errors in the new test and tool. The Rust
  Clippy and Whitaker leaves of `make lint`, and the Rust half of `make test`,
  are the remaining gap on this host: the diff touches no Rust, and those
  leaves were starved in the shared compile-slot queue rather than failing.
  They must be green in CI before merge.

  A full `make test` on this host reported two failures, and both are load
  flakes outside this change rather than regressions. They were
  `test_pipeline_native_pump_runtime.py::test_pooled_native_pump_executor_does_not_join_at_exit`
  (a 5 s `subprocess.run` of a thread-shutdown script timing out, importing
  only `_PooledNativePumpExecutor` and never cuprum's run) and
  `test_direct_start_fallback_ownership.py::test_public_run_releases_the_fallback_pipes_a_descendant_holds`
  (a 10 s wait for a forked child's pid file under a load average above 100,
  as the test's own comment anticipates: "this host is shared"). Both pass
  repeatedly in isolation. The second is decisive on scope: it drives
  `command.run(output=...)` with no `timeout=`, so the exit wait is
  `timeout=None`, and for that value both the base and this branch execute
  exactly `asyncio.timeout(None)` around the same wait. The two test files are
  byte-identical between `origin/main` and this branch, and neither reaches the
  changed arithmetic.

## Surprises & discoveries

- The defect is not only a missing feature; it is a live inconsistency, and it
  is measured. With 0.06 s of a 1.0 s budget left, the exit wait still spends a
  fresh 1.010 s — a 0.945 s overshoot. The control at 0.0 elapsed behaves
  correctly, so the reset is the cause rather than general slowness. Recorded
  2026-12-14.
- On the streamed and line-stream paths the post-exit boundary already reads
  `execution.started_at`, which the production path does stamp pre-spawn, so
  those two agree with each other and disagree only with the exit wait. The
  bundle default of `0.0` is reached only by hand-built test bundles. Recorded
  2026-12-14.
- This worktree's `/tmp` holds roughly 349,000 entries. A scratch script stored
  there puts `/tmp` on `sys.path[0]`, so every import inside it rescans that
  directory: a measurement script spent several minutes of CPU in `os.listdir`
  before the first print. Scratch scripts must be run with `python -P` (or live
  outside `/tmp`). This is a property of the host, not of Cuprum, and it must
  not be mistaken for a Cuprum hang. Recorded 2026-12-14.
- CrossHair's `check_states(expected=CONFIRMED)` forces `per_path_timeout=20`,
  and a contract that exceeds it is reported as `CANNOT_CONFIRM`, not as a
  failure of the property. Two things pushed the first draft past that budget:
  a wide integer domain, and — less obviously — casting each bounded integer
  with `float()` inside the contract, which made CrossHair reason about the
  conversion. Passing the bounded integers to the kernel uncast confirmed the
  same contracts in about five seconds, where the cast version did not confirm
  a single one in six minutes. Recorded 2026-12-14.
- Monotonicity alone does not catch the defect this work removes. A kernel that
  returns a *constant* full budget is both bounded by the timeout and
  non-increasing — a constant never grows — so only an equality against
  `timeout - elapsed` distinguishes a spent budget from a refunded one. The
  CrossHair module keeps an exactness contract for that reason and proves both
  a reset and a re-based kernel violate it. Recorded 2026-12-14.
- The duplication gate pairs modules whose `if typ.TYPE_CHECKING:` prologue
  shares a shape, and it is sensitive to that block's *length*: typing the
  exit-expiry mode as `cuprum.events.TimeoutMode` added one type-only name to
  `_subprocess_deadline.py` and pushed its guard block past the line threshold,
  pulling the module into the module-wide import-declaration family. This is
  the documented "a module that joins the family is one more line here" case,
  not new duplication, so the module was added to that family's reasoned
  exception rather than the block being artificially shortened. Recorded
  2026-12-14.
- An independent review of the diff corrected a claim the first draft made. The
  prose said a fresh exit-wait timeout refunded "the catalogue checks, the
  before hooks, the observation setup and the spawn". That is wrong about the
  preparation: `started_at` is sampled in `_execute_subprocess`, which runs
  *after* `_prepare_owned_command` has done the allowlist and catalogue checks,
  emitted `plan`, and run the before hooks. Only the spawn lies between
  `started_at` and the exit wait, so the budget covers the spawn and everything
  after it, and nothing before it. The arithmetic was never wrong; the claim
  was, and it would have misled a reader into thinking slow preparation is
  bounded. Corrected across the module docstrings, the design document, the
  developers' guide, the changelog, and this plan. Recorded 2026-12-14.
- The first full pull-request CI run failed the CodeScene advisory code-health
  gate: `_wait_for_exit_code_within_timeout` had become a Large Method once the
  deadline work grew it (10.00 to 9.54). The fix was to extract
  `_budget_for_exit_wait`, which owns the "which route, and how much time"
  decision, leaving the original function to perform one bounded wait. That is
  a genuine query/wait split rather than a size-only shuffle, and CodeScene
  passed on the next run. Recorded 2026-12-14.

### Baseline sample, SIGTERM-immune child, timeout 1.0 s, n = 3

Measured on `215b99bd1` with the scratch measurement above, `python -P`, a
child that ignores `SIGTERM` and sleeps 30 s:

```plaintext
inherit   capture(default) mean=1.539 max=1.553 [1.553, 1.526, 1.539]
inherit   no capture/echo  mean=1.548 max=1.584 [1.536, 1.526, 1.584]
own_group capture(default) mean=1.523 max=1.539 [1.539, 1.516, 1.515]
own_group no capture/echo  mean=1.529 max=1.535 [1.527, 1.535, 1.527]
```

Three samples per cell is enough to locate the magnitude and nothing more; it
is not a distribution and must not be published as a bound. The excess over the
1.0 s timeout is about 0.53 s, close to `cancel_grace` (0.5 s) plus scheduling,
which is consistent with the escalation window being spent and the post-kill
settlement returning early because the child is genuinely gone immediately.

A cooperative child (`time.sleep` that yields to `SIGTERM`) measured 1.022 s
mean against `subprocess.run`'s 1.009 s in an earlier run on this branch, so
the 0.5 s escalation is the dominant term when the child ignores the signal and
almost nothing when it does not.

## Decision log

- 2026-12-14: Plan status DRAFT. No production change has been made.
- 2026-12-14: Reuse decided in favour of `asyncio.timeout_at` plus the existing
  `monotonic_clock` seam; `qubit-budget::TimeBudget` rejected for this change
  because it needs a native owner the complete Python implementation does not
  require, and `budget-context` rejected because no hierarchical requirement
  has emerged.
- 2026-12-14: The single remainder expression is `_deadline_for_collection`,
  and the exit wait consumes it rather than duplicating the subtraction. A
  second copy of `timeout - (clock() - started_at)` would be a second thing to
  keep in step, which is the shape the defect already had.
- 2026-12-14: A non-positive *configured* timeout is answered before the clock
  is read. This preserves the established property that `timeout=0` never
  consults a clock, keeps the route decided by configuration rather than
  scheduling, and means a deterministic-clock double is still sufficient for
  every non-positive case.
- 2026-12-14: Test doubles standing in for `_SubprocessExecution` gained
  `started_at` and a `monotonic_clock` where they lacked one. These are not
  compatibility shims: the doubles were incomplete descriptions of the object
  they stand for, and production always supplies both. The
  `_RecordingObservation` clock stands still so unrelated cases spend no budget.

## Outcomes & retrospective

The concrete accounting defect is fixed and measured. The exit wait now spends
the run's remaining budget, so a slow spawn — and any earlier phase from the
sampled start onwards — debits the timeout instead of being refunded; a probe
that left 0.06 s of a 1.0 s budget saw the exit wait fall from 1.010 s to 0.102
s. The preparation before the start is sampled remains outside the budget.

The phase trace also settled the larger question the issue raised. For a
`SIGTERM`-immune child with `timeout=1.0`, the whole call is about 1.55 s and
almost all of the excess is `budget_to_timeout` — the `cancel_grace` escalation
window — while every post-exit segment is under ~0.05 s. That is a deliberate
allowance, not avoidable completion overhead, so no constant was lowered and no
completion step was removed merely to move a number. The evidence document
states this and names the one residual it cannot attribute: the `timeout` event
is emitted after teardown, so no single stamp locates the first-handled instant.

Full pull-request CI on the final tree completed `success`: `lint-test`,
typecheck and test on Python 3.13, 3.14 and 3.15, `coverage`, all five wheel
builds, wheel-install verification, both extension-gated test legs, the Loom
smoke test, modern-stable validation, Rust boundary verification, native
contracts, the macOS and POSIX lifecycle legs, CodeScene and Gecko all passed.
That is the authoritative verdict the starved local Rust leaves could not give.

Three lint-gate rounds followed, each caught by CI rather than review, and each
fixed in one commit: the deadline module joined the type-only import family
after gaining one typed name (fixed by extending the family's reasoned
exception); Pylint's 400-line ceiling tripped on
`scripts/bench_timeout_ completion.py` once the review fixes grew it to 418
lines (fixed by splitting the pure measurement layer into
`scripts/timeout_completion_phase.py`); and the new module's docstring used an
`-ise` form of "summarize" that the oxendict spelling gate rejects (fixed to the
`-ize` form). The first and third were one-word or one-line changes; the
second was a genuine cohesion improvement. A macOS wheel build on one run
failed for a `static.rust-lang.org` DNS outage while installing the Rust
toolchain — a provider fault unrelated to a Python-only change, and it passed
on the surrounding runs.

## Revision note

Revision 2, 2026-12-14. Records the completed M1-M3 work, the measured
before/after figures, and the decision not to correct the escalation allowance.
The remaining work is the full gate run and CI lane placement; the plan's
scope, constraints and verification obligations are unchanged.

Revision 3, 2026-12-15. The pull request drew three review findings after its
first green CI. Two were applied: the benchmark CLI now uses Cyclopts rather
than argparse, because the scripting standards require Cyclopts for new CLIs,
and a run that exits without timing out now records a `start_to_exit_s`
interval so its intervals partition the whole call instead of leaving the
execution time off the timeline. The third — CodeScene's excess-arguments flag
on the Cyclopts command's five flags — is acknowledged as a deliberate,
suppressed exception, since those parameters are exactly the CLI's flags.
