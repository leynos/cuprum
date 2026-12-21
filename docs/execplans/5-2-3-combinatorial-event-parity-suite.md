# 5.2.3 Add a combinatorial event-parity suite

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE (expert review applied; scope decisions settled by the user on
2026-12-12; rebased onto `main` at `215e4bfd9`; approved by the user on
2026-12-14; implemented and documented on 2026-12-14; seven completeness gaps
from the first review closed on 2026-12-14, seven more from the second, four
verified defects from the third, and the historical record, run-time and size
accounting reconciled in later rounds — see `Surprises & discoveries` and
D13–D20)

Branch: `5-2-3-combinatorial-event-parity-suite`

Roadmap item: 5.2.3 in `docs/roadmap.md` (phase 5, "Reclaim the pure-Python
consume hot path"; step 5.2, "Make per-line event emission cheap for
line-callback workloads").

## Purpose / big picture

Cuprum runs commands and reports what happened to _observe hooks_. An observe
hook is a callable registered with `sh.observe(hook)`. It receives an
`ExecEvent`, a frozen record with a `phase` such as `plan`, `start`, `stdout`,
`stderr`, or `exit`. A `stdout` or `stderr` event carries one output line; this
plan calls it a _line event_. A hook may be synchronous or return an awaitable,
which Cuprum schedules as a task and awaits before the run returns.

Two completed roadmap items made line events cheaper. Item 5.2.1 computes the
fields that cannot change during a stream once, in `_LineEventEmitter`
(`cuprum/_line_event_emitter.py`), and fills in only the line and the timestamp
per line. Item 5.2.2 stopped asking `inspect.isawaitable` about every hook
result in `_emit_observe_hook` (`cuprum/_observability.py`). Both promised that
nothing observable changed. Each was checked in its own corner; nothing checks
the promise across the combinations a user can choose.

Consider this caller:

```python
with scoped(ScopeConfig(allowlist=catalogue.allowlist)), sh.observe(hook):
    cmd.run_sync(
        output=RunOutputOptions(capture=True, echo=True, on_line=callback),
        context=ExecutionContext(cwd=workdir, env={"PARITY": "yes"}),
    )
```

The hook may be synchronous or asynchronous. `capture`, `echo`, and `on_line`
may each be on or off. Today, a defect that set `env=None` on every line event
passes 4,407 tests, and one that set `cwd=None` fails exactly one, in a module
about executable binding (see `Surprises & discoveries`). `cwd` and `env` are
both fields the roadmap item names.

After this change:

1. `make test` runs a matrix of 96 cells, one real run per cell: four hook
   kinds, by eight output modes, by three subjects — a command, a two-stage
   pipeline, and `SafeCmd.lines()`. Sixteen further items cover byte mode and
   overlapping concurrent runs (D12).
2. Each cell is checked against a specification of the payload — programme,
   argv, cwd, env, pid, line, and timestamp semantics — so a failure names the
   field and the event that broke.
3. The same matrix and specification are run once, during implementation,
   against the source trees immediately before and after each optimization: two
   pairs of trees that differ by exactly one commit each. "Equivalent before
   and after" is therefore measured for each optimization in isolation rather
   than argued. Nothing from those runs is committed except the recorded
   evidence in this plan and the design document.
4. Deliberate faults prove that each check can fail, including faults that are
   visible only in some combinations. Those are the reason for a matrix.

No production behaviour, public API, or user-visible output changes. A failing
cell prints a short report naming the cell, rule, field, event, expected value,
and actual value. That report is the only new "interface".

## Constraints

Violating one of these requires escalation, not a workaround.

- C1. No production source under `cuprum/` outside `cuprum/unittests/` may
  change. If a cell exposes a real defect, stop and follow `Tolerances`.
- C2. No Rust, dependency, packaging, CI workflow, or benchmark change. Phase 5
  is Rust-free by design (`docs/roadmap.md`, phase 5 "Idea").
- C3. Historical validation uses exactly four trees, each the result of
  `git archive` of one commit: `7b86b904b99140c041c28a6258efd4fb4c8d6186`
  (before 5.2.1) and `71aaf3ebe` (5.2.1);
  `4419c7c65ca514d52f10a034dd6756173500542a` (before 5.2.2) and `c0e871fc5`
  (5.2.2). No trace, snapshot, or record of those runs is committed (Decision
  D2).
- C4. Existing assertions stay as strong as they are. Existing tests may be
  strengthened (EP-M1), never weakened or deleted.
- C5. Reuse before adding; `Interfaces and dependencies` says what is reused and
  why anything is not. The 5.2.2 dispatch specification
  (`_observe_hook_dispatch_oracle.py`, called V1 in that plan) stays the single
  authority for _dispatcher_ behaviour over hook sequences. This suite extends
  it with payloads and modes and must not restate it.
- C6. Modules under `tests/helpers/` stay at or below 400 lines: that directory
  is inside the Pylint line cap. Target 300 lines per new module everywhere.
- C7. Assertions live in `test_*.py` modules. Helpers return values describing
  violations and never use the `assert` statement.
- C8. New test modules must match an existing `PYTEST_TARGETS` glob in the
  `Makefile`: `cuprum/unittests/test_*.py` and `tests/behaviour/test_*.py` do;
  a new directory directly under `tests/` would not, and no guard would notice.
- C9. Tests must not depend on real-time sleeps, real-time thresholds, a
  non-decreasing system clock, or the relative order of stdout and stderr,
  which Cuprum does not guarantee. The one explicit exception is the concurrent
  workload's bounded child-side peer wait, which can fail a cell when its peer
  does not appear: the child writes its own witness, sets a deadline 10 seconds
  later, then loops while the peer's witness file is absent, exiting with an
  error once the deadline has passed and sleeping briefly between checks. The
  existence check runs before the deadline check, so a peer whose witness is
  present at a check lets the child proceed even if the deadline has just
  passed; a missing peer fails the cell through the overlap and output rules
  rather than hanging until pytest-timeout, and the witness is written before
  the wait so the failure is visible. No test asserts on the interval (review
  repair G4).
- C10. Python 3.12 is the oldest supported interpreter. CI runs the suite on
  3.12 and 3.14, coverage on its own interpreter, and an experimental 3.15 leg
  after merge; nothing may depend on one version.
- C11. All gates in `AGENTS.md` pass before each commit. Prose, comments, and
  docstrings use en-GB-oxendict spelling.
- C12. Completed ExecPlans (`docs/execplans/5-2-1-*.md`,
  `docs/execplans/5-2-2-*.md`, and every other completed plan) are historical
  and must not be edited.
- C13. Implementation begins only after the user approves this plan.

## Tolerances (exception triggers)

Comparison base: the merge base of the branch with `origin/main`. All ExecPlan
files, including this one, are excluded from every count. Limits are net lines
(additions minus deletions), counted with:

```bash
BASE=$(git merge-base HEAD origin/main)
git diff --numstat "$BASE" -- . ':!docs/execplans' |
  awk '{ net += $1 - $2 } END { print NR " files, " net " net lines" }'
```

Restrict the pathspec for each category. Every changed file belongs to one:

- Code (`'*.py' '*.feature'`): at most 10,000 net lines.
- Configuration (`pyproject.toml`, `typos.local.toml`, `typos.toml`, and the
  `Makefile`): at most 20 net lines.
- Snapshots (`'*.ambr'`): at most 80 net lines.
- Documentation (`'*.md'`, excluding `docs/execplans`): at most 220 net lines.
- Files: at most 60 non-ExecPlan files.

Each category is enforced alone; spare capacity in one does not offset another.
The survey behind these figures is in `Context and orientation`.

The original ceilings were 2,400 net code lines and 26 non-ExecPlan files. The
change exceeded both, the overrun was escalated rather than waived, and the
repository owner authorized raising the ceilings to the figures above on
2026-12-18 (D25). Measured at the rebased head (merge base `f6056beb1`, the
current `origin/main`; it was `9a3cf2b0e` before the 2026-12-19 rebase) the
change is 8,946 net code lines over 46 code files and 52 non-ExecPlan files, so
it is within both amended limits. Documentation (188 of 220), snapshots (8 of
80) and configuration (0 of 20) were within their unchanged limits. The
measured table, the budget account, and what was done to limit duplication,
reinvention and unnecessary code are in `Outcomes & retrospective`.

Other triggers:

- Divergence: if any cell fails the specification on unmodified production
  code, at HEAD or on any of the four historical trees, stop. Record the tree,
  cell, rule, field, and both values. If the two trees of a pair disagree, the
  optimization in that pair changed observable behaviour: that is a defect
  report, not a test to adjust. Do not narrow a rule or add an exemption.
- Isolation: if `git rev-parse 71aaf3ebe^` or `git rev-parse c0e871fc5^` no
  longer names the recorded parent, or either commit's production diff touches
  more than its one file, stop: the pairs no longer isolate the optimizations.
- Flakiness: one failure in the stability runs (`Concrete steps`) on an
  otherwise passing tree stops the work until its cause is known. Do not add a
  retry.
- Run time: stop if the new modules add more than 60 seconds to a serial run
  confined to two processors (`taskset -c 0,1`, the shape of the CI runner), or
  if any single test item exceeds 10 seconds.
- Vacuity: stop if any seeded fault is accepted, is rejected without naming its
  primary field, or is applied a number of times other than the one predicted.
- Prediction: the rule sets in Table 3 are predictions. If a fault trips a
  different set, explain the difference in `Decision log` before changing
  either the table or the rule.
- Interface or dependency: any need for a new one outside
  `Interfaces and dependencies` stops the work.
- Iterations: stop after three failed attempts to make one red test green.
- Ambiguity: stop if two readings of the matrix would change which cells exist.

## Risks

- R1. A comparison across many commits attributes unrelated changes to the
  optimizations. Severity: high. Likelihood: certain for the first draft's
  design, which compared the tree before 5.2.1 with HEAD: 106 commits between
  the two optimizations changed about 1,450 lines of the emission path, and one
  more has changed it since. Mitigation: each optimization is judged only
  within its own pair of trees, which differ by one commit and one production
  file (D2). HEAD is checked against the specification on its own.
- R2. A historical run could silently import HEAD's `cuprum`, or inject its
  clock into the wrong module. Severity: high. Likelihood: medium. Without `-P`,
  `python` puts the working directory ahead of `PYTHONPATH`; a planning probe
  run from the repository root loaded the worktree's `cuprum` despite
  `PYTHONPATH`. The pipeline clock also moved from `_pipeline_internals` to
  `_pipeline_observation` between the pairs. Mitigation: the driver runs with
  `python -P` from outside the repository, asserts that `cuprum.__file__` lies
  under the expected tree, takes the clock modules as arguments, and requires
  the injected clock to have been read in every cell.
- R3. Scheduling nondeterminism makes cells flaky. Severity: high. Likelihood:
  low. Mitigation: events are compared per stage and per stream only, each hook
  has its own recorder, clocks are injected, and no cell sleeps. Independent
  review runs (30 × 256 concurrent unpinned, 8 × 256 on two processors, 5 × 64
  on each of 3.12, 3.14, and 3.15.0b2) saw no violation of the clock, identity,
  or ordering invariants.
- R4. A normalization masks a defect, for example by replacing every pid with
  one marker. Severity: high. Likelihood: medium. Mitigation: normalization is
  _relational_. Each child writes its own pid, working directory, and `PARITY`
  value to `stage-N.json` in its working directory; a pid becomes `<child>`
  only when it equals that file's pid. The file works in silent cells too,
  where the child's output goes to `/dev/null`, and does not travel through the
  line events under test.
- R5. A cell passes because its mode never took effect. Severity: medium.
  Likelihood: medium. Mitigation: every cell asserts a _mode witness_ —
  captured text present exactly when capture is on, sink text present exactly
  when echo is on, and callback deliveries exactly when the callback is on.
- R6. A future `ExecEvent` field is populated by `_StageObservation.emit` but
  forgotten in `_LineEventEmitter`. This is the likeliest real regression.
  Mitigation: every field of a line event except `phase`, `line`, and
  `timestamp` must equal the same field of that stage's `start` event. No list
  needs editing. Residual: a field that is `None` in this workload is not
  exercised; EP-M1 covers those the emitter already carries.
- R7. The environment leaks into children. Severity: medium. Likelihood: medium;
  review showed `PYTHONVERBOSE=1` adds 145 stderr lines. Mitigation: children
  run as `python -I -c …`, which ignores `PYTHON*` variables, and write bytes
  through `sys.stdout.buffer`, so no output encoding is configured.
- R8. An awaitable hook that merely yields once finishes by accident, so the
  suite would not notice a run that never waits for its hooks. Severity: high.
  Likelihood: certain with a naive hook — review replaced the drain with a
  no-op and every record still arrived. Mitigation: the awaitable hook parks
  until all `exit` events have been seen and then yields 200 loop turns. With
  that shape the no-op drain loses every line record on all three trees
  (`Artefacts`).
- R9. Child-process cost. One pass over the matrix is 128 children (32 commands,
  32 two-stage pipelines, and 32 `lines()` runs), and the D12 items add about
  20. Each item runs once. Faults add about 120 children and the feature about
  14, about 280 in all. Measured cost was 17–30 ms per cell idle and 65–125 ms
  loaded.
- R10. Hosts whose interpreter is a launcher stub report a different pid
  (Windows virtual environments). Likelihood: low; the Python suite runs on
  Linux in CI. Mitigation: the matrix modules skip on Windows with that reason.

## Progress

- [x] (2026-11-25 14:30Z) Branch created; governing documents, production code,
  existing tests, and 5.2.1/5.2.2 history read with four read-only
  reconnaissance agents.
- [x] (2026-11-25 15:25Z) Feasibility probes run; results recorded below.
- [x] (2026-11-25 16:00Z) Initial draft committed and pushed (`8d042c6b2`).
- [x] (2026-11-25 16:30Z) Expert review reconciled: structure and contracts,
  failure modes and cost, alternatives and viability, and a separate fact check.
- [x] (2026-12-03) User decision on D2: validate the specification against the
  old trees once and commit nothing. Isolation re-verified; a prototype checker
  run on all four historical trees and on `origin/main` (`b35537bad`).
- [x] (2026-12-12) User decisions: D12 accepted; "line-callback mode" read by
  least surprise, so `SafeCmd.lines()` is a full subject (D4). Rebased onto
  `main` at `70e9535ad` with no conflict; prototype re-run there.
- [x] (2026-12-14) Plan approved by the user.
- [x] (2026-12-14) `EP-M1` Line-event parity stops comparing `None` with
      `None`. The shared fixture now populates `cwd`, `env`, `env_mode`,
      `resolved_path`, and `capture_mode`; `_make_bare_observation` keeps the
      absent shape as a named case; the property generator draws the metadata.
      `TestEveryHoistedFieldIsPopulated` reads the shared field set off
      `dataclasses.fields`, so no list can drift. Red evidence: on the
      unmodified fixtures each of the five `None` mutants passed 71 focused
      tests; after the change each fails 3, naming the field.
- [x] (2026-12-14) `EP-M2` Every cell meets the specification and every fault
      is rejected. The harness lives in `tests/helpers/event_parity/` (matrix,
      workload, runner, spec, rules, field/mode rules, faults). The matrix is
      the full product (96 cells) plus 16 D12 items — 112 items, all passing in
      ~3 s. Twenty seeded faults are rejected with the predicted rule set,
      primary field, and application count.
- [x] (2026-12-14) `EP-M3` Each optimization is shown equivalent within its own
      pair of trees. The committed harness ran against all four historical trees
      on Python 3.12 and 3.14: zero violations on each; within each pair the
      per-cell examined counts match exactly; the five emitter-field faults are
      rejected in every non-silent cell on both post-optimization trees;
      `AXIOM-HISTORY` re-verified. Evidence in `Artefacts and notes`.
- [x] (2026-12-14) `EP-M4` Generated workloads keep the same payloads.
      `test_event_parity_properties.py` drives the composed callback through
      `_consume_stream` with drawn lines, chunk splits, callback shapes,
      capture, echo, and populated metadata, and compares each line event with
      an oracle built from the drawn inputs (never calling `emit`). At least
      100 examples. A negative control runs the same comparison with the `env`
      fault installed and requires the divergence. The oracle's "a trailing
      empty unterminated string is not a line" rule was found by Hypothesis and
      matches the drain.
- [x] (2026-12-14) `EP-M5` The behavioural feature passes through the public
      API. `tests/features/event_parity.feature` and
      `tests/behaviour/test_event_parity_behaviour.py` run the outline (eight
      hook/mode rows), the silent run, and the mixed-hook pipeline through
      `scoped`, `SafeCmd.run_sync`, and `sh.observe` only — no injected clock
      and no private seam. The pipeline scenario checks the two hook shapes
      received the same event _objects_. All ten items pass.
- [x] (2026-12-14) `EP-M6` Documentation and roadmap are reconciled; all gates
      pass. `docs/developers-guide.md` gained "Proving event parity across hooks
      and output modes"; `docs/cuprum-design.md` §8.1.3 gained the equivalence
      paragraph and the per-child clock term; `docs/repository-layout.md` gained
      the harness module table; `docs/roadmap.md` item 5.2.3 is ticked with its
      outcome; `docs/users-guide.md` is unchanged with the reason recorded in
      `Outcomes & retrospective`. Markdownlint, mdtablefix, spelling, and nixie
      pass on every changed document.
- [x] (2026-12-14) Local commit gates at HEAD `05e474cbb`: `make check-fmt`,
      `make typecheck`, `make markdownlint`, `make nixie` pass; the Python
      lints inside `make lint` (ruff, interrogate 100%, classic and DF12
      Pylint, skylos, duplication, ambrleaks) pass. The full `make test-python`
      ran through the gate runner and reported **5766 passed, 307 skipped, 0
      failed** in 941 s at the same HEAD. Two `tests/`-directory failures seen
      earlier in bare parallel runs did not recur; they were host-load
      scheduling flakes. The 151 new tests pass in isolation and in that run.

- [x] (2026-12-14) Review repair, seven gaps. G1 the awaitable hook returns
      `_ParkedAwaitable` (an `__await__` object), and the matrix records and
      asserts each result's dispatch shape so the general branch is proven
      reached. G2 `time_rules.py` adds T4 (unused readings equal `started_at`)
      and T5 (`LineEvent.at` non-negative and non-decreasing per stage), and
      `run_bytes_sync`'s result is retained. G3 attribution reads only line
      text and argv, pipeline tags are literals from the expectation, and
      `env_mode` became a literal. G4 byte results, `lines()` deliveries, and
      `saw_peer` are retained and checked; the mode rule checks every subject's
      capture, echo, callback, and iterator. G5 the property draws capture, a
      one-to-four hook sequence, and an awaitable callback, labels six classes,
      and uses `hypothesis.find`; the module is 249 lines. G6 adds the
      `project`, `env_mode`, and `capture_mode` faults, a MODE fault, a T5
      fault, T4 negative controls, the `lines()` drain cell, per-cell
      application counts, and a syrupy snapshot of `render`. G7 the full-product
      guard states the eight modes independently, and each run's directory is
      removed in a `finally` with an end-of-process sweep for the historical
      driver.
- [x] (2026-12-14) The repair changed the checker enough that the historical
      evidence had to be re-established, not inherited: T4/T5, the non-circular
      attribution, and the new witnesses all change what a run examines. The
      `_echo_chunk` fault also broke the driver outright, because it named
      `cuprum._stream_drain_loop`, a module that exists only at HEAD; the
      problem was invisible to the ordinary suite, which never imports the
      harness against an old tree. The call site is now resolved per tree. With
      that fixed, the four trees on Python 3.12 and 3.14 report 0 violations,
      the within-pair examined counts match (100 and 112 common cells, 0
      mismatches), and the five emitter-field faults are rejected in 92 of 100
      and 104 of 112 items — the same figures as before the repair. Evidence in
      `Artefacts and notes`.
- [x] (2026-12-14) The stability loop (`Concrete steps`) ran to completion on
      the repaired harness at `a93c18414`: 100 unpinned runs and 50 runs pinned
      to two processors, **150 of 150 passed, zero failures**. Zero failures in
      150 runs bounds the per-run failure rate at about 2% at 95% confidence,
      which is the evidence the `Flakiness` tolerance asks for. No retry was
      added. The pinned set also measures the run-time tolerance: the four new
      and modified modules take 10.4 s for all 161 of their items (118 matrix,
      30 fault, 3 property, 10 behaviour) on `taskset -c 0,1`,
      well inside the 60 s limit, and no single item approaches 10 s.
- [x] (2026-12-15) The plan's full stability loop ran at `4965f9abd`: one
      hundred unpinned runs and fifty pinned to two processors, all passing with
      zero failures, each reporting 118 items, which is the 150-run evidence the
      `Flakiness` tolerance asks for — zero failures in 150 runs bounds the
      per-run failure rate at about 2% at 95% confidence, and no retry was
      added. That checker predates the T4 start-readings fix (D21), so the run
      is evidence for the matrix and checker as they stood then, not for the
      sequence comparison added afterwards. It has not been repeated, because
      the later change touches one clause and the matrix still executes all 118
      items.
      Re-measured for `Run time` at `9e7f7076`: the six modules now present,
      229 items, take 28.92 s pinned to two processors at load average 48-68,
      with the slowest single item at 1.68 s. Earlier figures in this log --
      10.4 s for 161 items and about 112 s for 165 at load 132 -- measured
      smaller sets and are not comparable with it (D20).
      The loop had earlier been recorded as a 20-run sample because sustained
      host load above 100 made it unachievable; it completed once the host
      quietened.
- [x] (2026-12-14) Third review repair, four verified defects. (1) The
      multi-contributor echo witness accepted a duplicate and an omission; it
      now proves the shared sink is one interleaving of every contributor
      exactly once (`echo_witness.py`), with negative controls for the
      interleaved-valid, duplicated, omitted, truncated, and extra-text cases.
      (2) T6's timestamp equivalence was stated more strongly than it
      establishes; the design and developers' guide now say the per-emission
      reading relation, not a per-named-line value, and the reasoning is D19
      with D2 reconciled. (3) The split classifier compared an `int` with
      `bytes`, mislabelling a split after a newline; it now compares against
      `_NEWLINE_BYTE`, and explicit boundary examples pin both sides. (4) The
      `tags_every_phase` fault asserted a minimum where the base cell applies
      it exactly twice, and the skipped-drain replacement recorded no
      application; both now assert exact counts, the drain replacement counting
      each of its calls. Table 3's `awaitable_dropped` and final-drain rows are
      reconciled with the per-cell rule sets in `fault_tables.py`.
- [x] (2026-12-19) CodeRabbit review repair on `dcbfaea95`, five documentary
      findings (D27): all 30 harness files listed in
      `docs/repository-layout.md`, `set -euo pipefail` on the historical
      procedure, the 118-item matrix breakdown corrected to 112 specification
      items plus six guard items, the `lines()` clock account aligned across
      the observation, D13, `INV-TIME` and T4, and `docs/contents.md` updated
      to describe the two pairs of historical trees. On `dcbfaea95` the
      eight-module focused run collected 236 items and passed in 11.11 s pinned
      to two processors at load average 9.43-11.20 (slowest item 0.61 s; an
      earlier run at load average about 20 took 12.48 s, slowest 0.70 s). The
      150-run stability loop on `dcbfaea95` — 100 unpinned and 50 pinned runs
      — passed 150 of 150 with zero failures, each reporting 118 matrix items.
      The full local `make test` on `dcbfaea95` ran the Python suite to
      completion at 8,995 passed, 360 skipped, 0 failed and 0 errors over 43
      sessions (6 warnings), and its Nextest run passed 312 of 312 (40
      skipped); the background command then hit its time limit during a final
      doctest crate, so `make test-rust` was run separately on the same head
      and exited 0 with 312 of 312 Nextest tests and every doctest crate passed.
- [x] (2026-12-19) ExecPlan completeness assessment
      `5-2-3-execplan-2026-12-19-16` and the resumed CodeRabbit review on
      `c25106cba` (D28): `cuprum/unittests/test_line_event_emission_parity.py`
      was 414 lines against the 400-line cap, so the fixture-population guards
      and their helper moved to
      `cuprum/unittests/test_line_event_emission_hoist_guards.py` (222 lines;
      the parity module is 219) with no change in collected tests. The whole
      local `make test` was then run as one command on the repaired tree and
      exited 0: Python 8,995 passed, 360 skipped, 0 failed and 0 errors over 43
      sessions (6 warnings), Nextest 312 of 312 with 40 skipped, and every
      doctest crate passed. Two documentary findings from the resumed review
      were also corrected: the wall-clock observation now qualifies the
      `SafeCmd.lines()` exception, and the historical procedure writes its
      driver to `$SCRATCH/drive.py` before validating. The budget figures now
      read code 8,741 net lines over 46 files, unit tests 1,643 over 13
      modules, added Python 8,727 (2,507 docstring), and 52 non-ExecPlan files.
- [x] (2026-12-19) ExecPlan completeness assessment
      `5-2-3-execplan-2026-12-19-17` on `43dc8ba2f` (D29): one finding, the
      historical driver had lost its summary line and exited successfully on
      unexpected outcomes. Restored the `items, failed with violations`
      summary and added per-cell expected-outcome validation (`bool(args.fault)
      and not cell.is_silent`), with a non-zero exit after the summary so
      `set -euo pipefail` stops the validation and fault loops.
- [x] (2026-12-19) Pre-merge check repair (D30): the
      `Testing (Property / Proof)`
      warning was resolved by adding three Hypothesis property tests for
      `_is_interleaving` to `cuprum/unittests/test_event_parity_echo_witness.py`
      (valid shuffles accepted, mutations rejected, exhaustive oracle
      agreement). The eight event-parity modules now collect 239 items; the
      focused pinned run passed all 239 (114.39 s at load average 74-92; D20).
      Budget figures updated to 8,852 net code lines over 46 files, 1,754
      unit-test lines over 13 modules, 8,838 added Python (2,513 docstring),
      and 52 non-ExecPlan files. That run was on `9f087cc57`, before the
      rebase; D31 records the repair and remeasurement on the rebased tree.
- [x] (2026-12-19) Assessment repair (D31): completeness assessment
      `5-2-3-execplan-2026-12-19-19` on `3ade4f3bf` found the echo properties
      never required a choice between contributors sharing a character, and
      no generated same-length duplicate-and-omit case. Added shared-alphabet
      strategies, the fixed `acab` case for `("ab", "ac")`, and a generated
      same-length duplicate-and-omit property; the oracle property now draws
      shared-alphabet contributors. The echo-witness module has 14 tests (304
      lines) and the eight event-parity modules collect 242 items; the pinned
      run on the repaired tree passed all 242 in 10.74 s at load average
      12.86-15.31 (inside the 60-second threshold; D20). Budget figures updated
      to 8,927 net code lines over 46 files, 1,829 unit-test lines over 13
      modules, 8,913 added Python (1,524 blank, 220 comments, 2,521 docstring,
      4,648 executable), and 52 non-ExecPlan files. The full local `make test`
      on this tree exited 0 as one command: Python 9,022 passed, 360 skipped,
      0 failed, 0 errors over 43 sessions (6 warnings); Nextest 312/312 with 40
      skipped; every doctest crate passed.
- [x] (2026-12-19) CodeRabbit review repair (D32): four findings from the
      resumed review on `c6141ca34`. The same-length duplicate generator now
      draws disjoint alphabets and asserts the sink is outside
      `_all_interleavings` before requiring rejection; `_emit_one_line` takes
      `_StageObservation` and drops the `ty` suppression; the hoist-guard tests
      use a pytest `captured` fixture; and C9 plus the `concurrent_script`
      docstring state the 10-second peer deadline as a failure condition. The
      eight event-parity modules still collect 242 items; the pinned rerun
      passed all 242 in 52.20 s at load average 57.92-63.29 (inside the
      60-second threshold). Budget figures updated to 8,943 net code lines over
      46 files, 1,843 unit-test lines over 13 modules, 8,929 added Python
      (1,524 blank, 220 comments, 2,524 docstring, 4,661 executable), and 52
      non-ExecPlan files.
- [x] (2026-12-19) CodeRabbit review follow-up (D33): the confirmation reply on
      the peer-deadline thread noted that C9 did not make the real-time
      exception explicit and that the description did not match the loop
      (deadline set after the witness write; existence checked before the
      deadline). C9 and the `concurrent_script` docstring now state the
      exception and describe the loop exactly. The pinned rerun passed all 242
      in 12.65 s at load average 50.56-52.68, and the full local `make test`
      passed at `8bbe4fdc2` as one command (Python 9,022 passed, 360 skipped;
      Nextest 312/312; every doctest). Budget figures updated to 8,946 net code
      lines over 46 files, 1,843 unit-test lines over 13 modules, 8,932 added
      Python (1,524 blank, 220 comments, 2,527 docstring, 4,661 executable),
      and 52 non-ExecPlan files.

## Surprises & discoveries

- Observation: a Hypothesis strategy over arbitrary text must exclude the
  surrogate category (`Cs`). Evidence: a two-processor stability run under a
  fresh seed drew a lone `\ud800`, which is a valid Python `str` but cannot be
  UTF-8 encoded; the property encodes each line to build its chunked reader and
  failed with `UnicodeEncodeError`. A child writes bytes, so no surrogate can
  reach a line event. Impact: the property's `alphabet` now excludes `Cs`, as
  the drain's own generators already do; twelve fixed seeds are clean.
- Observation: the test

  ```text
  test_rust_formatter_toolchain.py::test_formatter_skips_are_limited_to_known_rstest_fixtures
  ```

  failed once under a concurrent host build, not because of this change.
  Evidence: the failure named
  `rust/target/.cuprum-test-run.<id>/cargo-home/registry/src/.../lib.rs`, a
  gitignored scratch cargo home another run left under `rust/target/`, and the
  test's `rust/**/*.rs` glob scans it. Removing the stale `.cuprum-test-run.*`
  directories makes the test pass in isolation. Impact: a pre-existing glob
  that does not exclude `rust/target/`; this change does not touch Rust, so the
  milestone gate ran after clearing the scratch output.
- Observation: the existing in-process parity fixtures compare five invariant
  fields only as `None == None`. Evidence: `_make_observation` and
  `_observation` (`cuprum/unittests/test_line_event_emission_support.py`,
  `…_support_props.py`) set `cwd=None` and `env_overlay=None` and leave
  `env_mode`, `resolved_path`, and `capture_mode` at their `None` defaults. In
  a scratch copy of `c966dbf14`, editing `_LineEventEmitter.emit_line` to pass
  `None` for any of the five left all 161 focused tests green. In a wider run
  of 518 modules, `env=None` still passed everything, `cwd=None` and
  `resolved_path=None` failed one test each, `capture_mode=None` two, and
  `env_mode=None` four. Impact: EP-M1 exists, and `env=None` is this plan's
  strongest red evidence.
- Observation: the true "before" code is runnable. Evidence: `git archive` of
  each historical commit runs under the current interpreter with no native
  extension, and every tree's public API accepts `capture`, `echo`, `on_line`,
  `cwd`, `env`, and `tags`. Impact: historical validation runs the real trees.
- Observation: the first draft's baseline did not isolate the optimizations.
  Evidence: `71aaf3ebe^` is `7b86b904` and `c0e871fc5^` is `4419c7c6`; each
  optimization's production diff touches one file (`cuprum/_line_callbacks.py`,
  +128/−13; `cuprum/_observability.py`, +34/−16). Between `71aaf3ebe` and
  `4419c7c6`, 106 commits changed nine files of the emission path by 1,451
  insertions and 698 deletions, including moving the emitter to its own module
  and bounding task retention; since `c0e871fc5`, `#753` changed
  `cuprum/_stream_line_consumer.py`. Impact: D2 now judges each optimization
  within its own pair.
- Observation: a prototype of the specification passes on all four historical
  trees and on `origin/main`, on Python 3.12 and 3.14, three repetitions each.
  Each run examined 455 line events in 64 cells (490 with a CRLF line added),
  and the seeded faults were rejected. Impact: no production defect is
  expected; see `Artefacts and notes`.
- Observation: `LineEvent.at` is measured from each stage's own start, and a
  pipeline delivers every stage's stderr to one `on_line` callback. The
  prototype first required `at` to be non-decreasing per stream and failed on
  three runs for that reason alone. Impact: `at` is ordered per stage and
  stream, never per stream.
- Observation: two hooks sharing one recorder made traces nondeterministic.
  Impact: every hook has its own recorder.
- Observation: the wall clock is read once per event _plus_ once per spawned
  child — except a `SafeCmd.lines()` run, which takes no spawn-time wall-clock
  reading and publishes `started_at` at its `0.0` default (D13). Evidence: a
  counting clock saw 12 reads for 11 events in a command and 19 for 17 in a
  pipeline; the unowned readings equal the result's `started_at` values
  exactly. The reads are `wall_clock_started_at` in
  `cuprum/_subprocess_execution.py` and `cuprum/_pipeline_spawn.py`, and exist
  in `7b86b904`. Impact: `INV-TIME` carries that term, with the `lines()`
  exception recorded in D13 and T4.
- Observation: with capture, echo, and `on_line` all off, streams are bound to
  `/dev/null` and no line event exists, but lifecycle events still carry pids.
  Impact: the silent mode is a real cell, and pids need a witness outside
  stdout.
- Observation: a hook that waits only for `exit` does not detect a skipped final
  drain, because the woken tasks finish in the loop turn that stops the loop.
  Adding 200 yields does detect it. Impact: R8.
- Observation: the profiling harness's `--line-callbacks` flag installs an
  _observe hook_, not `on_line`. Impact: see D4.

- Observation: the property's labels were empty without a cardinality-aware
  generator. Evidence: with a filter over a small alphabet for names and a
  uniform chunk split, a 100-example run never reached `split-multibyte` or
  `callback-awaitable` at a usable rate (0.44% and 0.88%), and 51.77% of
  examples were discarded because the printable filter could not be satisfied.
  Impact: names are drawn from printable ASCII, multi-byte characters are mixed
  into the line alphabet, and the chunk split is drawn from a table naming the
  classes it can hit; the same 100 examples now include 31.73%
  `split-multibyte`, 46.15% `callback-awaitable`, and 50% `split-inside-line`.
- Observation: the T4 count sees a dropped line as a lost reading. Evidence: a
  dropped line event leaves its wall-clock reading unspent, so the readings no
  event carries exceed one per stage and TIME rejects the row alongside LINES.
  Impact: Table 3 now predicts `LINES, TIME` for `line_dropped` (D14).
- Observation: altering a line's text also unattributes its event. Evidence: a
  line event is attributed by its text; an upper-cased or CR-retaining line
  matches no workload text, so the literal rule reports it as unattributable in
  addition to LINES. Impact: `line_altered` and `cr_kept` now predict
  `LINES, LITERAL` (D14).
- Observation: the `lines()` driver takes no spawn-time wall-clock reading and
  publishes a placeholder `started_at`. Evidence: `SafeCmd.lines()` reads the
  monotonic clock at spawn for its per-line `at` stamps and publishes no
  wall-clock start: `CommandResult.started_at` is its `0.0` default, while
  every other path reports a real wall-clock start. Impact: T4 is checked in
  full where a real start is reported, and line iteration is checked only for
  stray readings (D13). The production gap is recorded as a residual, not
  changed (C1).
- Observation: an emitter-field fault composed before its block does not see
  it. Evidence: the property's negative control composed its callback before
  entering `faults.installed("env")`, so the callback held the real factory and
  the fault never reached the emitter. Impact: the control composes inside the
  block; the plain matrix runner already does.
- Observation: the time rule did not associate a reading with its emission.
  Evidence: it required each timestamp to be a fresh, distinct reading and the
  unused readings to equal the results' starts, which fixes the reading
  _multiset_ but not the position of any one reading. A `stamps_swapped` fault
  that exchanges a stage's `start` and `exit` readings left every earlier
  clause satisfied; with the new T6 association clause neutered, the run passed
  with no violation at all. Impact: T6 compares the k-th emission with the k-th
  post-spawn reading, `stamps_swapped` is a seeded fault rejected by T6 alone,
  and D2's "determines the same values" claim is reconciled as a sequence
  relation rather than a set relation.
- Observation: a lost hook record is also a lost reading position. Evidence:
  `awaitable_dropped` kept the reading for each dropped event unspent, so T6
  sees a shorter stamp sequence than the emission sequence and joins LINES and
  HOOK in rejecting it. Impact: that row's predicted rule set gained TIME (D14).
- Observation: the multi-contributor echo witness accepted a duplicate and an
  omission. Evidence: its multiset check was `sum(echoed.count(text))` plus a
  total-length comparison, and for contributors `a-one\na-two\n` and
  `b-one\nb-two\n` the sink `a-one\na-two\na-one\na-two\n` gave two matches and
  a matching length while `b` was absent. Impact: the witness now proves the
  sink is one interleaving of every contributor exactly once, in that
  contributor's own order, and its own negative controls pin the interleaved-
  valid, duplicated, omitted, truncated, and extra-text cases
  (`echo_witness.py`).
- Observation: T6's equivalence is per emission, not per named line. Evidence:
  T6 ties each event to the reading taken for its own emission in the order the
  hook observed emissions; it fixes no stdout-versus-stderr order, so a named
  line on each stream may carry either reading depending on drain order.
  Impact: the `docs/cuprum-design.md` §8.1.3 sentence is narrowed to the
  sequence relation, and the narrowing is recorded as D19 (D2 reconciled).
- Observation: the split classifier's newline test compared an `int` with a
  `bytes`. Evidence: `payload[split - 1] != b"\n"` is always true because
  indexing `bytes` yields an `int`, so a split immediately after a newline was
  labelled `split-inside-line`; the `hypothesis.find` reachability test cannot
  see it because it reaches the label through the same classifier. Impact:
  `classify` now compares against `_NEWLINE_BYTE`, and explicit positive and
  negative boundary examples pin both sides of the newline.
- Observation: the skipped-drain replacement recorded no application. Evidence:
  its `applied == 0` assertion could not tell the replacement from a run that
  never reached finalization. Impact: the replacement increments the fault
  counter on every call, and the three drain cells each assert the exact call
  count expected for their subject.
- Observation: the `tags_every_phase` fault asserted only a minimum. Evidence:
  the base cell composes two stream emitters and the fault applied exactly
  twice; `>= 1` would pass a seam that stopped biting in one stream. Impact:
  that test now asserts exactly two.

## Decision log

All decisions: 2026-11-25, planning agent, revised after expert review. They
take effect when the user approves the plan.

- D1. Decision: the core matrix is the full Cartesian product of hook kind
  (`sync`, `async`, `awaitable`, `mixed`), `capture`, `echo`, and `on_line`
  (each on or off), and subject (`command`, `pipeline`, `lines`): 4 × 8 × 3 =
  96 cells. `lines` is `SafeCmd.lines()` (D4). Rationale: the roadmap says
  "every combination", and the product is cheap, so no covering-array argument
  about which combinations matter is needed. The kinds follow the three
  branches of `_emit_observe_hook`: `sync` returns `None`; `async` is an
  `async def`, a native coroutine; `awaitable` is a plain callable returning an
  object with `__await__`, which reaches `inspect.isawaitable`, and it parks as
  R8 describes; `mixed` registers `sync` and `awaitable` together. `pipeline`
  is a subject because pipelines build their observations elsewhere. Two
  specification-only groups sit beside the product (D12). Rejected as axes:
  per-stream overrides and the stream backend (D11).
- D2. Decision (user, 2026-12-03): validate the specification against the old
  trees once and commit nothing. The "before and after" for each optimization
  is a pair of trees that differ by exactly that optimization's commit:
  `7b86b904` and `71aaf3ebe` for 5.2.1, `4419c7c6` and `c0e871fc5` for 5.2.2.
  During EP-M3 the committed checker runs the full matrix against all four
  trees; the result, commands, and examined counts are recorded in this plan
  and summarized in `docs/cuprum-design.md` §8.1.3. Equivalence follows because
  the specification fixes every named field — programme, argv, cwd, env, pid,
  line, and the timestamp relations — to a literal or a relation the workload
  determines, so two trees that both satisfy it in a cell emit the same values
  for those fields there. Rejected: comparing one old tree with HEAD, which
  attributes 107 unrelated commits to the optimizations (R1); committing a
  trace, which would need a lifecycle and an old-tree importer kept alive
  indefinitely; a frozen copy of the old functions, which 5.2.2's D4 rejected.
  Consequence: after EP-M3 the harness carries no obligation to import under
  the old trees. If it stops doing so, the recorded evidence stands; it is not
  re-run.
- D2 (reconciliation, 2026-12-14, review repair): the phrase "determines the
  same values" is read strictly from now on, and the specification now earns
  it. Before this repair the time rule constrained each event's timestamp to
  _a_ fresh, distinct reading of the injected clock, and constrained the
  readings no event carries to the results' `started_at` values. Those three
  facts fix the _multiset_ of readings an event sequence carries, not the
  position of any one reading in it: two lifecycle events that exchanged their
  readings satisfied all of them, so two trees could have differed there while
  both satisfied the specification. T6 closes that gap by requiring the k-th
  emission to carry the k-th reading taken after the per-stage spawn reads, and
  the `stamps_swapped` fault swaps a stage's `start` and `exit` readings and is
  rejected by T6 alone (the time rule is the only rule that fires). With that
  clause, a pair that both satisfy the specification emits the same timestamp
  _sequence_, not merely the same reading set, so D2's inference holds for the
  field it names. The `docs/cuprum-design.md` §8.1.3 claim now states the
  sequence relation rather than leaving it to be inferred. D2's inference is
  earned by the historical passes that actually check each clause, and the
  passes differ: pass 1 compares the literals except `env_mode`'s and reads the
  stage tags from the event under test, so it cannot carry the inference for
  those; pass 2 adds `env_mode`'s literal, the stage tags, T4 and T5; and the
  reading-sequence relation is carried by pass 3 alone. Passes 1 and 2 cannot
  see the difference T6 closes.
- D3. Decision: no projection or trace type. Rationale: D2 removed the only
  consumer. A prototype digest of projected fields matched within each pair
  during planning; it is evidence, not a deliverable.
- D4. Decision (user, 2026-12-12: "go with the principle of least surprise"):
  "line-callback mode" covers both things a user would call by that name, and
  both are crossed in full. Three readings exist. (a)
  `RunOutputOptions.on_line`, the caller's callback, composed into the same
  per-line closure as observe-hook emission: it is the `on_line` axis. (b)
  `SafeCmd.lines()`, the reading most users would mean: it is a subject,
  crossed with every hook kind, capture, echo, and a caller `on_line`, 32
  cells. It installs its own awaitable-returning sink, so none of its cells is
  silent, and it has its own spawn and finalization path. (c) The profiling
  baseline's "line-callback" scenario (`--line-callbacks`), which installs an
  _observe hook_ that counts line events: that is the hook axis, already
  crossed. A planning probe ran all 32 `lines()` cells on the four historical
  trees and on `main`, on Python 3.12 and 3.14, with no violation.
- D5. Decision: the in-run oracle for a line event's invariant fields is its own
  stage's `start` event, plus literals. Rationale: `start` is built by the
  generic `_StageObservation.emit`, which neither optimization changed, so no
  patched reference path is needed. Because `emit` and the emitter could drift
  together, every field the workload knows is also compared with a literal:
  `program`, `argv`, `cwd`, `env`, `pid`, `line`, `project`, `env_mode`,
  `capture_mode`, and `tags`, whose `capture` and `echo` entries are the only
  payload that varies by mode.
- D6. Decision: no Rust, `rstest`, `rstest-bdd`, `proptest`, `insta`, Kani,
  Verus, or CrossHair work. Rationale: the change adds no production logic,
  axiom, or Rust code. The obligations concern CPython object identity, asyncio
  scheduling, and child processes, which a solver cannot explore; the finite
  part is enumerated exhaustively and the open-ended part uses Hypothesis.
  Items 5.2.1 and 5.2.2 reached the same conclusion.
- D7. Decision: syrupy is used once, for the rendered violation report.
  Rationale: it is what a person reads when a cell fails, it has several
  variants, and its inputs are constructed, so it is deterministic. Payloads
  are asserted semantically, never by snapshot.
- D8. Decision: no ADR. Rationale: the suite changes no architecture, interface,
  or policy. The historical evidence of D2 is summarized in
  `docs/cuprum-design.md` §8.1.3.
- D9. Decision: the specification and its faults (EP-M2) come before the
  historical runs (EP-M3). Rationale: a historical pass by a checker whose
  ability to fail is unproven would be no evidence.
- D10. Decision: events are attributed to a stage by what cannot be under test
  at that moment — lifecycle events by argv, line events by line text, which
  the workload makes unique per stage and stream. `exec_id` and the stage tags
  are then checked against that attribution. Rationale: grouping by `exec_id`
  or tags would make those checks circular. An event that cannot be attributed
  is itself a violation.
- D11. Decision: no per-stream override axis, and no backend axis or
  Rust-backend slice. Cells pin `CUPRUM_STREAM_BACKEND=python`, as the
  historical trees run without the extension. Per-stream overrides only decide
  which streams are consumed, and no field the optimizations bound depends on
  them: the asymmetric `echo_stdout` and `echo_stderr` tags come from
  `_base_stage_tags`, which neither optimization touched. The backend affects
  only the pump between stages and never a line-observed stream, and CI's
  ordinary jobs skip extension tests, so a backend slice would report success
  for not running unless added to `EXTENSION_TEST_TARGETS`.
- D12. Decision (recommended 2026-12-03; accepted by the user 2026-12-12): two
  specification-only groups beside the product. (1) Byte mode, `run_bytes_sync`
  with each hook kind and `capture`, `echo`, or both (12 cells; `on_line` is
  refused in byte mode). It is the only path on which every line event carries
  `capture_mode` `BYTES`, and on which undecodable bytes reach line events as
  replacement characters. `run_bytes` first appears after 5.2.1, so it is
  validated on the 5.2.2 pair and HEAD only; a planning probe found its line
  events equal to its `start` event on all three. (2) `run_concurrent`, one
  item per hook kind: two commands with distinct scripts under shared hooks,
  whose children rendezvous through their witness files so the runs provably
  overlap. The hoist bound per-stream state, and state shared across streams is
  exactly the defect overlap would expose. In all, 16 items and about 20
  children. `SafeCmd.lines()`, first recommended here as four items, is now a
  full subject of the matrix (D4).

- D13. Decision (2026-12-14, review repair): T4's start-value comparison is
  applied only where a result reports a real start. A command and a pipeline
  report the wall-clock instant their child was spawned; a byte run reports the
  same field on its own result class; a `lines()` run takes no spawn-time
  wall-clock reading at all, only the monotonic reading its per-line `at`
  stamps use, and publishes `started_at` at its `0.0` default. The last is a
  production inconsistency, not a test choice: C1 forbids changing it here, so
  the harness records it as a residual and still checks that line iteration
  leaves no stray reading. Rationale: buying a uniform rule by exempting the
  field would hide the very relation T4 exists to check everywhere it can be
  checked.
- D14. Decision (2026-12-14, review repair): three rows of Table 3 were
  mispredicted and the table is corrected in place, with the reason recorded
  here as the `Prediction` tolerance requires. `line_dropped` trips
  `LINES, TIME`, because a dropped event leaves its reading unspent and T4
  counts it. `line_altered` and `cr_kept` trip `LINES, LITERAL`, because an
  altered line text no longer attributes to its stage by text and the literal
  rule reports the event as unattributable. The rules were not weakened to
  match the table, and the table's `line_dropped` row now reads `LINES, TIME`
  as it should.
- D15. Decision (2026-12-14, review repair): `env_mode` is checked as the
  literal `overlay`. The harness supplies no per-call environment policy and
  `ExecutionContext` defaults to `EnvMode.OVERLAY`, so every run composes
  `OVERLAY` with the ambient context's mode and the observed value is exactly
  `overlay`; the probe in `Surprises & discoveries` confirmed it on all six
  representative cells.
- D16. Decision (2026-12-14, review repair): the time rule gains a sixth clause
  (T6) that associates each emission with its own reading, and the
  `awaitable_dropped` row of Table 3 now reads `LINES, HOOK, TIME`. T6 is
  required for D2's inference: before it, the time rule fixed only the reading
  multiset, so two trees could have swapped two readings while both satisfied
  it. The row change is a `Prediction`-tolerance correction, for the same reason
  `line_dropped` gained TIME earlier: a hook whose records are dropped leaves
  each dropped event's reading unspent, so T6 sees a shorter stamp sequence
  than the emission sequence. The rules were not weakened; a new
  `stamps_swapped` fault, exchanged between a stage's `start` and `exit`,
  applies twice on the base cell and is rejected by TIME alone, proving T6
  catches a swap that leaves every other clause satisfied.
- D19. Decision (2026-12-14, review repair): D2's equivalence is narrowed to
  the per-emission reading relation, and the stronger per-line claim is not
  made. T6 ties each event to the reading taken for _its_ emission in the order
  the hook observed emissions, but it does not fix the order between stdout and
  stderr: Cuprum does not guarantee one, so two valid runs can assign different
  readings to the same named line when that line is on a different stream. The
  earlier `docs/cuprum-design.md` §8.1.3 sentence ("emits the same values for
  the fields the item names") therefore overstated the timestamp clause, and it
  is narrowed to state the sequence relation T6 establishes. Option (b) —
  proving the stronger per-line claim — would need a cross-stream order that C9
  forbids relying on and production does not provide, so it is not achievable
  here. D2's reconciliation above is read with this decision: for the timestamp
  field, "the same values" means the same reading for the same emission, not
  the same reading for a named line across streams. The rendered report, the
  tables, and the developers' guide are updated to say the same.

  As part of this repair the mode rule's echo witness was also corrected: it
  counted contributor substrings and a total length, which accepted two copies
  of one contributor with another omitted (both sums matched). It now proves
  the sink is a single interleaving of every contributor exactly once, which
  still forbids requiring the contributions to be contiguous — a valid sink may
  interleave two children's chunks (C9). Negative controls pin an
  interleaved-valid case that must pass, a duplicated-contributor case, and an
  omitted-contributor case that must each fail and name the echo witness.
- D17. Decision (2026-12-14, review repair): the mode-coupled faults assert
  exact application counts for every per-stream seam, and a minimum with no
  maximum for the echo seam. A per-stream seam applies once for each composed
  stream a cell composes — two for a non-silent command, three for a pipeline —
  so its count is fixed and is asserted in accepted cells as well as rejected
  ones. The echo seam applies once per read _chunk_, and how a child's writes
  split across reads is a scheduling detail C9 forbids depending on, so its
  prediction is "at least one per echoed stream". `echo_dropped` on a
  pipeline-with-capture cell was the case that showed this: it applied four
  times, not three, because one stream's bytes arrived in two chunks. The "at
  least once" of the first draft is replaced by these counts, and the skipped
  drain now asserts its exact per-cell rule set and primary field rather than
  only that `LINES` is among the rules. The mode and skipped-drain tables moved
  to `fault_tables.py` so `fault_rows.py` stays under the cap.
- D18. Decision (2026-12-14, review repair): a byte-mode cell's capture is
  compared as raw bytes, not decoded text. Decoding a byte run with
  `errors="replace"` maps every undecodable byte to U+FFFD, so `b"\xff-raw"` and
  `b"\xfe-raw"` decode to the same string; a decoded comparison would call a
  changed invalid byte equal. The runner now keeps `captured_raw` alongside the
  decoded `captured`, and the capture witness reads the raw view for a byte
  cell. The `bytes_byte_changed` fault replaces the first `\xff` with `\xfe` at
  the render seam, applies once, and is rejected by MODE naming `capture`; with
  the decoded path emulated it passes unviolated, which is the gap this closes.
  The raw comparison lives in `byte_capture.py`, split from `mode_rules.py` to
  stay under the cap.
- D20. Decision (2026-12-15, review repair): the `Run time` tolerance is met,
  and the earlier over-budget figure is recorded as a saturation observation
  rather than as a breach of the trigger. The trigger says "stop if the new
  modules add more than 60 seconds to a serial run confined to two processors".
  Measured that way, all eight modules and 233 items take 12.21 s at load
  average 10.76, with the slowest single item at 0.82 s, so neither half of the
  trigger fires. (An earlier six-module, 229-item set took 28.92 s at load
  48-68; the controls added since are cheaper than the matrix they sit beside.)
  The over-budget run was about 112 s at load average 132 on the same machine,
  where a bare interpreter spawn alone cost about 470 ms against about 30 ms
  idle; it also covered a smaller set, the four modules then present, 165
  items. That load is a property of the host, not of the modules, and
  reproducing it would measure the host's queue rather than the suite. Both
  figures stay in the plan with the load and item count each was taken at, so a
  reader can see which one the trigger is judged against. The suite's cost is
  dominated by one real child per cell, which is the property under test and
  cannot be reduced without weakening it.
- D21. Decision (2026-12-15, Codex review): the start-readings clause compares
  the unspent readings with the results' `started_at` _by position_, not as two
  sorted multisets. The first implementation sorted both sides, which discards
  which stage owns each reading: a two-stage pipeline and the same run with its
  two `started_at` values exchanged produced zero violations under every rule,
  because both stages still carried a fresh reading and the multiset was
  unchanged. That is precisely the defect the clause exists to catch, so the
  check now walks the clock readings in the order they were taken — spawn reads
  are the first one per stage, before any emission — and compares that sequence
  with `started_at` in stage order.
  `cuprum/unittests/test_event_parity_start_swapped.py` drives a real pipeline,
  swaps the two starts, and requires T4 to fire naming `started_at`; it fails
  against the sorted comparison and passes against this one, so the control is
  not vacuous. `_emission_readings` keeps removing starts by value, which is
  still correct because the clock never repeats a reading. The clause now
  proves what its docstring always claimed: a reading assigned to the wrong
  stage is rejected.
- D22. Decision (2026-12-15, CodeRabbit review): four checker and helper
  behaviours found in review are closed, each with the smallest input that
  distinguished the broken version from the fixed one. A callback stamp of
  `nan` answers `False` to both `at < 0` and `at < last`, so it is now rejected
  by an explicit `math.isfinite` check before either comparison. A delivery
  whose stage cannot be attributed carries `None`, which cannot be ordered
  against an `int` stage key, so the callback multiset is compared with
  `collections.Counter` rather than `sorted`. `_FaultInstall.__enter__` now
  restores its earlier patches when a later one raises, because without that
  the block never starts, `__exit__` never runs, and a leaked patch corrupts
  every later cell. The property's awaitable callback records its delivery
  _after_ its suspension point, so a drain that never awaits it leaves the
  delivery unrecorded and the witness fires — recording before the first
  `await` made the witness blind to exactly the skipped-drain defect it exists
  to catch. The metadata property now draws each hoisted field independently,
  because drawing them all absent or all present leaves a partial hoist
  unreachable. `cuprum/unittests/test_event_parity_checker_hardening.py` pins
  the multiset and rollback cases; both are proven non-vacuous by reverting the
  fix and watching them fail.
- D23. Decision (2026-12-15, review repair): every fix in D22 now has a control
  that exercises _the function carrying the defect_, and each is proven
  non-vacuous by reverting the fix. Three corrections were needed to get there.
  The multiset control had called `_order_findings`, which sorts on a `str` key
  and was never at risk; it now drives `_callback_witness` through a real
  callback cell with one delivery whose text no stage wrote, which is the only
  way a `None` stage key arises. There was no control for the non-finite stamp
  at all; one now replaces a real delivery's stamp with `nan` and requires the
  finiteness finding, which disappears when the guard is removed. The awaitable
  and metadata fixes had no controls either: `callback_awaitable_discarded`
  drops the awaitable the callback returns and the property requires the
  divergence, and a partial-hoist control clears ``cwd`` on an env-less
  observation and requires the shared oracle comparison to name it. The
  metadata strategy also moved to `test_line_event_emission_metadata_props.py`
  when its home module reached 432 lines against the 400-line limit, and the
  two caller-callback faults moved to `callback_faults.py` when adding the
  discard fault took `hook_faults.py` to 407. Both splits were found by a gate
  rather than by inspection: the first by this plan's own cap audit, the second
  by `make lint`, whose classic Pylint pass runs over the whole tree where a
  path-restricted local run had reported a clean 10.00/10. The lesson is
  recorded because it recurred: a narrower local check is not the gate.
- D24. Decision (2026-12-15, review repair): the partial-hoist control is
  driven through the composed callback under a real fault, not asserted on a
  hand-built dictionary. The first version changed a mapping and repeated the
  population check, which proved nothing: it would have passed had the
  independent-metadata strategy been reverted, and it set ``env`` populated, so
  it never reached the defect it was supposed to model. The control now binds a
  working directory onto an env-less observation — the one combination where
  the two fields disagree, since a wholly absent fixture already has ``cwd``
  unset and cannot show the fault — installs a `cwd_cleared_when_env_absent`
  transform on the production emitter, and drives the real composed callback
  through the property's shared `_assert_oracle_parity` comparison: the clean
  case passes, and with the fault installed the comparison rejects the line
  event naming ``cwd`` (D26). That fault in turn took `faults.py` past the cap,
  so the emitter-field installers moved to `emitter_faults.py`; `faults.py` is
  332 lines and the new module 117.
- D25. Decision (2026-12-18, repository owner): the `Tolerances` size ceilings
  are raised from 2,400 net code lines and 26 non-ExecPlan files to 10,000 net
  code lines and 60 non-ExecPlan files. The original ceilings were exceeded and
  the overrun had been recorded as an escalation, not waived, on the basis that
  accepting or re-baselining it was the repository owner's decision. The owner
  authorized the exception; the rebased head (merge base `9a3cf2b0e`) measures
  8,741 net code lines over 46 code files and 52 non-ExecPlan files, so it is
  within both amended ceilings. The documentation (188 of 220), snapshot (8 of
  80) and configuration (0 of 20) ceilings are unchanged and were already met.
  The account recorded in `Outcomes & retrospective` states where the budget
  went — 6,695 lines in the harness helpers, 1,643 in unit tests, 366 in
  behaviour tests, 37 in the feature, with 4,511 of the 8,727 added Python
  lines executable and the rest docstrings, blank lines and comments — and what
  was done to limit duplication, reinvention and unnecessary code: the
  duplication gate passes with no exception; the 43 fault installers share
  seven generic mechanisms, one patch/rollback path and no dispatch table;
  rules share one engine; field sets are derived from the dataclasses; existing
  support modules and production internals are reused; planning-time reductions
  and review-time replacements removed known dead or vacuous code. No pruning
  pass over the whole harness was done, and no section was cut, no rule
  weakened and no fault dropped to fit a budget.
- D26. Decision (2026-12-18, CodeRabbit review repair): three review findings
  are resolved at the current head. `stamps_swapped` previously held only the
  `start` event, which delivered intervening lines ahead of it and reordered
  the run; it now buffers events from the first `start` until the last started
  stage exits and releases them in arrival order, exchanging only the `start`
  and `exit` readings. A `stamps_buffered` control makes the same delay without
  swapping and must be accepted by every rule, so the exchange is the only
  difference. The partial-hoist control also runs the shared
  `_assert_oracle_parity` comparison (clean passes, faulted raises naming
  `cwd`), and the oracle property carries a fixed `_EXAMPLE_PARTIAL_METADATA`
  case with populated ``cwd`` and absent ``env``. The design document now
  states the `SafeCmd.lines()` exception to the per-child wall-clock term
  (`started_at` `0.0`, D13, issue #846), the over-long inline links became
  reference-style definitions, and the hyphen in an adverb phrase was removed.
  The new buffer took `hook_faults.py` past the 400-line cap, so it lives in
  `stamp_buffer.py`, shared by both the swap fault and its control.
- D27. Decision (2026-12-19, CodeRabbit review repair): five documentary
  findings on `dcbfaea95` are corrected without touching production code or
  changing the matrix. `docs/repository-layout.md` Table 5 now lists all 30
  files under `tests/helpers/event_parity/`, adding `__init__.py`,
  `backend_pin.py`, `iterator_witness.py`, `byte_capture.py`, `fault_tables.py`
  and `property_checks.py` with jobs read from their module docstrings. The
  historical-procedure shell block now starts `set -euo pipefail`, so a failed
  isolation `test` stops before any tree is archived or run; the pipeline to
  `tee` still reports a failing `validate` run because `pipefail` is kept.
  Criterion 1's matrix breakdown now reads 112 specification items plus six
  guard items (four guards and two parametrizations of the awaitable-dispatch
  guard), which is the 118 items pytest collects. The `lines()` clock account
  now says everywhere — the observation, D13, `INV-TIME` and T4 — that
  `SafeCmd.lines()` takes no spawn-time wall-clock reading (it takes only the
  monotonic reading its per-line `at` stamps use) and publishes `started_at` at
  its `0.0` default, so T4 is checked in full where a real start is reported
  and checked for stray readings only on a `lines()` run. `docs/contents.md`
  now describes the implementation and the two pairs of historical trees rather
  than an approval-gated plan compared with a record captured before 5.2.1.
  `time_rules.py`'s module docstring, which said "Five clauses", now lists all
  six and the `lines()` exception, and the measured budget figures move to
  match that docstring edit: code 8,714 net lines, harness 6,695, added Python
  8,699 (2,495 docstring); documentation is 188 net lines after the two
  documentation edits and remains within its unchanged 220-line ceiling.
- D28. Decision (2026-12-19, assessment repair): the ExecPlan completeness
  assessment `5-2-3-execplan-2026-12-19-16` on `c25106cba` returned not clear
  with two findings, both accepted.
  `cuprum/unittests/test_line_event_emission_parity.py` was 414 lines against
  the 400-line per-file cap, so the fixture-population guards
  (`TestEveryHoistedFieldIsPopulated` and its shared constants and emission
  helper) moved to `cuprum/unittests/test_line_event_emission_hoist_guards.py`
  (222 lines), leaving the parity module at 219 lines; the collected test count
  is unchanged. The whole local `make test` was then run again as one command
  on the repaired tree and exited 0: Python 8,995 passed, 360 skipped, 0 failed
  and 0 errors over 43 sessions (6 warnings), Nextest 312 of 312 with 40
  skipped, and every doctest crate passed. That single-command run closes the
  gap left when the earlier background invocation hit its tool time limit
  during a final doctest crate; `Outcomes & retrospective` records it. The
  budget figures move to code 8,741 net lines over 46 files, 1,643 unit-test
  lines over 13 modules, 8,727 added Python lines (2,507 docstring) and 52
  non-ExecPlan files. Two documentary findings from the resumed CodeRabbit
  review on `c25106cba` were also corrected: the wall-clock observation now
  carries the `lines()` exception, and the historical procedure writes its
  driver to `$SCRATCH/drive.py` before validating.

- D29. Decision (2026-12-19, assessment repair): the ExecPlan completeness
  assessment `5-2-3-execplan-2026-12-19-17` on `43dc8ba2f` returned not clear
  with one finding, accepted: the historical procedure's driver heredoc had
  lost the final summary `print`, and it exited 0 when a clean cell had
  violations or an expected fault was accepted. The driver now prints
  `f"{args.tree.name}: {len(cells)} items, {failed} with violations"` and
  checks each cell against `bool(args.fault) and not cell.is_silent`; it
  collects the mismatched cell ids in `wrong` and exits non-zero after the
  summary when any cell differs, which `set -euo pipefail` turns into a failed
  validation or fault loop. This corrects the repeat procedure only; the
  recorded historical passes remain as recorded (D2).

- D30. Decision (2026-12-19, pre-merge check repair): the
  `Testing (Property / Proof)` pre-merge warning asked for a Hypothesis
  property test of the multi-contributor echo interleaving invariant.
  `_is_interleaving` now has three property tests in
  `cuprum/unittests/test_event_parity_echo_witness.py`: generated valid
  shuffles are accepted, generated mutations (duplicate, omit, truncate,
  append) are rejected, and the witness agrees with an exhaustive brute-force
  shuffle oracle on arbitrary candidates. The eight event-parity modules now
  collect 239 items (236 at `dcbfaea95`); the pinned run on `9f087cc57`, before
  the rebase, passed 239 items in 114.39 s at load average 74-92 (D20; the
  236-item run at load average 9.43-11.20 took 11.11 s; the three added
  property tests took 3.30 s alone in the focused module). Budget figures then
  read code 8,852 net lines over 46 files, unit tests 1,754 over 13 modules,
  8,838 added Python lines (1,510 blank, 220 comments, 2,513 docstring, 4,595
  executable), and 52 non-ExecPlan files. D31 records the post-assessment
  repair and the remeasurement on the rebased tree.

- D31. Decision (2026-12-19, assessment repair): completeness assessment
  `5-2-3-execplan-2026-12-19-19` on `3ade4f3bf` returned NOT CLEAR on two
  points. First, the generated echo properties drew each contributor from a
  disjoint alphabet, so they never required choosing between two contributors
  with the same next character; a greedy implementation could pass them and
  still reject the valid interleaving `acab` of `("ab", "ac")`, and the
  generated mutation checks always changed the expected total length instead of
  modelling the same-length duplicate-and-omit case. The echo-witness module
  now adds shared-alphabet contributors with a common leading character, a
  shared-alphabet valid-shuffle property, the fixed `acab` case, an oracle
  property drawing shared-alphabet contributors, and a generated same-length
  duplicate-and-omit property; the disjoint-alphabet valid-shuffle and mutation
  properties remain. Second, acceptance evidence for the rebased tree was
  incomplete: the earlier 239-item run was on `9f087cc57` before the rebase,
  took 114.39 s at load average 74-92, and the full local gate predated both
  D30 and the rebase. On the repaired tree the pinned eight-module suite passed
  242 items in 10.74 s at load average 12.86-15.31 (inside the 60-second
  threshold), and the full local `make test` was rerun on this tree as one
  command and exited 0: Python 9,022 passed, 360 skipped, 0 failed and 0 errors
  over 43 sessions (6 warnings; the 27-test rise over the 8,995 pre-rebase run
  is 24 tests brought in by the rebase and the 3 new echo tests), Nextest 312
  of 312 with 40 skipped, and every doctest crate passed. Budget figures now
  read code 8,927 net lines over 46 files, unit tests 1,829 over 13 modules,
  8,913 added Python lines (1,524 blank, 220 comments, 2,521 docstring, 4,648
  executable), and 52 non-ExecPlan files.

- D32. Decision (2026-12-19, CodeRabbit review repair): four findings from the
  resumed review on `c6141ca34` are repaired without production changes. (1)
  `_same_length_distinct_pair` could draw two distinct equal-length
  contributors whose duplicated sink is still a valid interleaving (for example
  `("abc", "cab")` with sink `"abcabc"`), so the property could fail a correct
  implementation; the generator now draws disjoint alphabets and the property
  asserts the sink is outside `_all_interleavings` before requiring rejection.
  (2) `_emit_one_line` now annotates `observation` as `_StageObservation` and
  drops the `ty` suppression. (3) the hoist-guard tests take a pytest
  `captured` fixture instead of sharing a module-level list. (4) C9 and the
  `concurrent_script` docstring now state the 10-second peer deadline as a
  failure condition: a peer that starts within the window lets the child
  proceed, and a later peer makes the child exit before output so the cell
  fails rather than passing silently. The eight event-parity modules still
  collect 242 items; the pinned rerun on the repaired tree passed all 242 in
  52.20 s at load average 57.92-63.29 (inside the 60-second threshold). Budget
  figures now read code 8,943 net lines over 46 files, unit tests 1,843 over 13
  modules, 8,929 added Python lines (1,524 blank, 220 comments, 2,524
  docstring, 4,661 executable), and 52 non-ExecPlan files.

- D33. Decision (2026-12-19, CodeRabbit review follow-up): the confirmation
  reply on the peer-deadline thread (r4988178187) noted that the D32 wording
  still did not match the loop: C9 forbade real-time thresholds without stating
  this cell's exception, `concurrent_script` sets its deadline after writing
  the witness rather than at process start, and the loop checks for the peer
  before the deadline so a witness observed after ten seconds can still let the
  child proceed. C9 now declares the bounded child-side peer wait as its one
  explicit exception and both C9 and the `concurrent_script` docstring describe
  the loop exactly: write the witness, set a deadline 10 seconds later, loop
  while the peer's witness file is absent, exit with an error once the deadline
  passes, and sleep briefly between checks; the existence check precedes the
  deadline check, and no test asserts on the interval. The pinned rerun on the
  D33 tree passed 242 items in 12.65 s at load average 50.56-52.68. The full
  local `make test` passed at `8bbe4fdc2` as one command: Python 9,022 passed,
  360 skipped, 0 failed and 0 errors over 43 sessions (6 warnings); Nextest 312
  of 312 with 40 skipped; every doctest crate passed; exit 0. D33 changes only
  the `concurrent_script` docstring in `workload.py` and this plan relative to
  `8bbe4fdc2`, so the executable code is unchanged. Budget figures now read
  code 8,946 net lines over 46 files, harness 6,700, unit tests 1,843 over 13
  modules, 8,932 added Python lines (1,524 blank, 220 comments, 2,527
  docstring, 4,661 executable), and 52 non-ExecPlan files.

## Outcomes & retrospective

Complete, within the size limits amended by the repository owner (D25).
Criteria 1-6 hold as stated below. Criterion 6's `Run time` half holds on the
measurement the trigger specifies — 12.21 s for 233 items pinned to two
processors, with the heavier-contention figures recorded beside it and their
load (D20); on `dcbfaea95` the eight modules are 236 items and take 11.11 s
pinned at load average 9.43-11.20 (slowest 0.61 s), or 12.48 s at load average
about 20 (slowest 0.70 s), the 239 items on `9f087cc57` took 114.39 s pinned at
load average 74-92 (D30), and the repaired rebased head's 242 items took 10.74
s pinned at load average 12.86-15.31 (D31, back inside the 60-second
threshold), and after D32 the pinned rerun passed 242 items in 52.20 s at load
average 57.92-63.29 — and its `make test` half passed in full at `81b9a422b`,
the head that carries the sequence comparison: **5,846 passed, 307 skipped, 2
warnings, zero failures** for the Python suite, 312 of 312 nextest tests, and
every doctest, at load average 5.99, exiting 0. Earlier runs on the same code
had failed deadline-sensitive concurrency tests at load average 40 and 128.75;
those are recorded here because they show why the green run needed a quiet
host, not because they implicated the change.

The `Tolerances` size ceilings were exceeded under the original 2,400 net code
lines and 26 non-ExecPlan files, escalated, and raised by the repository owner
to 10,000 lines and 60 files on 2026-12-18 (D25). Measured at the rebased head
(merge base `f6056beb1`) the change is 8,946 net code lines over 46 code files
and 52 non-ExecPlan files, inside both amended limits. Documentation (188 of
220), snapshots (8 of 80) and configuration (0 of 20) are within their
unchanged limits. Of the 8,932 added Python lines, 4,661 are executable and the
rest is the NumPy docstrings that `interrogate --fail-under 100` forces and the
splitting that the 400-line module cap forces. No section was cut and no check
dropped to fit. The budget account — where the lines went and what was done to
keep duplication, reinvention and unnecessary code down — is in the table and
paragraphs below.

1. `make test`'s Python suite runs the matrix module, which collects 118 items
   (the 112 specification items and six guard items: four guards and two
   parametrizations of the awaitable-dispatch guard), plus the seeded-fault,
   property, echo-witness, split-label, start-swap, and checker-hardening
   modules — 242 items together across the eight event-parity modules on the
   current head (239 before the D31 tests; 236 before D30), all of which pass
   as one focused run. The whole suite passes as well; see criterion 6 for the
   run and its load.
2. Editing `_LineEventEmitter.emit_line` to pass `env=None` now fails three
   focused tests naming `env`; before this work nothing failed. The same holds
   for `cwd`, `env_mode`, `resolved_path`, and `capture_mode` (EP-M1).
3. The emitter is replaced with `None` for the callback-on cells only, and only
   those cells fail (`no_emission_with_callback`).
4. The final drain is replaced with a no-op, and every non-silent cell with an
   `awaitable` or `mixed` hook fails on the lost records.
5. The historical driver reports zero violations on all four trees on Python
   3.12 and 3.14, with matching examined counts within each pair, and rejects
   the five emitter-field faults on `71aaf3ebe` and `c0e871fc5` (EP-M3).
6. `make test` passes, and the `Run time` trigger is met on
   the measurement it names. The suite is eight event-parity modules, not four:
   the matrix, the seeded faults, the properties, the echo witness, the split
   labels, the start-swap control, the checker-hardening controls, and the
   behaviour module, 242 items on the current head (239 at `9f087cc57`; 236 at
   `dcbfaea95`; 233 at the 2026-12-15 run). Pinned to two processors the 236
   items took 11.11 s at load average 9.43-11.20 on 2026-12-19 (12.48 s at load
   average about 20; the 233-item run took 12.21 s at load average 10.76 on
   2026-12-15) — inside the plan's 60-second budget — and the slowest single
   item was 0.61 s (0.70 s at load about 20; 0.82 s on 2026-12-15), well inside
   the ten-second trigger. The 239-item run on `9f087cc57` took 114.39 s at
   load average 74-92; recorded with its load (D20) as host contention — the
   three added property tests took 3.30 s alone in the focused module — not a
   change-size effect. The repaired rebased tree's 242 items took 10.74 s
   pinned at load average 12.86-15.31 (D31), back inside the 60-second
   threshold. On the repaired rebased tree the whole local `make test` was run
   as one command and exited 0: **9,022 passed, 360 skipped, 6 warnings, zero
   failures** for the Python suite, 312 of 312 nextest tests, and every
   doctest. An earlier run at load average 132 took about 112 s, but that was
   the then-current four modules and 165 items, not this set; it is recorded
   with its load (D20) as an observation about the host rather than as a breach
   of the trigger, because a bare interpreter spawn alone cost about 470 ms
   there against about 30 ms idle and only about 10 seconds of the elapsed time
   was user CPU. The suite spawns a real child per cell, so its wall time
   tracks spawn cost, not the size of the change. Hosted CI ran the same commit
   (`8846fd550`, whose tree is byte-identical to the one that local run used)
   and passed every Python test job.

   The whole-suite `make test` gate passed in full at `6a8194841` on 2026-12-15
   at load average 16.96, exiting 0: 5,844 passed, 307 skipped and 2 warnings
   for the Python suite; 312 of 312 nextest tests; every doctest.

   That run predates the T4 start-readings fix and its negative control, so it
   is not a run of the code the fix touched. `make test` was therefore run
   again at `81b9a422b`, whose tree contains the fix and the swap control, and
   passed: **5,846 passed, 307 skipped, 2 warnings, zero failures, exiting 0**
   at load average 5.99. The `6a8194841` figure stands as the run it was; the
   later run is the one that covers the sequence comparison.

   On the repaired tree (the D28 split and documentation corrections) the whole
   local `make test` was run again as one command and exited 0: the Python
   suite reported **8,995 passed, 360 skipped, 0 failed and 0 errors** across
   43 sessions, with 6 warnings; the Nextest run passed **312 of 312** with 40
   skipped; and every doctest crate passed. An earlier background invocation on
   `dcbfaea95` had hit its tool time limit during a final doctest crate after
   its Python and Nextest phases had passed, and a separate `make test-rust`
   then exited 0; the single-command run on the repaired tree supersedes that
   evidence and reconciles this plan with it. Hosted CI run 50432348892 on
   `c25106cba` passed all 18 checks.

   On the repaired rebased tree (D31's shared-alphabet echo tests and the
   documentation update) the whole local `make test` was run as one command and
   exited 0: the Python suite reported **9,022 passed, 360 skipped, 0 failed
   and 0 errors** across 43 sessions, with 6 warnings; the Nextest run passed
   **312 of 312** with 40 skipped; and every doctest crate passed. The 27-test
   rise over the 8,995 pre-rebase run is 24 tests brought in by the rebase and
   the 3 new echo tests.

   Earlier runs of the same code were not green, and the difference was the
   host. At load average 128.75 the suite ran 5,836 passed and 8 failed; at
   about 40 it ran 5,843 passed and 1 failed, the failure a test that gives
   itself a 0.5 s grace and passes three times out of three in isolation. None
   of those failures was in an event-parity module; all were deadline-sensitive
   concurrency tests, and isolating them passed 55 of 56 at load 84-112. On
   hosted CI every `Typecheck and test (Python …)` job has passed on every head
   that reached one — 3.13, 3.14 and 3.15, the three interpreters CI runs — so
   no hosted run has ever seen one of these fail. The CI runs that did not go
   fully green failed on `lint-test` or `coverage`, never on a Python test job:
   `lint-test` from a mdtablefix reflow, and `coverage` from the
   whole-repository scan's 30-second timeout, both fixed.

What changed from the plan:

- **Module split.** The harness became fifteen modules under
  `tests/helpers/event_parity/`, not the four the plan sketched (it is 30
  files, 29 non-`__init__` modules, after the review repairs, which split the
  rest; `property_checks.py` and `fault_tables.py` are among the last). The
  repository caps every `tests/helpers/` module at 400 lines, and the
  specification, the runner, and the faults each outgrew that. The split is by
  job: matrix, workload, runner (with hooks, support, dispatch, types), spec,
  checks, rules (with field, time, and mode rules and the echo, iterator, and
  byte-capture witnesses), and faults (with hook, callback, emitter, and
  support parts). Each module's docstring names its job, and
  `docs/repository-layout.md` lists them.
- **The `start`-count and lifecycle rules were added to `lines`.** The plan put
  a per-stage "exactly one plan/start/exit/settled" check inside `lines`; that
  is where it lives, and it is what makes a skipped drain visible without a
  separate count rule.
- **A separate wall and monotonic clock.** The plan described one injected
  clock. Two, distinguished by base, are needed for the `clock_other` fault to
  be named as "a reading of the monotonic clock".
- **The oracle found a drain boundary.** Hypothesis showed that a trailing
  empty string with no terminator is not a line the drain emits; the property
  oracle now states that rule, and the matrix already agreed with it.
- **No user-visible change.** The users' guide is unchanged: no behaviour or
  interface changed, and a sentence claiming payloads do not depend on mode
  would be false, because `tags` records the mode. This is recorded here rather
  than added there.
- **Roadmap item 5.2.3 is ticked** with an outcome line naming the harness and
  the historical result.
- **The `Tolerances` size ceilings were raised by the repository owner.** The
  plan set code at ≤ 2,400 net lines, documentation at ≤ 220 net lines, and ≤
  26 non-ExecPlan files. The change exceeded the code and file ceilings; the
  overrun was escalated rather than waived, and on 2026-12-18 the owner
  authorized raising the ceilings to 10,000 net code lines and 60 non-ExecPlan
  files (D25). Measured against the merge base of this head with `origin/main`
  (`f6056beb1`, after the 2026-12-19 rebase from `9a3cf2b0e`), the change is
  within the amended limits. The figure is a point-in-time measurement: it
  moves whenever a further repair lands, so the number below is the one this
  head was measured at rather than a constant. Reproduce it with:

  ```bash
  BASE=$(git merge-base HEAD origin/main)
  git diff --numstat "$BASE" HEAD |
    awk -F'\t' '$3 ~ /\.(py|feature)$/ && $3 !~ /^docs\// { a += $1; d += $2; n++ }
               END { print n " files, " a - d " net lines" }'
  ```

  `git diff --numstat "$BASE" HEAD -- . ':!docs/execplans' | wc -l` gives the
  non-ExecPlan file count.

  | Category                             | Limit              | Measured                | Verdict |
  | ------------------------------------ | ------------------ | ----------------------- | ------- |
  | Code (`*.py`, `*.feature`)           | 10,000 (was 2,400) | 8,946 net over 46 files | within  |
  | Documentation (`*.md`, no ExecPlans) | 220                | 188 net over 5 files    | within  |
  | Snapshots (`*.ambr`)                 | 80                 | 8 net over 1 file       | within  |
  | Configuration                        | 20                 | 0                       | within  |
  | Non-ExecPlan files                   | 60 (was 26)        | 52                      | within  |

  **How the budget was spent.** No production code changed: the diff is tests
  and documentation. Of the 8,946 net code lines, 6,700 are the 30 harness
  modules under `tests/helpers/event_parity/`, 1,843 are 13 unit-test modules
  (1,866 added less 23 deleted), 366 are the two behaviour modules, and 37 are
  the feature file. Of the 8,932 added Python lines, 1,524 are blank, 220
  comments, 2,527 docstring and 4,661 executable. The cell count is still
  exactly the plan's 96 plus the 16 D12 items, so nothing was added to the
  matrix; what grew is what the checks see. Six review rounds demanded checks
  that had been missing — T4/T5 and then T6, the iterator and overlap
  witnesses, the raw-byte comparison, exact fault counts instead of "at least
  once", the pinned backend, and their negative controls — and each had to be
  proved to bite against a real fault. The rest is documentation and structure
  the repository requires: every function needs a NumPy docstring
  (`interrogate --fail-under 100`), and `tests/helpers/` is capped at 400 lines
  per module, so the specification alone splits across `spec.py`, `checks.py`,
  `rules.py`, `field_rules.py` and `mode_rules.py`. The initial estimate of
  1,910 lines (plus 25%) under-predicted the review-driven checks and the
  structural overhead by roughly a factor of four. No section was cut to fit,
  no rule was weakened, and no fault was dropped.

  **What was done to limit duplication and unnecessary code.** The blocking
  nose duplication gate runs in `make lint` and passes, with no
  `duplication-allow` exception added. The 43 `_install_*` methods route
  through seven shared mechanisms — `_install_emitter_field` (used by the nine
  field faults), `_install_emitter_transform`, `_install_emitter_factory`,
  `_install_rewrite`, `_install_iterator_sink_fault`,
  `_install_conditional_silence` and `_install_stamp_buffer` — rather than each
  duplicating a patch. All installers share one `_FaultInstall` and one
  `_patch`/rollback path across the `_HookFaults`, `_CallbackFaults` and
  `_EmitterFaults` mixins, with no dispatch table. `faults_support.py` holds
  the shared `FaultCounter`, import-site lookup, event wrapper and mode-tag
  helpers. Rules feed one `Rule`/`Report`/`render` machinery rather than
  bespoke assertions. Guarded field sets are derived from
  `dataclasses.fields(_LineEventEmitter)` and `ExecEvent`, so no hand-kept list
  can drift, and events are built with `dataclasses.replace`. New code reuses
  existing support modules (`test_line_event_emission_support`,
  `_stream_drain_support`) and production internals rather than copying them.
  `_readings_outside`/`_expected_starts` were extracted to clear a CodeScene
  complexity finding, and the sorted-multiset comparison became a
  `collections.Counter`. Six line-cap splits (`backend_pin.py`,
  `callback_faults.py`, `emitter_faults.py`, `stamp_buffer.py`,
  `test_line_event_emission_metadata_props.py`,
  `test_line_event_emission_hoist_guards.py`) were forced by the 400-line rule
  and add a little import and docstring overhead rather than reducing lines.
  Before implementation, planning reductions had already merged matrix modules
  and dropped the workload-generation module, hand-maintained field lists, the
  backend slice and the committed trace (D2). There was no later pruning pass
  over the harness; "unnecessary" was judged case by case in review, for
  example replacing the vacuous partial-hoist control and the sorted-multiset
  comparison.

The strongest red evidence remains EP-M1's: five hoisted fields were compared
only as `None == None`, so a production change that emptied any of them passed
the whole suite. That is now impossible, and the historical runs show the two
optimizations changed nothing observable for the fields the item names.

### Review repair (2026-12-14)

Seven completeness gaps raised in review are closed. The cell count is
unchanged at 96 cells plus 16 D12 items, and the within-pair identity semantics
are unchanged; what changed is what the checks see, not which cells exist.

| Gap | What was wrong                                                                                        | What closed it                                                                                                                                |
| --- | ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| G1  | the awaitable hook returned a native coroutine, so the general `isawaitable` branch was never reached | `_ParkedAwaitable`, and `CellRun.dispatch` records each result's shape; a matrix test asserts `is_awaitable and not is_coroutine`             |
| G2  | TIME checked only carried timestamps                                                                  | `time_rules.py` T4 (unused readings equal `started_at`) and T5 (`LineEvent.at`), `run_bytes_sync`'s result retained, T4 and T5 faults         |
| G3  | attribution read the stage tag under test; pipeline tags were copied from the event                   | attribution by line text and argv only, literal pipeline tags, literal `env_mode`                                                             |
| G4  | byte results and `lines()` deliveries discarded; `saw_peer` unchecked                                 | both retained, exact capture/echo/callback/iterator witnesses, overlap witness, `echo_dropped` MODE fault                                     |
| G5  | property drew `capture` and ignored it; one fixed hook; no labels                                     | `property_inputs.py` and `property_support.py`; capture, hook sequences, an awaitable callback, six labels and `find` reachability; 249 lines |
| G6  | missing faults, no MODE fault, no counts, no snapshot                                                 | `project`, `env_mode`, `capture_mode`, `extra_clock_read`, `line_at_decreasing`, `echo_dropped`; per-cell counts; syrupy `render` snapshot    |
| G7  | full-product guard consulted the builder; temp dirs leaked                                            | the eight modes stated independently; `cleanup_workdir` in each `finally` and an `atexit` sweep for the historical driver                     |

The repair split three modules that the new work pushed past the 400-line cap
(`spec.py` → `expectation.py`, `rules.py` → `time_rules.py`, and the property
module → `property_inputs.py` and `property_support.py`), and moved the fault
tables to `fault_rows.py`. `docs/repository-layout.md` lists them.

Two predictions differed from Table 3 and are recorded in D14. One production
inconsistency was found and is recorded, not changed: a `lines()` run reports
`started_at` `0.0` while every other path reports the spawn instant (D13).

Later rounds closed further findings, and the ones that changed what the plan
_claims_ rather than what the code does are worth naming here, because a reader
returning to this document needs them more than the code changes:

- The second round added the checks the first had left implicit: T6 tying each
  emission to its own clock reading, the iterator and raw-byte witnesses, exact
  fault counts, and the pinned backend (D16–D18).
- The third round corrected four verified defects: an echo witness that
  accepted a duplicate contributor and an omission, a timestamp claim stated
  more strongly than T6 establishes (D19), a split classifier comparing an
  `int` with a newline byte, and two faults asserting "at least once".
- Later rounds corrected this document's own account of its evidence. The three
  historical passes are now distinguished, with the commit each checker stood
  at and what each could see, including that the first pass had no literal row
  for `env_mode` and read the stage tags from the event it was judging. The
  run-time tolerance now has a decision (D20) and the size overrun a measured
  table. Criterion 6 records both halves: the `Run time` measurement, and the
  full `make test` run that passed once the host quietened, with the earlier
  red runs kept and attributed to load rather than to the change.
- One later finding was a defect in a _check_, not in this document: T4
  compared the unspent readings with the results' `started_at` after sorting
  both, which accepted two stages exchanging their start timestamps. The
  comparison is now by position, and a negative control drives a real pipeline
  and proves the swap is rejected (D21).

None of those rounds changed production code under `cuprum/` outside
`cuprum/unittests/`, and none changed the cell count of 96 plus 16.

## Context and orientation

Facts in this section were read at `c966dbf14` (`main`, 2026-11-25) and
re-checked at `70e9535ad` (`main`, 2026-12-12) after the rebase; `main` then
advanced to `215e4bfd9` with no production change under `cuprum/`; every seam,
helper, and fixture this plan names still exists there. Relocate a symbol with
`git grep -n "def <name>\|class <name>" -- cuprum tests`.

### How a line event is made

`SafeCmd.run_sync` and `Pipeline.run_sync` create one `_StageObservation`
(`cuprum/_pipeline_types.py`) per child: `cuprum/_command_internals.py` for a
command and `cuprum/_pipeline_observation.py` for each pipeline stage. Both bind
`wall_clock=time.time` and `monotonic_clock=time.perf_counter` from their own
module-level `time` name, so a test replaces that name to inject a clock. A
pipeline emits `plan` for every stage first. All stages share one
`pending_tasks` list; each has its own `exec_id`.

After spawn, `_compose_observation_line_callback` (`cuprum/_line_callbacks.py`)
builds one callback per observed stream. Commands reach it through
`_create_stream_callback` (`cuprum/_subprocess_streams.py`); pipelines through
`_create_stage_capture_tasks` (`cuprum/_pipeline_stage_streams.py`), which
composes a stderr callback for every stage and a stdout callback only for the
last, and starts a consumer only when that stream is consumed. Two names are
resolved as module globals when a callback is composed, and are the seams the
seeded faults replace: `_line_event_emitter`, the factory that returns a
`_LineEventEmitter` or `None` with no observe hook, and
`_compose_line_callbacks`, which returns the per-line closure. The order "hook,
then `on_line`" is decided inside that closure.

For each decoded line the callback calls `emitter.emit_line(line)`, then
`on_line`. `emit_line` reads the wall clock once, builds one `ExecEvent`, and
passes it to `_StageObservation._emit_event`, which calls `_emit_exec_event`
and retains any scheduled tasks. `_emit_observe_hook` ignores a `None` result,
schedules a native coroutine, and asks `inspect.isawaitable` only about other
shapes. `run_sync` awaits every retained task before it returns. Above 256
unfinished tasks line emission waits; every cell here stays far below that.

Non-line events (`plan`, `start`, `exit`, `settled`) go through
`_StageObservation.emit`, which takes an `_EventDetails`. Before 5.2.1 line
events took the same route:

```python
observation.emit(context.stream, _event_details(pid=context.pid, line=line))
```

A stream is piped and read only when something consumes it: capture, echo, idle
reporting, or `on_line`. Observe hooks alone do not cause a stream to be read.
The Rust extension never consumes a line-observed stream;
`CUPRUM_STREAM_BACKEND` affects only the pump between pipeline stages.

### What the events mean

`docs/cuprum-design.md` §8.1.3 and the users' guide section "Structured
execution events" define the contract: `program` is the catalogued programme;
`argv` starts with the programme; `cwd` and `env` are the execution's own;
`pid` is `None` on `plan` and the child's pid afterwards; `line` has its
terminator removed and a final unterminated line is still emitted; `timestamp`
is wall-clock seconds read when the event is emitted, one fresh reading per
event; order is guaranteed within a stream and not across streams.

### What already exists

| Existing evidence                                                       | What it covers                                                            | What it leaves open                                         |
| ----------------------------------------------------------------------- | ------------------------------------------------------------------------- | ----------------------------------------------------------- |
| `cuprum/unittests/test_line_event_emission_parity.py`, `..._properties` | line event equals generic `emit`, in process, stand-in command            | five invariant fields are `None`; synchronous recorder only |
| `cuprum/unittests/test_line_event_emission_hook_contract.py`            | async scheduling and failure retention on the composed callback           | no child process, no output modes                           |
| `cuprum/unittests/test_observe_hook_dispatch*.py` and `_observe_hook_*` | the dispatcher against a specification, about 20 hook shapes, log records | fixed event; no payload, mode, or stream                    |
| `tests/behaviour/test_structured_events.py`                             | real child and pipeline, payload metadata, snapshot of lifecycle          | synchronous hook; `cwd` and `env` absent on line events     |
| `tests/behaviour/test_observe_hook_dispatch_behaviour.py`               | six hook shapes, real child, stdout line order                            | default output options only                                 |
| `cuprum/unittests/test_line_observe_*.py`                               | retention bound, capture on and off, async hooks                          | no payload equality; echo never on                          |
| `cuprum/unittests/test_observe.py`                                      | `cwd` and `env` on `start`; async × output options with `-c pass`         | no line events in that matrix                               |

_Table 1: Existing event evidence and the gap this plan closes._

Not covered end to end today: a non-`None` `env` on any line event, and `cwd`
only by one executable-binding test; echo with an async hook; payloads under an
async hook on a pipeline; synchronous and asynchronous hooks registered
together in a real run; wall-clock readings beyond `timestamp >= 0.0`; and any
comparison with the code before 5.2.1. "Not covered" means reconnaissance and
the mutant runs found none.

### Frameworks and gates

pytest, pytest-bdd (9.0.1 or later), pytest-timeout (30 s per test), Hypothesis
(profile `cuprum-test-suite`, no deadline), and syrupy are already development
dependencies. `cuprum/unittests/` ships in no wheel. Nose and Skylos scan only
`cuprum/` outside `unittests/`. Ruff (complexity 8, four arguments, ten
locals), classic Pylint, df12-python-lints, interrogate (100% docstrings),
ambrleaks, and `ty` cover the new files, and CodeScene reviews test files in
pull requests. Feature files live in `tests/features/`; behaviour modules bind
scenarios with `@scenario`. There is no rule requiring a changelog entry for a
test-only change, and recent test-only changes added none.

### Documentation and skills to read

- `docs/cuprum-design.md` §8.1.3 (the event contract); `docs/users-guide.md`
  "Structured execution events" and "Awaitable hooks and line backpressure".
- `docs/developers-guide.md`: "Choosing a test shape per observe hook",
  "Verifying dispatch against a specification oracle", and "The per-stream
  line-event emitter".
- `docs/tee-hotpath-profiling-baseline-2026-06-12.md` §5 (Table 4),
  `docs/tee-hotpath-line-event-emission-5-2-1.md`, and
  `docs/tee-hotpath-observe-hook-dispatch-5-2-2.md`.
- `docs/adrs/adr-0002-additional-rust-components.md` and
  `docs/adrs/adr-0008-rust-pump-observation-channel.md`: why line events and
  the Rust pump's own events are separate channels.
- `.rules/python-00.md`, `.rules/python-typing.md`,
  `.rules/python-context-managers.md`; `docs/documentation-style-guide.md`.
- Skills: `execplans`, `sdlc-implementation`, `python-router`, then
  `python-testing` and `hypothesis`; `codegraph-mcp` for navigation;
  `scrutineer` for gates; `commit-message`, `pr-creation`, `pr-babysitting`.
  `rust-router` is not needed unless C2 is revisited.

### Budget survey

Comparable work, from the diffs of `71aaf3ebe` and `c0e871fc5`: 5.2.1 added
1,723 lines of Python under `cuprum/unittests/` for line emission and changed
about 1,000 lines of behaviour tests; 5.2.2 added 1,439 lines of harness, 692
of tests, and 277 of behaviour tests. Neither plan budgeted test size. The
limits they did revise were unrelated to size: 5.2.1's construction-share
threshold moved twice, and 5.2.2 raised its capture attempts from three to six.
Both hit the 400-line module cap and split modules late, so this plan starts
with small modules.

Estimate: shared helpers 800 lines; unit tests and their support 850, including
the D12 items; behaviour test and feature 260; total about 1,910, plus 25% for
docstrings, splits, and the D12 workloads. Review asked for a smaller suite
than the first draft's 2,800; merging the matrix modules, dropping the
generation module, the field lists, the backend slice, and (D2) the committed
trace and its capture tool produced this figure. Data: one small snapshot.
Documentation: developers' guide 75, design 30, repository layout 25, roadmap
12, plus contingency.

## Conformance basis

There is no Terms of Reference. Upstream artefacts, all unchanged between
`c966dbf14` and `70e9535ad` in the parts cited:

- `docs/roadmap.md` item 5.2.3, with its prerequisites 5.2.1 and 5.2.2, both
  marked done.
- `docs/cuprum-design.md` §8.1.3.
- `docs/execplans/5-2-2-remove-the-per-hook-inspect-isawaitable-call.md`: D4,
  which rejects a frozen dispatcher copy because it "rots and duplicates item
  5.2.3's parity suite" and asks this plan to name V1 as the property it
  extends; and "Related prior work", which assigns the hook-type and
  stream-mode matrix to this item.
- `AGENTS.md` testing rules.

Requirements:

- `REQ-MATRIX`: sync and async hooks crossed with capture, echo, and
  line-callback modes, every combination.
- `REQ-EQUIV`: programme, argv, cwd, env, pid, line, and timestamp semantics are
  equivalent before and after each optimization in each combination, judged for
  each optimization separately.
- `REQ-SPEC`: the payload contract in the design document holds in each.
- `REQ-LIVE`: each check demonstrably fails on a broken implementation.

Gaps: `GAP-NONE` (five fields compared only as `None` in process), `GAP-MODE`
(no payload check across modes), `GAP-HIST` (no evidence from before 5.2.1),
`GAP-TIME` (no wall-clock semantics check on a real run), `GAP-WAIT` (no check
across modes that a run waits for its hooks).

```plaintext
REQ-LIVE, GAP-NONE            -> EP-M1 -> TestEveryHoistedFieldIsPopulated
REQ-MATRIX, REQ-SPEC,
GAP-MODE, GAP-TIME, GAP-WAIT  -> EP-M2 -> test_event_parity_matrix.py
REQ-LIVE                      -> EP-M2 -> test_event_parity_seeded_faults.py
REQ-EQUIV, GAP-HIST           -> EP-M3 -> historical runs, recorded in this plan
REQ-SPEC                      -> EP-M4 -> test_event_parity_properties.py
REQ-MATRIX, REQ-SPEC          -> EP-M5 -> tests/features/event_parity.feature
roadmap closure               -> EP-M6 -> docs/roadmap.md 5.2.3 ticked
```

## Verification plan

### Abstract model

A _cell_ is (subject, hook kind, capture, echo, callback). Running a cell
yields a _run_: for each hook, the event objects it recorded in order; a
journal of synchronous hook and callback calls; the injected clock's readings;
the callback deliveries; the result; the text each sink received; and one
witness file per stage. Let _L(stage, stream)_ be the literal lines the
workload writes there; every line text occurs in exactly one (stage, stream). A
cell is _silent_ when capture, echo, and callback are all off. A _tree_ is one
source revision of `cuprum`; the specification is a function of the run and of
the event fields the tree declares, so the same checker judges every tree.

### Invariants and lemmas

Each invariant is one `Rule` in the checker. `applies(rule, cell)` states where
it has content, and the matrix test requires that rule to have examined at
least one item exactly there.

- `INV-COVER`: the parametrized cells equal the full product, with unique
  identifiers. (REQ-MATRIX)
- `INV-FIELD` (all non-silent cells): every `ExecEvent` field of a line event
  except `phase`, `line`, and `timestamp` equals that field of the same stage's
  `start` event. (REQ-SPEC)
- `INV-LITERAL` (all cells): the fields listed in D5 equal the workload's
  literals on every event that carries them; `pid` is `None` on `plan` and the
  witness pid elsewhere; the witness proves the child really ran in `cwd` with
  `env`. (REQ-SPEC)
- `INV-LINES` (all cells): for each hook, the lines recorded for (stage, stream)
  equal _L_, in order, once each, or are none in a silent cell; and each stage
  has exactly one `plan`, `start`, `exit`, and `settled`. Because the awaitable
  hook parks past `exit`, this is also the waiting check (`GAP-WAIT`).
  (REQ-SPEC)
- `INV-TIME` (all cells): each distinct event's timestamp is a distinct reading
  of the run's wall clock; the readings no event carries number exactly one per
  stage and equal the result's `started_at` values, except for a `lines()` run,
  which takes no spawn-time wall-clock reading, publishes `started_at` `0.0`,
  and is checked only for stray readings (D13); and timestamps strictly
  increase within each (stage, stream). (REQ-SPEC)
- `INV-HOOK` (`mixed` cells): both hooks record the same event _objects_ for
  each (stage, phase), in the same order. (REQ-SPEC)
- `INV-ORDER` (`sync` and `mixed` cells with a callback): in the journal, each
  line's synchronous hook call immediately precedes its callback call. Both
  calls happen in one uninterrupted step, so stream interleaving cannot
  separate them. (REQ-SPEC)
- `INV-MODE` (all cells): the mode witness of R5. (REQ-MATRIX)
- `INV-EQUIV`: for each optimization, both trees of its pair satisfy every rule
  above in every cell that exists on both. Because those rules fix the named
  fields to literals or determined relations, the two trees then emit equal
  values for them. (REQ-EQUIV)
- `INV-GEN`: for generated lines, chunk boundaries, hook sequences, callback
  shapes, and metadata, the composed callback driven through `_consume_stream`
  yields, per hook, exactly the events a literal constructor builds from the
  drawn inputs. This extends V1, whose event is fixed. (REQ-SPEC)
- `L-DETERMINED`: every named field is determined by the cell and the run's
  witnesses, so "both satisfy the rules" implies "both emit the same value".
  `program`, `argv`, `cwd`, `env`, and `line` are literals; `pid` is the
  witness pid; `timestamp` is pinned by `INV-TIME` to the position of its event
  in the injected clock's sequence of reads.

### Observable semantics under test

Each clause below is checked in every cell where it can apply, through the
events the hooks receive, the callback's `LineEvent`s, the result, and the
witness files. The only private seam is the wall clock, replaced through each
observation module's `time` name so readings are distinct and countable; the
behavioural feature (EP-M5) observes the same semantics with the real clock.

| Clause | Semantics                                                                                                                                                                                                          | Rule    |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| P1     | `plan` carries `pid=None`.                                                                                                                                                                                         | LITERAL |
| P2     | `start`, every line event, `exit`, and `settled` carry the stage's own child pid, equal to the pid its witness file records.                                                                                       | LITERAL |
| P3     | In a pipeline no event carries another stage's pid or the parent's; silent cells are checked through the witness, not through output.                                                                              | LITERAL |
| L1     | Terminators are removed: `\n` and `\r\n` both end a line and neither survives.                                                                                                                                     | LINES   |
| L2     | An empty line arrives as `""`.                                                                                                                                                                                     | LINES   |
| L3     | A final unterminated line is still emitted.                                                                                                                                                                        | LINES   |
| L4     | UTF-8 text is decoded; in byte mode (D12) an undecodable byte arrives as U+FFFD.                                                                                                                                   | LINES   |
| L5     | Lines of one (stage, stream) arrive in write order, exactly once; nothing is assumed across streams.                                                                                                               | LINES   |
| L6     | A pipeline's interior stdout produces no line event; a silent cell produces none at all; a `lines()` cell is never silent.                                                                                         | LINES   |
| L7     | With a synchronous hook and a callback, each line reaches the hook, then the callback, with the same text.                                                                                                         | ORDER   |
| T1     | Every `timestamp` is a reading of the wall clock, not of the monotonic clock.                                                                                                                                      | TIME    |
| T2     | Each emission takes one fresh reading: distinct events carry distinct readings, and every hook of one emission sees the same event.                                                                                | TIME    |
| T3     | Readings are taken at emission, so timestamps strictly increase within each (stage, stream).                                                                                                                       | TIME    |
| T4     | The only other wall-clock reads are one per stage, and they equal the result's `started_at` values; a `lines()` run takes no spawn-time wall-clock reading and is checked only for stray readings (D13).           | TIME    |
| T5     | A callback's `LineEvent.at` is non-negative and non-decreasing within each (stage, stream), measured from that stage's own start.                                                                                  | TIME    |
| T6     | The k-th emission carries the k-th post-spawn reading in the order the hook observed emissions; no order between stdout and stderr is fixed, so this is a reading sequence, not the reading of a named line (D19). | TIME    |

_Table 2: Observable pid, line, and timestamp semantics, and the rule that
checks each._

T5 is per stage because a pipeline delivers every stage's stderr to one
callback, each measured from its own start; ordering it per stream fails
correct code (`Surprises & discoveries`).

### Axioms (trusted, not verified here)

- `AXIOM-HISTORY`: `71aaf3ebe` is the squash commit of 5.2.1 and its parent is
  `7b86b904`; `c0e871fc5` is the squash commit of 5.2.2 and its parent is
  `4419c7c6`. Each commit's production diff touches one file. All four facts
  were re-checked on 2026-12-03 and are re-checked by EP-M3's first command.
- `AXIOM-FIFO`: asyncio runs ready callbacks in registration order ("Callbacks
  are called in the order in which they are registered", Python event-loop
  documentation), under the default, non-eager task factory.
- `AXIOM-PIPE`: one pipe delivers one writer's bytes in order.
- `AXIOM-PID`: the interpreter at `sys.executable` runs in the spawned process.
- `AXIOM-START`: neither 5.2.1 nor 5.2.2 changed `_StageObservation.emit`.
  Checked by reading both diffs: 5.2.1 touched only
  `cuprum/_line_callbacks.py`, 5.2.2 only `cuprum/_observability.py`.

### Methods per obligation

Finite obligations use exhaustive parametrization; `INV-GEN` uses Hypothesis.

1. Matrix: `cuprum/unittests/test_event_parity_matrix.py`, one item per cell
   and per D12 item, plus a guard for `INV-COVER`. Each item calls `run_cell`
   once, asserts that `check(run)` reports no violation, and asserts the
   examined counts. Non-vacuity: the examined counts, the mode witness, and the
   faults below.
2. Faults: `cuprum/unittests/test_event_parity_seeded_faults.py`. Each row of
   Table 3 runs on the `pipeline-mixed` cell with capture and echo on and no
   callback, so ORDER does not apply; the last row adds the callback. Each row
   asserts the primary field, the exact rule set, and the number of times the
   fault was applied. The mode-coupled faults run over the 16 `async` cells
   each, and must be rejected in exactly the affected cells and accepted in the
   rest.
3. Report: one syrupy snapshot of `render` over constructed violations, paired
   with semantic assertions on the `Violation` values.
4. Property: `cuprum/unittests/test_event_parity_properties.py`, at least 100
   examples, at most 20 lines by four hooks so the 256-task bound is never
   reached. The oracle builds expected field dictionaries from the drawn inputs
   and never calls `_StageObservation.emit`. `hypothesis.event` labels: hook
   mix, callback shape, a chunk split inside a line, an empty line, a split
   multi-byte character, and no trailing newline; a test uses `hypothesis.find`
   to show each class is reachable. Negative control: the same comparison with
   the `env` fault fails.
5. EP-M1 guard: the fields shared by `_LineEventEmitter` and `ExecEvent`,
   derived with `dataclasses.fields`, must each be non-`None` and distinct in
   the in-process fixtures. Deriving the set means no list to maintain.

| Fault                                              | Seam                                      | Primary field | Expected rules     |
| -------------------------------------------------- | ----------------------------------------- | ------------- | ------------------ |
| `program` replaced                                 | emitter field                             | `program`     | FIELD, LITERAL     |
| `argv` without programme                           | emitter field                             | `argv`        | FIELD, LITERAL     |
| `cwd=None`                                         | emitter field                             | `cwd`         | FIELD, LITERAL     |
| `env=None`                                         | emitter field                             | `env`         | FIELD, LITERAL     |
| `pid` of another process                           | emitter field                             | `pid`         | FIELD, LITERAL     |
| `tags` with `capture` inverted                     | emitter field                             | `tags`        | FIELD, LITERAL     |
| `project`, `env_mode`, `capture_mode` cleared      | emitter field, one fault each             | that field    | FIELD, LITERAL     |
| `exec_id` replaced                                 | emitter field                             | `exec_id`     | FIELD              |
| line altered                                       | `emit_event` wrapper                      | `line`        | LINES, LITERAL     |
| line dropped; duplicated; two lines swapped        | `emit_event` wrapper, one fault each      | `line`        | LINES, TIME        |
| clock read once at preparation; another clock used | emitter `wall_clock`, one fault each      | `timestamp`   | TIME               |
| an extra wall-clock reading taken                  | emitter `wall_clock`                      | `started_at`  | TIME               |
| first event object replayed for every line         | `emit_event` wrapper                      | `line`        | LINES, TIME        |
| `tags` with `capture` inverted on every phase      | both `_base_stage_tags` bindings          | `tags`        | LITERAL            |
| no emission when `on_line` is set                  | `_line_event_emitter`, `async` cells      | `line`        | LINES, FIELD count |
| no emission when capture is off; when echo is on   | `_line_event_emitter`, `async` cells      | `line`        | LINES, FIELD count |
| echoed chunks dropped                              | the `_echo_chunk` binding, by tree        | `echo`        | MODE               |
| awaitable result dropped and closed                | `_observability._emit_observe_hook`       | `line`        | LINES, HOOK, TIME  |
| final drain skipped                                | the `_wait_for_exec_hook_tasks` imports   | `line`        | LINES, HOOK, TIME  |
| callback before hook                               | `_line_callbacks._compose_line_callbacks` | `order`       | ORDER              |
| stage pids swapped in a pipeline                   | emitter field, by stage                   | `pid`         | FIELD, LITERAL     |
| `\r` kept on a CRLF line                           | `emit_event` wrapper                      | `line`        | LINES, LITERAL     |
| stage `start`/`exit` readings swapped              | observation dispatcher, by stage          | `timestamp`   | TIME (T6 only)     |
| `lines()` iterator deliveries dropped              | the queue sink, `lines` cells             | `iterator`    | MODE               |
| `lines()` iterator deliveries reordered            | the queue sink, `lines` cells             | `iterator`    | MODE               |
| byte-capture invalid byte changed                  | the accumulator's render seam             | `capture`     | MODE               |

_Table 3: Seeded faults, the seam each uses, and the predicted rejection._

"FIELD count" means the rule reports zero examined items where `applies` says
it should have some. "The imports" means the three names production calls, in
`cuprum._command_finalization`, `cuprum._pipeline_finalize`, and
`cuprum._line_stream_finalization`; the last exists only on trees that have it.
The "every phase" tag fault is the one the `start` comparison cannot see, which
is why the literals exist. Where a fault wraps a coroutine it must close what
it drops, so no "never awaited" warning masks the result.

The `awaitable_dropped` and final-drain rows each read `LINES, HOOK, TIME` for
the base cell in this table. The exact per-cell rule sets differ by subject and
live in `fault_tables.py`: a skipped drain trips `LINES, HOOK, TIME` on the
two-stage mixed pipeline and `LINES, TIME` on the `lines()` and single-command
pipeline awaitable cells, where no second hook exists to disagree. Every
mode-coupled and drain row also asserts its predicted application count, so a
fault that stopped biting is caught even where it cannot change the verdict
(D17). The skipped drain counts each call to the replacement it installs, so a
run that never reached finalization cannot pass as "the replacement ran zero
times" (D19).

### Formal verification decision

None; see D6. Residual gaps, stated so they are not rediscovered as omissions:
`resolved_path` is `None` in the process-level matrix because the historical
trees have no executable binding (EP-M1 and EP-M4 populate it in process);
per-stream overrides, the stream backend, and the deferred path at 256 tasks
keep their existing tests; `SafeCmd.start_bytes()`, added on `main` after this
plan was drafted (ADR-032), keeps its own; byte mode has no "before" for 5.2.1;
failing hooks are covered by V1 and
`test_line_event_emission_hook_contract.py`; early-closing and broken-pipe
pipelines keep theirs; lines longer than `max_line_chars` keep theirs; Windows
is skipped.

### Suggested BDD features

Behaviour-driven development (BDD) scenarios are proposed in
`tests/features/event_parity.feature`, bound by
`tests/behaviour/test_event_parity_behaviour.py`, and run by `make test`. They
use only the public API: no injected clock and no private seam. They advance
REQ-MATRIX and REQ-SPEC in EP-M5.

```gherkin
Feature: Event parity across hook types and output modes
  Observe hooks receive the same line events whatever shape the hook has and
  whatever else consumes the output.

  Scenario Outline: A hook sees the same line events in every output mode
    Given a command that writes known lines to both streams from a known directory and environment
    And a <hook> observe hook that retains every event
    When the command runs with <mode>
    Then the hook retains each stream's lines in print order
    And every line event names the command, its directory, its environment, and its process
    And every line event carries a wall-clock timestamp in seconds since the epoch

    Examples:
      | hook         | mode                             |
      | synchronous  | capture only                     |
      | synchronous  | echo only                        |
      | synchronous  | a line callback only             |
      | synchronous  | capture, echo, and line callback |
      | asynchronous | capture only                     |
      | asynchronous | echo only                        |
      | asynchronous | a line callback only             |
      | asynchronous | capture, echo, and line callback |

  Scenario: A run that reads no output reports its lifecycle and no lines
    Given a command that writes known lines to both streams from a known directory and environment
    And an asynchronous observe hook that retains every event
    When the command runs with no capture, echo, or line callback
    Then the hook retains no line events
    And the hook retains one plan, start, exit, and settled event

  Scenario: Synchronous and asynchronous hooks receive the same events
    Given a two stage pipeline that writes known lines to both streams
    And a synchronous observe hook that retains every event
    And an asynchronous observe hook that retains every event
    When the pipeline runs with capture, echo, and line callback
    Then both hooks retain the same event objects for each stage and phase
```

The timestamp step asserts a `float` greater than 1e9, which separates epoch
seconds from monotonic readings without depending on the order of two clock
reads.

## Plan of work

### `EP-M1` Line-event parity stops comparing `None` with `None`

Assigned: GAP-NONE, REQ-LIVE (in process). Edit
`cuprum/unittests/test_line_event_emission_support.py` (`_make_observation`) and
`cuprum/unittests/test_line_event_emission_support_props.py` (`_observation`,
`_EmissionCase`, `_emission_case`) so the observations carry a real `Path`, a
non-empty `EnvOverlay`, `EnvMode.REPLACE`, a resolved path, and
`CaptureMode.BYTES`, and so the property draws them. Where a caller relies on
an absent value, keep that as an explicit named case. Add
`TestEveryHoistedFieldIsPopulated` to
`cuprum/unittests/test_line_event_emission_parity.py` as described under
"Methods per obligation", item 5.

Red: the guard fails on the unmodified fixtures, listing five fields. Then, in
a throwaway edit of `cuprum/_line_event_emitter.py`, apply each of the five
`None` mutants: before the fixture change each passes the focused modules,
after it each fails. Revert with
`git checkout -- cuprum/_line_event_emitter.py` and confirm
`git diff --quiet -- cuprum/_line_event_emitter.py`.

### `EP-M2` Every cell meets the specification and every fault is rejected

Assigned: REQ-MATRIX, REQ-SPEC, REQ-LIVE, GAP-MODE, GAP-TIME, GAP-WAIT. Create
the package `tests/helpers/event_parity/`:

- `matrix.py` — `HookKind`, `Subject`, `OutputMode`, `Cell`, `MATRIX`, and the
  D12 items.
- `workload.py` — child scripts, literal lines, and builders. Every script
  starts by writing `stage-N.json` (pid, `os.getcwd()`, `PARITY`). The command
  then writes a word, a CRLF-terminated word, an empty line, a non-ASCII word,
  and an unterminated tail to stdout and two words to stderr. The pipeline's
  first stage writes two words to stderr and one line to stdout; its second
  reads stdin to the end and then behaves like the command with its own texts.
  Children run as `sys.executable -I -c SCRIPT` and write bytes.
- `runner.py` — `run_cell` and the hook factories. It installs an injected wall
  clock that increases by one per read, gives every hook its own recorder, uses
  `io.StringIO` sinks, and returns a `CellRun`. The awaitable hook returns an
  object with `__await__`; for line events it waits on an `asyncio.Event` set
  when the last stage's `exit` has been delivered, then yields 200 loop turns,
  then records. The final `settled` cannot be the trigger: the 5.2.1 pair has
  none. The wait is wrapped in a ten-second `asyncio.timeout`, purely so a run
  that never emits `exit` fails with a message rather than hanging until
  pytest-timeout; no assertion depends on its value.
- `checks.py` — `check(run)`, `applies`, and `render`, with one small function
  per rule. Rules that concern a field or phase consult the declarations of the
  tree under test — `dataclasses.fields(ExecEvent)` and the `ExecPhase` members
  — so one checker judges every tree without branching on its revision:
  `settled` must occur once where the tree declares it, and the literal for
  `env_mode` or `capture_mode` applies where the tree declares the field.

Until EP-M3 has run, `matrix.py`, `workload.py`, `runner.py`, and `checks.py`
import only names present in all four historical trees. The one difference,
which module owns the pipeline clock, is the `clock_modules` argument the
caller passes, not a branch inside the harness. After EP-M3 that restriction
lapses (D2).

Add `tests/helpers/event_parity/faults.py` (it lives with the harness because
EP-M3 runs it against old trees, where `cuprum.unittests` resolves to that
tree's own package), then `cuprum/unittests/test_event_parity_seeded_faults.py`
and `cuprum/unittests/test_event_parity_matrix.py`.

Red: write the fault tests first against a `check` that reports nothing. Mark
the rejection rows `xfail(strict=True)`; leave the "accepted in unaffected
cells" half of the mode-coupled faults unmarked, because it already passes.
Every marked row fails as expected. Green: implement one rule at a time,
removing markers as faults are rejected. No marker may remain. Then the matrix
passes on unmodified production code.

### `EP-M3` Each optimization is shown equivalent within its own pair of trees

Assigned: REQ-EQUIV, GAP-HIST. No file is added. Run the committed harness once
against the four historical trees with the driver in `Concrete steps`, on
Python 3.12 and 3.14, from a scratch directory outside the repository.

Each run must report zero violations, the same examined counts for each rule as
its partner tree (the 5.2.2 pair adds `settled` events, so its counts exceed
the 5.2.1 pair's), a non-empty set of injected clock readings in every cell, and
`cuprum.__file__` under the expected tree. Then run the five emitter-field
faults (`program`, `argv`, `cwd`, `env`, `pid`) against `71aaf3ebe` and
`c0e871fc5`, the two trees that contain an emitter, and require rejection, so
the historical passes are known to come from a checker that can fail there.

Red: before the first historical run, the driver is run against an empty
directory and must refuse with the "not the expected tree" error. Green: the
four trees pass. Record the commands, interpreter versions, counts, and results
in `Artefacts and notes`, and summarize them in `docs/cuprum-design.md` §8.1.3
in EP-M6. If a tree fails, follow the Divergence tolerance.

### `EP-M4` Generated workloads keep the same payloads

Assigned: REQ-SPEC (`INV-GEN`). Add
`cuprum/unittests/test_event_parity_properties.py`, one module of at most 250
lines, strategies included. Drive `_compose_observation_line_callback` through
`_consume_stream` with `_reader` and `_config` from
`cuprum/unittests/_stream_drain_support.py`. Draw one to four hooks from the
three single kinds; the callback as absent, synchronous, or
awaitable-returning, the shape `SafeCmd.lines()` installs; capture and echo;
and the metadata EP-M1 populates. Lines exclude that module's
`_LINE_BOUNDARY_CHARACTERS`; line splitting has its own properties. The
awaitable kind here does not park, since no `exit` event occurs; the test awaits
`_wait_for_exec_hook_tasks` itself.

Red: run the property once with the `env` fault installed, record the shrunken
counterexample here, and keep that run as the negative-control test.

### `EP-M5` The behavioural feature passes through the public API

Assigned: REQ-MATRIX and REQ-SPEC at the public boundary. Add the feature file
and `tests/behaviour/test_event_parity_behaviour.py`; keep every `assert` in
that module, since Ruff does not exempt `_*_steps.py` there. Reuse
`workload.py` for the commands and nothing else from the harness, so the
scenario stays an independent witness. Red: bind the scenarios before writing
steps; pytest-bdd reports the missing step definitions.

### `EP-M6` Documentation and delivery closure

- `docs/developers-guide.md`: "Proving event parity across hooks and output
  modes" after "Verifying dispatch against a specification oracle", about 70
  lines: what the matrix is, the specification and Table 2's clauses, how to
  read a failure, and how to add a hook kind or mode.
- `docs/cuprum-design.md` §8.1.3: one paragraph naming the suite, the clock
  invariant with its per-child term, and the historical result: each
  optimization judged within its own pair of commits, with the trees named.
- `docs/repository-layout.md`: a module table beside the dispatch harness.
- `docs/users-guide.md`: no change. No behaviour or interface changes, and a
  sentence claiming payloads do not depend on mode would be false: `tags`
  records the mode. Record this conclusion in `Outcomes & retrospective`.
- `docs/roadmap.md`: repair the broken line wrap in item 5.2.3, mark it done,
  and record the outcome.
- `CHANGELOG.md`: no entry; nothing a user installs changes.
- Reconcile this plan's discoveries with §8.1.3, then set the status to
  `COMPLETE`.

## Milestones and plateaus

For each milestone the conformance check is the same: the assigned requirements
are met; §8.1.3 is still followed; no upstream assumption was falsified; no
public interface, dependency, trust boundary, or persisted format changed;
trace links are current. Compatibility decision for every milestone: none —
everything added is test-only.

- `EP-M1`: existing parity tests discriminate on every hoisted field.
  Acceptance: five mutants flip from passing to failing. Recovery: revert the
  commit. Remaining: modes, real runs, history.
- `EP-M2`: 96 cells and the D12 items meet the specification; every fault is
  rejected as predicted. Acceptance: no `xfail` remains, the snapshot is
  stored, and the stability runs are clean. Recovery: delete the new files; no
  existing file depends on them. Remaining: history, generated inputs.
- `EP-M3`: both pairs pass; evidence recorded. Acceptance: zero violations on
  four trees and two interpreters, matching counts within each pair, emitter
  faults rejected on both post-optimization trees, and `AXIOM-HISTORY`
  re-verified. Recovery: nothing to revert; a divergence stops the work under
  `Tolerances`. Remaining: generated inputs.
- `EP-M4`: the property passes and its control fails as intended. Recovery:
  delete one module. Remaining: the public-boundary feature.
- `EP-M5`: the feature passes. Recovery: delete two files. Remaining:
  documentation.
- `EP-M6`: documents agree with the tree; roadmap ticked; the formatting,
  typing, lint, Markdown and spelling gates pass, and `make test` passes on a
  host that is not saturated (see `Outcomes & retrospective` for the local
  result on this one). Recovery: revert the documentation commit. Remaining:
  none.

## Concrete steps

Working directory: the repository root of this branch's worktree. Run
`make build` once. Log names follow
`/tmp/$ACTION-cuprum-5-2-3-combinatorial-event-parity-suite.out`.

Historical validation (EP-M3), from a scratch directory outside the repository.
The driver is a scratch file, not committed; the procedure writes it to
`$SCRATCH/drive.py` so the run can be repeated:

```bash
set -euo pipefail
REPO=$PWD
SCRATCH=$(mktemp -d)
cat > "$SCRATCH/drive.py" <<'PY'
"""Run the committed event-parity specification against one cuprum tree."""

import argparse
import importlib
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--tree", type=Path, required=True)
parser.add_argument("--pipeline-clock", required=True)
parser.add_argument("--fault")
args = parser.parse_args()

import cuprum  # must resolve to the tree under test

if not Path(cuprum.__file__).is_relative_to(args.tree):
    sys.exit(f"not the expected tree: {cuprum.__file__}")

from cuprum.sh import SafeCmd
from tests.helpers.event_parity import faults, matrix, runner
from tests.helpers.event_parity.checks import check

clocks = tuple(
    importlib.import_module(name)
    for name in ("cuprum._command_internals", args.pipeline_clock)
)
has_bytes = hasattr(SafeCmd, "run_bytes_sync")
cells = [c for c in matrix.ALL_ITEMS if has_bytes or not c.is_byte_mode]
failed = 0
wrong = []
for cell in cells:
    with faults.installed(args.fault):
        run = runner.run_cell(cell, runner.fresh_workdir(), clocks)
    report = check(run)
    if not run.clock_readings:
        sys.exit(f"{cell.cell_id}: injected clock never read")
    violated = bool(report.violations)
    failed += violated
    expected = bool(args.fault) and not cell.is_silent
    if violated != expected:
        wrong.append(cell.cell_id)
    print(cell.cell_id, len(report.violations), dict(report.examined))
print(f"{args.tree.name}: {len(cells)} items, {failed} with violations")
if wrong:
    sys.exit(f"unexpected outcomes in {len(wrong)} cells: {wrong[:5]}")
PY
test "$(git rev-parse 71aaf3ebe^)" = 7b86b904b99140c041c28a6258efd4fb4c8d6186
test "$(git rev-parse c0e871fc5^)" = 4419c7c65ca514d52f10a034dd6756173500542a
test "$(git diff --name-only 71aaf3ebe^ 71aaf3ebe -- cuprum ':!cuprum/unittests')" \
  = cuprum/_line_callbacks.py
test "$(git diff --name-only c0e871fc5^ c0e871fc5 -- cuprum ':!cuprum/unittests')" \
  = cuprum/_observability.py
for rev in 7b86b904 71aaf3ebe 4419c7c6 c0e871fc5; do
  mkdir "$SCRATCH/$rev"
  git archive "$rev" cuprum | tar -x -C "$SCRATCH/$rev"
done
validate() {  # python tree pipeline-clock [fault]
  (cd "$SCRATCH" && PYTHONPATH="$2:$REPO" PYTHONDONTWRITEBYTECODE=1 \
    uv run --no-project --python "$1" python -P "$SCRATCH/drive.py" \
    --tree "$2" --pipeline-clock "$3" ${4:+--fault "$4"})
}
for py in 3.12 3.14; do
  validate "$py" "$SCRATCH/7b86b904" cuprum._pipeline_internals
  validate "$py" "$SCRATCH/71aaf3ebe" cuprum._pipeline_internals
  validate "$py" "$SCRATCH/4419c7c6" cuprum._pipeline_observation
  validate "$py" "$SCRATCH/c0e871fc5" cuprum._pipeline_observation
done 2>&1 | tee /tmp/history-cuprum-5-2-3-combinatorial-event-parity-suite.out
for rev in 71aaf3ebe c0e871fc5; do
  for fault in program argv cwd env pid; do
    validate 3.14 "$SCRATCH/$rev" \
      "$([ "$rev" = 71aaf3ebe ] && echo cuprum._pipeline_internals ||
         echo cuprum._pipeline_observation)" "$fault"
  done
done 2>&1 | tee /tmp/history-faults-cuprum-5-2-3-combinatorial-event-parity-suite.out
```

Expected: every summary line of the first log ends `0 with violations`, with
100 items on the 5.2.1 pair (96 cells and four concurrent items) and 112 on the
5.2.2 pair (adding 12 byte-mode cells); within each pair the per-cell examined
counts are identical. Every fault run ends with a non-zero violation count in
each non-silent cell and none in a silent cell. The driver exits non-zero,
after printing its summary, if any cell differs from its expected outcome, so
`set -euo pipefail` stops the procedure on a regression. Copy the summaries into
`Artefacts and notes`, then remove `$SCRATCH`.

Focused loops:

```bash
uv run pytest -q cuprum/unittests/test_line_event_emission_*.py
uv run pytest -q cuprum/unittests/test_event_parity_matrix.py \
  cuprum/unittests/test_event_parity_seeded_faults.py
uv run pytest -q --hypothesis-show-statistics \
  cuprum/unittests/test_event_parity_properties.py
uv run pytest -q tests/behaviour/test_event_parity_behaviour.py
```

Stability (EP-M2, repeated after EP-M3). A failure stops the loop with a
non-zero status. Zero failures in 150 runs bounds the per-run failure rate at
about 2% (95% confidence), so it is evidence and not proof:

```bash
for n in $(seq 100); do
  uv run pytest -q cuprum/unittests/test_event_parity_matrix.py || exit 1
done
for n in $(seq 50); do
  taskset -c 0,1 uv run pytest -q cuprum/unittests/test_event_parity_matrix.py ||
    exit 1
done
```

Full gates before every commit, in this order, through `scrutineer`:

```bash
make check-fmt
make typecheck
make lint
make test
make markdownlint   # when Markdown changed; also runs spelling
make nixie          # when Markdown changed
```

## Validation and acceptance

Acceptance, as behaviour:

1. `uv run pytest -q cuprum/unittests/test_event_parity_matrix.py` reports 96
   cell items and the 16 D12 items passing, plus its guards.
2. Editing `_LineEventEmitter.emit_line` to pass `env=None` fails
   `make test-python` with a report naming `env`; before this work nothing
   failed.
3. Editing `_line_event_emitter` to return `None` when `context.on_line` is set
   fails exactly the cells whose callback is on.
4. Replacing the final hook drain with a no-op fails every non-silent cell with
   an `awaitable` or `mixed` hook.
5. The historical driver reports zero violations on all four trees on Python
   3.12 and 3.14, with matching examined counts within each pair, and rejects
   the five emitter-field faults on `71aaf3ebe` and `c0e871fc5`.
6. The new modules add less than 60 s serially on two processors: they take
   12.21 s for 233 items, with a 0.82 s slowest item. `make test` passes; the
   run, its load and the earlier red runs under saturation are recorded in
   `Outcomes & retrospective`.

Quality criteria: every rule has at least one seeded fault rejected for the
predicted reason; no `xfail`; no `skip` other than Windows; no lint suppression
without a stated reason; the formatting, typing, lint, Markdown and spelling
gates pass; `make test` passes, as recorded above; the stability runs are clean.

## Idempotence and recovery

Every step can be repeated. The historical driver writes nothing but its log.
Throwaway mutants are made one at a time and reverted with
`git checkout -- <file>`; confirm a clean `git status --short` before
committing. Never use `git stash` in this worktree; the stash is shared. If a
stability run fails, keep its log, stop, and record the cell and rule in
`Surprises & discoveries` before changing anything.

## Artefacts and notes

Planning-time evidence, all from scratch copies outside the repository. The
2026-11-25 probes ran at `c966dbf14`; the 2026-12-03 probes ran the four
historical trees and `origin/main` at `b35537bad`.

Isolation, re-checked 2026-12-03:

```plaintext
git rev-parse 71aaf3ebe^   7b86b904b99140c041c28a6258efd4fb4c8d6186
git rev-parse c0e871fc5^   4419c7c65ca514d52f10a034dd6756173500542a
71aaf3ebe production diff  cuprum/_line_callbacks.py   +128 -13 (only file)
c0e871fc5 production diff  cuprum/_observability.py    +34 -16  (only file)
71aaf3ebe..4419c7c6        106 commits; emission path: 9 files, +1451 -698
c0e871fc5..b35537bad       emission path: cuprum/_stream_line_consumer.py +20 -2
```

EP-M3 historical validation, run 2026-12-14 with the committed harness, in
three passes. Each pass used the checker as it stood after a different review
repair, and each is recorded in its own paragraph below. The passes are
numbered here, and every later passage refers to them by these numbers:

| Pass | Recorded in                           | Checker as of |
| ---- | ------------------------------------- | ------------- |
| 1    | the result and fault tables below     | `0ef8a5625`   |
| 2    | the paragraph after the fault table   | `829a3f917`   |
| 3    | the second paragraph after that table | `9277075e7`   |

Pass 1 is the baseline, taken before any review repair, and its literal and
attribution coverage has three holes that matter to what it can claim:

- Its time rule matched readings as a _set_, which fixes which readings occur
  but not their multiplicities (T4) or their order (T6), and it never checked
  `at` at all (T5). Its docstring claimed the unspent-readings relation its
  body did not implement, and that gap was itself one of the defects the first
  repair closed.
- Its literal table has no `env_mode` row, so `env_mode` was never compared
  against a _literal_ in the pass-1 runs. It was still compared against the
  stage's `start` event by the field rule, which reads its field set off
  `ExecEvent` and therefore includes `env_mode`; so a line event that dropped
  or altered the field relative to `start` was caught. What pass 1 could not do
  is catch both events carrying the same wrong value, which is what the literal
  row adds.
- Its tag expectation copied `pipeline_stage_index` and `pipeline_stages` from
  the very event under test, and its attribution read the stage tag, so those
  two checks were circular in pass 1: an event carrying a wrong stage tag would
  have agreed with itself.

So pass 1 establishes the line-to-`start` agreement for every field including
`env_mode`, the literals for the other fields, the line semantics, and which
readings occur. It cannot establish `env_mode`'s literal value, and it cannot
establish the stage tags. Both holes were closed by the first repair, and pass
2 is where those two clauses are first checked independently.

Pass 2 followed the first review repair, which added T4 as a multiset, T5 on
`at`, the `env_mode` literal row, the non-circular attribution and tag
expectation, and the exact mode and overlap witnesses. It is the first pass
that can claim the stage tags or `env_mode`.

Pass 3 followed the second review repair, which added T6, the iterator witness,
exact fault counts, the raw-byte comparison, and the pure-Python backend pin
(at that commit a helper inside `runner_support.py`; it moved to
`backend_pin.py` later, in a change that altered no behaviour).

All three passes report identical figures on all four trees. They are not
interchangeable evidence, though: a clause is established only by a pass whose
checker actually checks it. The tables below establish the line-to-`start`
agreement for every field, the literals for all of them except `env_mode`, the
line semantics, and which readings occur — and not the stage tags, which pass 1
read from the event it was judging. The second pass establishes `env_mode`'s
literal value, the stage tags, T4, T5, and the attribution and witness checks.
The reading-sequence relation (T6) is established by the third pass alone.

Where T4 is checked at all, it is the _multiset_ form, not the sequence form.
Pass 1 had no T4: its time rule compared readings as a set, which checks which
readings occur but not their multiplicities, so the clause was simply absent.
Passes 2 and 3 both sorted the unspent readings and the results' `started_at`
before comparing them, so neither could detect two stages exchanging their
start timestamps. So no historical pass establishes the sequence form: pass 1
has no T4, and passes 2 and 3 have the multiset form only. That gap was found
in review and fixed afterwards (D21), and the negative control in
`cuprum/unittests/test_event_parity_start_swapped.py` is the evidence for it.
So the historical passes establish T4 only as far as "each stage's start is one
of the readings no event carries", not "each stage owns its own start". The
third review repair's rewritten echo witness and corrected split classifier
came after all three passes, so those two behaviours are evidenced by their own
tests rather than by a historical run. D2 does not require repeating any pass.
Each tree is a `git archive` of the named commit, extracted under a scratch
directory; the driver is `tests/helpers/event_parity`'s committed harness,
invoked with `python -P` from outside the repository and guarded to refuse any
tree but the one expected. `AXIOM-HISTORY` re-verified:

```plaintext
git rev-parse 71aaf3ebe^   7b86b904b99140c041c28a6258efd4fb4c8d6186
git rev-parse c0e871fc5^   4419c7c65ca514d52f10a034dd6756173500542a
71aaf3ebe production diff  cuprum/_line_callbacks.py  (only file)
c0e871fc5 production diff  cuprum/_observability.py   (only file)
```

Runs, one pass per tree and interpreter. "Items" is the number of cells the
tree can run: 100 on the 5.2.1 pair (the byte-mode items need `run_bytes_sync`,
which appears later), 112 on the 5.2.2 pair:

```plaintext
tree       role           Python 3.12        Python 3.14        items  violations
7b86b904   before 5.2.1   0 violations       0 violations       100    0
71aaf3ebe  after 5.2.1    0 violations       0 violations       100    0
4419c7c6   before 5.2.2   0 violations       0 violations       112    0
c0e871fc5  after 5.2.2    0 violations       0 violations       112    0
```

Within each pair the per-cell examined counts are identical for every common
cell (`7b86b904` vs `71aaf3ebe`: 100 common cells, 0 examined mismatches;
`4419c7c6` vs `c0e871fc5`: 112 common cells, 0 examined mismatches), which is
what makes "the two trees emit the same values" follow from "both satisfy the
specification". That inference is only as strong as the pass it comes from.
These are pass 1's figures, and pass 1's checker had no `time_rules.py`: its
time rule compared readings as a set, so it establishes the line-to-`start`
agreement for every field, the literals for all of them except `env_mode`, the
line semantics, and which clock readings occur — not their multiplicities (T4),
not `at` (T5), not their order (T6), not `env_mode`'s literal value, not the
stage tags (which it read from the event under test), and not the iterator,
raw-byte, or pinned-backend checks. Pass 2, recorded below, is the first pass
that can claim `env_mode`'s literal or the stage tags; pass 3 is the one that
establishes the reading-sequence relation. The five emitter-field faults are
rejected on both post-optimization trees, in every non-silent cell:

```plaintext
tree       program        argv           cwd            env            pid
71aaf3ebe  92 of 100      92 of 100      92 of 100      92 of 100      92 of 100
c0e871fc5  104 of 112     104 of 112     104 of 112     104 of 112     104 of 112
```

Pass 2, re-run on 2026-12-14 with the checker as it stood after the first
review repair (T4 as a multiset, T5 on `at`, the `env_mode` literal row,
non-circular attribution and tag expectation, exact mode and overlap
witnesses), from `git archive` trees, so the table above is not inherited from
the incomplete one. The figures are identical: 0 violations on all four trees
at 3.12 and 3.14; within-pair examined counts 100/100 and 112/112 with 0
mismatches; faults rejected in 92 of 100 and 104 of 112. The only change needed
was resolving the echo fault's call site per tree (`cuprum._stream_drain_loop`
is HEAD-only; the historical trees call `_echo_chunk` from `cuprum._streams`),
which the ordinary suite cannot see because it never imports the harness
against an old tree.

Pass 3, re-run once more after the second review repair, which added T6, the
iterator witness, exact fault counts, the raw-byte comparison, and the pinned
backend — each of which changes what a run examines. The figures are again
identical. Three identical results from three different checkers are not three
statements of the same fact: the equivalence conclusion is the conjunction of
what each pass checked, and only pass 3 includes the reading-sequence relation.
The identical figures do establish that the conclusion does not vary with the
checker's strictness, because the stricter checker finds nothing the looser one
did not.

Specification prototype (`spec.py` in scratch: the D5 literals, Table 2's
clauses, the hook, order, and mode rules) over 64 cells, three repetitions per
tree and interpreter:

```plaintext
tree       role           Python 3.12          Python 3.14          examined lines
7b86b904   before 5.2.1   0 violations x3      0 violations x3      455
71aaf3ebe  after 5.2.1    0 violations x3      0 violations x3      455
4419c7c6   before 5.2.2   0 violations x3      0 violations x3      455
c0e871fc5  after 5.2.2    0 violations x3      0 violations x3      455
b35537bad  origin/main    0 violations x3      0 violations x3      455
with a CRLF line added: 0 violations on all five trees (3.14), 490 lines
```

Re-run on 2026-12-12 at `70e9535ad` (`main` after the rebase), with the CRLF
line: 0 violations in 64 cells, three repetitions each on Python 3.12 and 3.14,
490 line events examined per run, on a heavily loaded host (5 s to 60 s per
run). The `cwd`, `env`, `pid`, line, clock, and skipped-drain faults were
rejected as before.

`SafeCmd.lines()` probe of 2026-12-12 (`lines_probe.py` in scratch): hook kind
by capture, echo, and caller `on_line`, 32 cells, checking line order and text,
pid, `cwd`, equality with `start`, one `exit`, and the iterator's and the
caller's deliveries:

```plaintext
tree       Python 3.12            Python 3.14
7b86b904   0 violations of 32     0 violations of 32
71aaf3ebe  0 violations of 32     0 violations of 32
4419c7c6   0 violations of 32     0 violations of 32
c0e871fc5  0 violations of 32     0 violations of 32
70e9535ad  0 violations of 32     0 violations of 32
```

Seeded faults against the prototype; each fault rejected in the 56 non-silent
cells unless stated:

```plaintext
tree        cwd                 env                 pid                 line            clock
71aaf3ebe   FIELD, LITERAL      FIELD, LITERAL      FIELD, LITERAL      LINES, ORDER    TIME (60 cells)
c0e871fc5   FIELD, LITERAL      FIELD, LITERAL      FIELD, LITERAL      LINES, ORDER    TIME (60 cells)
b35537bad   FIELD, LITERAL      FIELD, LITERAL      FIELD, LITERAL      LINES, ORDER    TIME (60 cells)
b35537bad   drop: LINES, TIME, ORDER; drain skipped: LINES, HOOK, TIME (28 cells)
```

ORDER appears because the prototype ran every cell, including those with a
callback; Table 3's base cell has none.

Byte-mode probe (D12): on `4419c7c6`, `c0e871fc5`, and `b35537bad`,
`run_bytes_sync` delivered `b-one`, `\ufffd-raw`, `b-err`, and `b-tail` as line
events with `capture_mode` `bytes`, every line event equal to its `start` event
outside `phase`, `line`, and `timestamp`, for capture, echo, and both.

Historical equivalence probe of 2026-11-25; each capture covers 64 cells.
"Pinned" runs used `taskset -c 3`. This compared projected traces of the tree
before 5.2.1 with HEAD, which does not isolate either optimization (R1); it is
kept as the first observation of agreement.

```plaintext
pre-5.2.1 7b86b904, Python 3.14          1 capture
pre-5.2.2 4419c7c6, Python 3.14          1 capture
HEAD c966dbf14, Python 3.12, pinned      5 captures
HEAD c966dbf14, Python 3.14, pinned      5 captures
md5sum of all 12 outputs: 1 distinct value
elapsed per capture: 1.3 s to 1.9 s
```

Mutants of `cuprum/_line_event_emitter.py`. "Focused" is 161 tests
(`test_line_event_emission_*`, `test_observe*`, `test_settled_hook_dispatch`,
`test_line_observe*`, `test_line_events`, and two behaviour modules). "Wider"
is the 518 modules under `cuprum/unittests/` and `tests/behaviour/` that do not
mention a build tool; its unmutated baseline in the scratch copy was 4,407
passed, 25 environment-caused failures, and two collection errors, and only
_new_ failures are counted.

```plaintext
mutant               focused           wider, new failures
env=None             161 passed        0
cwd=None             161 passed        1 (executable-binding paths)
resolved_path=None   161 passed        1 (executable binding)
capture_mode=None    161 passed        2 (capture-mode logging)
env_mode=None        161 passed        4 (environment policies)
project=None           2 failed        not run
tags={}                6 failed        not run
exec_id=None           7 failed        not run
pid=None               9 failed        not run
argv without program   7 failed        not run
monotonic clock       12 failed        not run
frozen clock           5 failed        not run
```

Waiting probe: with `_wait_for_exec_hook_tasks` replaced by a no-op, line
records delivered by a hook that parks until `exit` and then yields 200 turns:

```plaintext
tree       Python       command, non-silent   pipeline, non-silent
7b86b904   3.12, 3.14   0 of 3 recorded       0 of 4 recorded
4419c7c6   3.12, 3.14   0 of 3 recorded       0 of 4 recorded
c966dbf14  3.12, 3.14   0 of 3 recorded       0 of 4 recorded
unmutated: every record present on all three trees
```

A hook that yields once, or that parks without yielding afterwards, recorded
everything under the same mutant.

Fault seam probe: replacing `_line_callbacks._line_event_emitter` with a
wrapper returning `dataclasses.replace(emitter, cwd=None)` was applied twice
per command (stdout and stderr) and changed both the projected trace and the
comparison with `start`. `capture_mode=None` and `env_mode=None` changed only
the latter.

Prior art consulted: NIST's combinatorial-testing guidance (covering arrays
matter when the full product is unaffordable; here it is not); Python's
event-loop documentation for callback order; syrupy's documentation, which says
`--snapshot-update` rewrites snapshots to match assertions and deletes unused
ones.

## Interfaces and dependencies

No new dependency. New test-only interfaces, owned by
`tests/helpers/event_parity/` and used only by the modules named in this plan:

```python
# matrix.py
class HookKind(enum.StrEnum): ...  # SYNC, ASYNC, AWAITABLE, MIXED


class Subject(enum.StrEnum): ...  # COMMAND, PIPELINE, LINES, BYTES, CONCURRENT


@dc.dataclass(frozen=True, slots=True)
class OutputMode:
    capture: bool
    echo: bool
    line_callback: bool

    @property
    def is_silent(self) -> bool: ...


@dc.dataclass(frozen=True, slots=True)
class Cell:
    subject: Subject
    hook: HookKind
    mode: OutputMode

    @property
    def cell_id(self) -> str: ...  # "command-mixed-capture-echo-callback"

    @property
    def is_byte_mode(self) -> bool: ...


MATRIX: tuple[Cell, ...]  # 96 cells; COMMAND, PIPELINE, and LINES
D12_ITEMS: tuple[Cell, ...]  # 12 BYTES, 4 CONCURRENT
ALL_ITEMS: tuple[Cell, ...]  # MATRIX + D12_ITEMS


# runner.py
@dc.dataclass(frozen=True, slots=True)
class StageWitness:
    pid: int
    cwd: str
    parity: str | None


@dc.dataclass(frozen=True, slots=True)
class JournalEntry:
    source: typ.Literal["hook", "callback"]
    stream: str
    text: str


@dc.dataclass(frozen=True, slots=True)
class CellRun:
    cell: Cell
    workdir: Path
    events_by_hook: cabc.Mapping[str, tuple[ExecEvent, ...]]
    journal: tuple[JournalEntry, ...]
    clock_readings: tuple[float, ...]
    callback_lines: tuple[LineEvent, ...]
    echoed: tuple[str, str]
    started_at: tuple[float, ...]  # one per stage, from the result
    captured: tuple[str | None, str | None]
    witnesses: tuple[StageWitness, ...]


def run_cell(
    cell: Cell, workdir: Path, clock_modules: tuple[types.ModuleType, ...]
) -> CellRun: ...
def fresh_workdir() -> Path: ...


# checks.py
class Rule(enum.StrEnum): ...  # FIELD, LITERAL, LINES, TIME, HOOK, ORDER, MODE


@dc.dataclass(frozen=True, slots=True)
class Violation:
    rule: Rule
    field: str
    location: str  # hook, stage, phase, event index
    expected: str
    actual: str


@dc.dataclass(frozen=True, slots=True)
class Report:
    violations: tuple[Violation, ...]
    examined: cabc.Mapping[Rule, int]


def applies(rule: Rule, cell: Cell) -> bool: ...
def check(run: CellRun) -> Report: ...
def render(cell: Cell, found: cabc.Sequence[Violation]) -> str: ...


# faults.py
@contextlib.contextmanager
def installed(name: str | None) -> cabc.Iterator[FaultCounter]: ...


# Installs the named fault from Table 3 at its seam for the duration of the
# block, restoring the seam on exit; ``None`` installs nothing. The counter
# reports how many times the fault was applied.
```

`runner.fresh_workdir()` returns a new temporary directory and is the only
other public helper the historical driver uses. Where Ruff's argument or local
limits bind, group values in the dataclasses above rather than suppressing the
rule.

Reused as they are: `tests.helpers.catalogue.python_catalogue`; `_fields` and
`_make_observation`; `_reader`, `_config`, and the test copy of
`_LINE_BOUNDARY_CHARACTERS` in `cuprum/unittests/_stream_drain_support.py`. Not
reused, with reasons: `normalize_event` in
`tests/behaviour/_structured_events_support.py` masks pid, timestamp, and the
programme, which are under test; `mismatch` in
`_observe_hook_dispatch_compare.py` takes an event from its caller and judges
only its dispatch; `_run_observed` in `test_line_observe_support.py` is built
for bounded-delivery floods.

Reuse policy: `tests/helpers/event_parity` is for event-payload equivalence
across execution modes. Tests of the dispatcher alone extend the 5.2.2
specification; tests of retention extend `test_line_observe_support.py`.
`tests/helpers/` is outside `PYLINT_TEST_TARGETS`, so its modules keep the
400-line cap.

### Verification plan, review repair

The repair's checks, all run sequentially:

- `uv run ruff check` and `uv run ruff format --check` over
  `tests/helpers/event_parity/` and the three `test_event_parity_*` modules.
- `uv run interrogate --fail-under 100` over the same paths.
- The classic Pylint pass under PyPy 3.12 over the same paths, which is where
  the 400-line ceiling and the complexity limits are enforced.
- `uv run pytest -q` over `test_event_parity_matrix.py`,
  `test_event_parity_seeded_faults.py`, `test_event_parity_properties.py`,
  `tests/behaviour/test_event_parity_behaviour.py`, and every
  `test_line_event_emission_*.py`.
- `uv run pytest -q --hypothesis-show-statistics` over
  `test_event_parity_properties.py`, to show every label is drawn at a usable
  rate.
- The historical driver re-run against a `git archive` of `HEAD` with
  `python -P`, to show `fresh_workdir` still serves it and no directory leaks.
- `cs delta 215e4bfd9 HEAD --output-format json` after committing, for no
  introduced CodeScene findings.

## Revision note

- 2026-11-25: initial draft from reconnaissance and feasibility probes.
- 2026-11-25: expert review applied. The panel was structure and contracts,
  failure modes and cost, alternatives and viability, and a separate fact
  check. Changed: pids are witnessed by files rather than printed lines,
  because silent cells print nothing; the awaitable hook reaches the general
  dispatch branch and parks, because a one-yield hook proved nothing about
  waiting; the baseline lost its cell index and digest pin and gained a
  lifecycle that lets the matrix grow; the specification and faults now precede
  the baseline; fault expectations are exact rule sets; events are attributed
  non-circularly; `tags` and modes gained literals; children run isolated from
  `PYTHON*` variables; the matrix modules were merged, the field lists,
  generation module, and backend slice dropped, and the child budget corrected;
  the wall-clock scenario no longer brackets the system clock; citations to
  5.2.2 and the design document were corrected; the claim about surviving
  mutants was narrowed to what the wider run supports. Remaining work:
  unchanged in scope; milestone order changed as D9 records.
- 2026-12-03: user decisions and verification. D2 now follows the user's
  choice: validate the specification against the old trees once and commit
  nothing, so the committed trace, its capture tool, and the projection were
  dropped (D3). Verification found that the first draft's comparison of the
  tree before 5.2.1 with HEAD did not isolate either optimization: 106 commits
  changed the emission path between them. Each optimization is now judged
  within its own pair of single-commit trees (`7b86b904`/`71aaf3ebe`,
  `4419c7c6`/`c0e871fc5`), and a prototype of the specification passed on all
  four and on `origin/main`, on Python 3.12 and 3.14, with seeded faults
  rejected on both post-optimization trees. Pid, line, and timestamp semantics
  are now listed clause by clause (Table 2); the workload gained a CRLF line;
  `LineEvent.at` is ordered per stage, as the prototype showed it must be. D4
  records the three readings of "line-callback mode". D12 adds the recommended
  `lines()`, byte-mode, and concurrent items, pending the user's confirmation.
  The fault module moved under `tests/helpers/event_parity/` so EP-M3 can run
  it against old trees. Milestone order is unchanged; EP-M3 adds no file.
- 2026-12-12: user decisions and rebase. The D12 recommendations are accepted.
  "Line-callback mode" is read by the principle of least surprise: both
  `on_line` and `SafeCmd.lines()` are crossed in full, so `lines` became a
  third subject and the matrix grew from 64 to 96 cells, with byte mode and
  concurrent runs as the 16 remaining D12 items. A probe ran all 32 `lines()`
  cells on the four historical trees and on `main` without violation. The
  branch was rebased onto `main` at `70e9535ad` without conflict; every seam,
  helper, and fixture the plan names was re-checked there, the prototype passed
  again, and the skipped-drain fault gained the `lines()` finalization binding
  that `main` now has. `SafeCmd.start_bytes()`, new on `main`, is recorded as a
  residual gap with its own tests. Milestones are unchanged.
- 2026-12-13: rebased again, onto `main` at `215e4bfd9`, without conflict. The
  three new commits change CI configuration and dependency pins only (the
  pytest cap is retired and pytest-bdd is 9.0.1 or later); nothing under
  `cuprum/` outside the unit tests changed, so the probes recorded at
  `70e9535ad` stand. No section other than the framework list changed.
- 2026-12-14: implemented. EP-M1 through EP-M6 are complete; the status is
  COMPLETE. The harness is fifteen modules under `tests/helpers/event_parity/`
  (22 after the two review repairs), each within the 400-line cap, and the
  historical runs are recorded in `Artefacts and notes`. The outcomes, the four
  deviations from the plan, and the users'-guide decision are in
  `Outcomes & retrospective`.
- 2026-12-14: review repair. Seven completeness gaps in the suite were closed
  without changing the cell count or the within-pair identity semantics; the
  checks are stated in `Outcomes & retrospective` under "Review repair", the
  new discoveries in `Surprises & discoveries`, and the three decisions they
  forced in D13–D15. Three modules split to stay within the 400-line ceiling,
  and the property module is 249 lines against EP-M4's 250.
- 2026-12-14: second review repair. A second completeness assessment found
  seven further gaps, each of which let a defect through rather than merely
  lacking polish, so all seven were closed: the property now installs the hook
  sequence it draws; the `lines()` iterator's own deliveries are checked; a T6
  rule ties each emission to its own clock reading; the seeded faults assert
  their predicted application counts rather than "at least once"; a byte cell's
  capture is compared as raw bytes rather than after lossy decoding; every cell
  pins the pure-Python stream backend (D11); and the behavioural identity check
  requires a real population first. Three new decisions follow (D16–D18). The
  historical evidence was re-established with the second-repair checker (pass 3
  in `Artefacts and notes`) and is unchanged: zero violations on all four
  trees, matching examined counts, and the emitter faults rejected in 92 of 100
  and 104 of 112 items. The third repair's echo witness and split classifier
  came after that pass and are evidenced by their own tests, not by a
  historical run.
- 2026-12-14: third review repair. Four verified defects closed. The
  multi-contributor echo witness accepted a duplicate and an omission because
  it counted substrings and a total length, both of which a duplicated
  contribution leaves unchanged; it now proves the sink is one interleaving of
  every contributor exactly once
  (`tests/helpers/event_parity/echo_witness.py`), and deterministic controls
  pin the interleaved-valid, duplicated, and omitted cases. T6's equivalence
  was stated more strongly than it establishes: it fixes the reading for each
  _emission_, not the reading of a _named line_ across streams, so the design
  and developers' guide now say the per-emission relation, and D19 records the
  narrowing with D2 reconciled. The split classifier indexed `bytes` and
  compared the resulting `int` with `b"\n"`, so a split just after a newline
  was mislabelled; it now compares against `_NEWLINE_BYTE`, with positive and
  negative boundary examples. The last two faults asserted "at least once":
  `tags_every_phase` now asserts the exact count of two, and the skipped-drain
  replacement records each of its calls so the three drain cells assert their
  exact call counts. Table 3's `awaitable_dropped` and final-drain rows are
  reconciled with the per-cell rule sets in `fault_tables.py`. The cell count,
  the matrix, and the production code are unchanged.
- 2026-12-14 and 2026-12-15: four further review rounds. The first two added
  checks the earlier rounds had left implicit and corrected four verified
  defects (the echo witness, T6's claim, the split classifier, and two "at
  least once" counts). The later two corrected this document's own accounting
  of its evidence: the three historical passes are distinguished with the
  commit each checker stood at and what each could see, including that the
  first pass had no literal row for `env_mode` and read the stage tags from the
  event under test; the `Run time` tolerance gained a decision (D20) and the
  size overrun a measured table in `Tolerances` and `Outcomes & retrospective`;
  and criterion 6 now records the whole gate, which passed at `6a8194841` at
  load average 16.96 (5,844 passed, 307 skipped, 312 nextest tests, every
  doctest), with the earlier red runs kept and attributed to host load. No
  production code outside `cuprum/unittests/` changed, and the cell count
  remains 96 plus 16.
- 2026-12-19: CodeRabbit review repair (D27). Five documentary findings on
  `dcbfaea95` were corrected: the repository-layout table lists all 30 harness
  files; the historical procedure stops on a failed isolation check; the matrix
  breakdown is 112 specification items plus six guard items; the `lines()`
  clock account is consistent across the observation, D13, `INV-TIME` and T4;
  and the contents index describes the two pairs of historical trees. The
  `time_rules.py` module docstring now lists all six clauses and the `lines()`
  exception. Outcomes now carry the current-head focused run (236 items, 11.11
  s pinned), the 150-run stability loop on `dcbfaea95` (150 of 150 passing),
  and the full local `make test` evidence on `dcbfaea95` (Python 8,995 passed,
  360 skipped; Nextest 312 of 312; doctests passing on a separate
  `make test-rust`). No production code changed and the cell count remains 96
  plus 16.
- 2026-12-19: assessment repair (D28). The completeness assessment
  `5-2-3-execplan-2026-12-19-16` and the resumed CodeRabbit review on
  `c25106cba` found the 414-line parity test module over the 400-line cap and
  the full `make test` exit status not established as a single command. The
  fixture-population guards moved to
  `cuprum/unittests/test_line_event_emission_hoist_guards.py`, the whole local
  `make test` was rerun as one command and exited 0 (Python 8,995 passed, 360
  skipped; Nextest 312 of 312; every doctest), the wall-clock observation
  gained the `lines()` exception, and the historical procedure now writes its
  driver to `$SCRATCH/drive.py`. Budget figures now read code 8,741 net lines
  over 46 files, unit tests 1,643 over 13 modules, added Python 8,727 (2,507
  docstring), and 52 non-ExecPlan files.
- 2026-12-19: assessment repair (D29). Completeness assessment
  `5-2-3-execplan-2026-12-19-17` on `43dc8ba2f` found that the historical
  driver heredoc had lost its summary `print` and did not fail on unexpected
  outcomes. The summary line is restored, each cell is checked against its
  expected outcome (zero violations on a clean run; violations in every
  non-silent cell and none in a silent cell with a fault), and a mismatch exits
  non-zero after the summary so `set -euo pipefail` stops the loops.
- 2026-12-19: pre-merge check repair (D30). The `Testing (Property / Proof)`
  warning was resolved with three Hypothesis property tests for
  `_is_interleaving` in `cuprum/unittests/test_event_parity_echo_witness.py`
  (valid shuffles accepted, mutations rejected, exhaustive oracle agreement).
  The eight event-parity modules now collect 239 items and the pinned hidden
  run passed all 239 in 114.39 s at load average 74-92 (D20). Budget figures
  now read code 8,852 net lines over 46 files, unit tests 1,754 over 13
  modules, added Python 8,838 (2,513 docstring), and 52 non-ExecPlan files.
- 2026-12-19: rebase. The branch was rebased onto `origin/main` at `f6056beb1`
  (two commits beyond `9a3cf2b0e`); the branch's diff and the budget figures
  are unchanged against the new base.
- 2026-12-19: assessment repair (D31). Completeness assessment
  `5-2-3-execplan-2026-12-19-19` on `3ade4f3bf` returned NOT CLEAR: the echo
  properties used disjoint alphabets and always changed total length in the
  mutation checks, and evidence for the rebased tree was incomplete. Added
  shared-alphabet strategies, the fixed `acab` case for `("ab", "ac")`, a
  generated same-length duplicate-and-omit property, and an oracle property
  drawing shared-alphabet contributors. The eight event-parity modules now
  collect 242 items; the pinned run on the repaired tree passed all 242 in
  10.74 s at load average 12.86-15.31 (D20). The full local `make test` on the
  repaired tree exited 0 as one command (Python 9,022 passed, 360 skipped;
  Nextest 312 of 312; every doctest). Budget figures now read code 8,927 net
  lines over 46 files, unit tests 1,829 over 13 modules, added Python 8,913
  (2,521 docstring), and 52 non-ExecPlan files.
- 2026-12-19: CodeRabbit review repair (D32). The resumed review on
  `c6141ca34` found four issues. The same-length duplicate generator could draw
  contributors whose duplicated sink is a valid interleaving; it now draws
  disjoint alphabets and asserts the sink is outside `_all_interleavings`.
  `_emit_one_line` now takes `_StageObservation` and drops the `ty`
  suppression; the hoist-guard tests use a pytest `captured` fixture; and C9
  plus the `concurrent_script` docstring state the 10-second peer deadline as a
  failure condition. The eight event-parity modules still collect 242 items and
  the pinned rerun passed all 242 in 52.20 s at load average 57.92-63.29.
  Budget figures now read code 8,943 net lines over 46 files, unit tests 1,843
  over 13 modules, added Python 8,929 (2,524 docstring), and 52 non-ExecPlan
  files.
- 2026-12-19: CodeRabbit review follow-up (D33). The confirmation reply on the
  peer-deadline thread noted that C9 lacked an explicit real-time exception and
  that the description did not match the loop's order. C9 and the
  `concurrent_script` docstring now state the exception and describe the loop
  exactly (write witness, set deadline 10 seconds later, check existence before
  deadline, exit with error if the deadline passes). The eight event-parity
  modules still collect 242 items and the pinned rerun passed all 242 in 12.65
  s at load average 50.56-52.68; the full local `make test` passed at
  `8bbe4fdc2` (Python 9,022 passed, 360 skipped; Nextest 312/312; every
  doctest), and D33 changes only the docstring and plan relative to that head.
  Budget figures now read code 8,946 net lines over 46 files, unit tests 1,843
  over 13 modules, added Python 8,932 (2,527 docstring), and 52 non-ExecPlan
  files.
