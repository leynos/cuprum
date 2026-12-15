# Architectural decision record (ADR) 0030: The pytest session layout is deferred, not consolidated

## Status

Amended by addendum on 2026-12-10, 2026-12-14 and 2026-12-15 (see
[Amendments](#amendments)).

Proposed on 2026-11-23. The default suite keeps its current layout: one pytest
process per `PYTEST_TARGETS` entry, serial, as `test-python` has always run it.
An opt-in layout runner and an opt-in session-evidence plugin exist so the
question can be settled from ordinary CI activity. Neither consolidation nor
`pytest-xdist` is enabled by default, and this record names what would change
that.

## Amendments

The decision above is preserved as history. Three dated addenda at the end of
this record amend it, and each is superseded in part by the next:

- **2026-12-10** enables `pytest-xdist` for three batches that build nothing,
  and relaxes the fresh-process driver for three `cuprum/unittests` modules
  that do build.
- **2026-12-14** records the layout-fidelity comparison and leaves the unit
  batch's worker-collection and outcome fidelity open for CI.
- **2026-12-15** withdraws the 2026-12-10 relaxation for those three modules,
  because they were observed to contend, and gives them a serial session of
  their own.

Where an addendum and the original decision disagree, the latest addendum
governs.

## Date

2026-11-23.

## Context and problem statement

Issue #607 asks whether `make test-python` pays for process boundaries it does
not need. At the implementation baseline `87de64c2c` the selector expands to 32
entries, which the recipe runs as 31 pytest processes over 679 files. Every
process re-imports the interpreter, `pytest`, its plugins and the `conftest.py`
chain, and re-collects what it will run.

The hypothesis is that this repeated start-up dominates some of the boundaries.
It is measurably non-trivial: a warm `python -c pass` costs 20 ms,
`pytest --version` costs 253 ms, and collecting a single test module costs
about 1.7 s. Three separate behaviour-batch collections cost 8.62 s; one merged
collection of the same 50 files costs 3.72 s. So the fixed per-process cost is
roughly 1.6-1.9 s, and 31 processes spend 50-59 s on it.

The hypothesis is also unproven where it matters. Collection is a small part of
a CI step whose execution phase runs the tests, and two of the batches compile
Rust, where a warm sccache and a cold one differ by minutes. A serial Cargo
constraint does not prove that 31 sequential boundaries are necessary, and
neither does it prove they are dispensable.

Issue #607 additionally forbids buying evidence: no shadow jobs, no extra
matrix legs, no larger runners, and no synthetic runs. Adoption must rest on
matched pairs from ordinary activity, or be deferred.

## Decision drivers

- No new paid CI capacity, and no new cache or artefact charge.
- No change to test coverage, isolation, fixture lifetimes within a batch, or
  failure propagation.
- Every collected node must keep a route into exactly one process.
- Compiler-invoking modules must stay on a fresh process, because their session
  fixtures build artefacts whose purpose is a real build.
- A reader must be able to re-derive every number in a decision from committed
  or attached evidence.

## Considered options

1. **Adopt consolidation now**, on local measurements alone. Rejected: the
   local measurements are collection-only, and local execution of the
   compiler-invoking batches is dominated by compile-admission queueing (one
   module measured 724.5 s wall for 21.3 s CPU while other agents held every
   slot). Adopting on that basis would be a decision from an instrument that
   cannot see the thing it is measuring.
2. **Ship the tooling, keep `baseline` as the default, and defer.** Chosen. The
   default behaviour is byte-for-byte what it was; the candidate can be run on
   the same commit as its control; and the evidence can accumulate from
   ordinary workflow activity without a single extra runner-minute.
3. **Abandon the investigation.** Rejected: the fixed per-process cost is
   measurable and the tooling is small, so the question is worth a cheap answer.

## Decision

The default suite keeps its current layout. Concretely:

- `test-python` keeps its shell loop and is unchanged.
- `PYTEST_LAYOUT` defaults to `baseline`, whose grouping is rendered from the
  existing selectors rather than restated, and whose selection was verified
  identical to the legacy loop: 31 groups, 681 files, same order.
- `test-python-layout` is an opt-in target. Nothing in `make test`, `make lint`
  or any required workflow invokes it.
- `PYTEST_LAYOUT_GROUPS`, which would hold a consolidated grouping, is empty.
  A grouping cannot be enabled by editing a workflow alone.
- The session-evidence plugin is inert unless `CUPRUM_PYTEST_EVIDENCE_DIR` is
  set, and no workflow sets it yet.
- `PYTEST_PARALLEL_TARGETS` is empty, so the parallel phase runs no tests. The
  planner refuses more than two workers and refuses a file claimed by both
  phases.

Stage 2B (selective `pytest-xdist`) is **not attempted**, because Stage 2A has
not established an independent subset. Under the experiment's own gate, that is
the correct outcome rather than a failure.

### Adoption criteria

The layout changes only if all of the following hold, measured from ordinary
workflow activity and analysed with `scripts/pytest_layout_analysis.py`:

- at least five comparable warm pairs per interpreter, paired on interpreter,
  cache-state class, runner label and lockfile and toolchain fingerprints;
- a median paired saving of at least 20 seconds **and** at least 1.5 per cent of
  the control `Run tests` step;
- no pair regressing by more than 15 seconds;
- no unexplained change in collected node IDs, parametrizations, skips or xfails
  between the layouts;
- non-positive incremental paid runner-seconds, and no new cache or artefact
  charge.

Failing any of these, the arm is rejected or reported `inconclusive`, and this
record is amended rather than quietly overturned. A fresh sample is a new
experiment, not a revision of this one.

## Scope reconciliation

Two of the plan's own instructions are deliberately not followed, and this
section is the record that review asked for.

The plan's Stage 5 removes unadopted experimental wiring after a deferral. The
wiring is retained, because the evidence the decision waits on cannot be
collected without it. Retention is bounded: the verdict fails closed, so an
instrument that cannot prove its sample reports `inconclusive` rather than
`adopted`, and the rollback section names every file to delete.

The plan budgeted 1,200 net code lines. The change adds roughly five times
that. The growth is the fail-closed work: complete-evidence preconditions, a
loader separated from the decision rule, multiset and outcome fidelity, and
executable contracts for failure propagation. A smaller instrument that could
still report `adopted` on absent evidence would be the more expensive outcome.

## Consequences

- **Positive.** The default suite is untouched, so no contributor pays for an
  unproven change. The measurement apparatus is small, unit-tested, and opt-in.
  The question can be answered later from data the project is already producing.
- **Negative.** The repository carries an unused-by-default target, runner and
  plugin until the question is settled. That is deliberate complexity with a
  named owner and a review date, not an abandoned experiment.
- **Negative.** The evidence is not yet collected. This record defers a decision
  rather than making one, and the issue remains open until it is amended.

## Rollback

Rollback is one variable: `PYTEST_LAYOUT=baseline` is already the default, and
`test-python` never consults it. Removing the apparatus entirely means deleting
`scripts/pytest_batches.py`, `scripts/pytest_layout.py`,
`scripts/pytest_phases.py`, `scripts/pytest_child_process.py`,
`scripts/pytest_run_evidence.py`, `scripts/pytest_layout_evidence.py`,
`scripts/pytest_layout_analysis.py`, the `test-python-layout` target, the
`PYTEST_LAYOUT*` variables, and the plugin registration in `conftest.py`. No
production code, test assertion, fixture or selector changes, so nothing else
has to move.

## Owner and review

Owner: the repository maintainer. Review date: 2027-02-28, or the first
ordinary default-branch run after either arm is enabled, whichever comes first.
At review, either the criteria above are met and this record is superseded by
an adoption ADR, or the apparatus is removed and this record is marked Rejected.

## Addendum, 2026-12-10: selective xdist for three batches

Pull request #784 enables `pytest-xdist` by default for three `PYTEST_TARGETS`
batches: `cuprum/unittests`, `tests/test_ci_*` and `tests/behaviour/*`. Two
variables control them: `PYTEST_PURE_WORKERS` (default `4`; `0` runs them
serially) and `PYTEST_PURE_DIST` (default `loadfile`, which keeps each module's
tests and fixtures on one worker). Every other batch keeps its serial process.

`tests/test_ci_*` and `tests/behaviour/*` build nothing. `cuprum/unittests` is
not entirely build-free. Three of its modules invoke a compiler when the Rust
toolchain is present (see `tests/helpers/suite_classification.py`):
`test_maturin_build.py` and `test_rust_pump_debug_abort.py` call `maturin`
builds directly from their tests, and `test_cargo_build_warnings_contract.py`
runs Cargo builds in separate target directories. Under `loadfile` each of
these modules runs whole on a single worker, but that worker may also run other
modules, and builds on different workers can overlap. The decision driver that
compiler-invoking modules run in a fresh process is therefore relaxed for these
three modules. If their builds prove to contend, move them to their own serial
entry in `PYTEST_TARGETS`.

This change follows the estate-wide rule of 4 December 2026 that CI pytest runs
under xdist unless a named reason keeps a batch serial. It does not rest on the
adoption criteria above, and this record does not claim they are met:

- **Saving.** One CI pair against the serial base on Python 3.14 shows the
  `Run tests` step falling from 531 s to 397 s (134 s, 25 per cent). That is
  well above the 20 s and 1.5 per cent thresholds, but it is one pair, not five
  per interpreter.
- **Local measurements** (two cores, `taskset`): the unit batch fell from
  561 s to 148 s at four workers, the workflow contracts from 123 s to 72 s,
  and the first behaviour batch from 58 s to 32 s at two workers.
  `scripts/tests` was slower under xdist (91 s to 104 s), so it stays serial.
- **Paid runner-seconds** fall, because the job's runner size is unchanged and
  the step is shorter. There is no new cache or artefact charge.
- **Still pending:** five matched warm pairs per interpreter, and a recorded
  comparison of collected node IDs, skips and xfails between the serial and
  parallel layouts. The unit batch passed with the same counts in two parallel
  runs (5427 passed, 301 skipped).

The consolidation question this record defers is unchanged. Rollback is
`PYTEST_PURE_WORKERS=0`.

## Addendum, 2026-12-14: the fidelity comparison is recorded, the timing decision is not

The 2026-12-10 addendum named two items still pending before the selective
xdist adoption could be called evidenced: five matched warm pairs per
interpreter, and a recorded comparison of collected node IDs, skips and xfails
between the serial and parallel layouts. This addendum records the second and
explains why the first cannot be settled from ordinary activity.

### The instrument had to be made faithful first

The comparison was not merely unrecorded; it was unrecordable. The opt-in
session-evidence plugin misdescribed xdist runs in two ways, both reproduced on
the merged tree before being fixed:

- Under `--dist loadfile` every worker collects the whole suite, and the
  controller appended each worker's report to one list. A two-module, 20-node
  invocation produced a controller record with 40 `collected` entries, and each
  worker wrote its own record, so one invocation produced four files. The
  fidelity comparison would have read that as a duplicate collection the run
  never made.
- A pytest process started inside a running test inherits
  `CUPRUM_PYTEST_EVIDENCE_DIR`. A Make-recipe contract that runs `make`, whose
  `test-selection` prerequisite runs pytest, wrote a second record with 111
  unrelated nodes into the parent lane.

The record now retains one worker's collection with its multiplicity, rather
than unioning every report into a set; only the controller writes, and a run
that finds `PYTEST_CURRENT_TEST` already set is not recorded. Keeping the list
matters because a genuine duplicate selection (`--keep-duplicates`) must stay
visible to the comparison. Both behaviours have tests that fail on the previous
plugin and pass on the fixed one.

### The fidelity result

Run on the merged tree with the fixed instrument, comparing one serial run with
one `-n 4 --dist loadfile` run of the same selection:

| Batch                        | Collected   | Outcomes                 | Skips | xFails | `identical` |
| ---------------------------- | ----------- | ------------------------ | ----- | ------ | ----------- |
| `tests/test_ci_*.py`         | 1120 = 1120 | equal                    | equal | equal  | **true**    |
| `tests/behaviour/*`          | 353 = 353   | equal                    | equal | equal  | **true**    |
| `cuprum/unittests/test_*.py` | 5986 = 5986 | collect-only, local only | n/a   | n/a    | nodes equal |

The unit batch's node multiset is equal with no duplicates, but that row is a
*local* collection comparison: `--collect-only` does not start xdist workers
(measured: one process and zero worker collections under
`-n 4 --dist loadfile --collect-only`), so it does not establish
worker-collection fidelity, which stays unresolved. The unit batch's *outcome*
comparison was attempted and abandoned: the experiment host was shared, its
load average was between 45 and 70 on six cores, and a serial unit session
stalled near 18 per cent for tens of minutes, so any serial-versus-xdist
outcome comparison there would measure contention rather than layout. Both are
left open for CI rather than claimed. Negative controls confirm the check is
not vacuous: dropping one node or flipping one outcome each makes the
comparison non-identical. The record is in
[pytest layout fidelity evidence](../pytest-layout-fidelity-evidence.md).

One behaviour pair differed and was investigated rather than dismissed: the
xdist run skipped one more node, a native-pipeline test whose reason was
`verdict=HOST_STARVATION`. That skip also fires serially on the same host, and
a second pair agreed exactly, so it is a shared-host scheduling artefact of the
experiment, not an xdist defect.

### The timing decision stays inconclusive, on its own terms

The five matched warm pairs per interpreter are not produced. The serial arm no
longer runs in ordinary CI, so those pairs cannot be gathered from ordinary
activity, and issue #607 forbids manufacturing paid runs to obtain them. This
is reported as `inconclusive` rather than inferred from the one pair the
2026-12-10 addendum cites. That single pair still stands as a local
observation, but it is not five pairs and this record does not claim it is.

### Decision per arm

- **Serial consolidation (Stage 2A): deferred, unchanged.** No independent
  subset was established that would justify merging process boundaries, and the
  consolidation question is not what this addendum measured.
- **Selective xdist (Stage 2B): retained, with fidelity confirmed for two of
  the three batches and timing still open.** The three selected batches keep
  `PYTEST_PURE_WORKERS` and `--dist loadfile`. Full fidelity - collected
  multiset, outcomes, skips and xfails all equal - is confirmed for the
  `tests/test_ci_*` and `tests/behaviour` batches. For `cuprum/unittests` its
  node inventory agrees between two local collections, but worker-collection
  fidelity, outcome fidelity, skips and xfails all remain unresolved, for the
  reasons stated above. The timing criterion is unmet for all three. A reader
  should therefore treat the adoption as partially fidelity-justified and
  performance-unproven, not as fully evidenced.

### Owner, review and rollback

Owner: the repository maintainer. Review date: 2027-02-28, unchanged, or the
first ordinary default-branch run after the timing criterion can be met from
ordinary activity. Rollback is still one variable: `PYTEST_PURE_WORKERS=0`.

## Addendum, 2026-12-15: the three building unit modules leave the xdist batch

Issue #799 asked whether the three building modules, whose fresh-process driver
the 2026-12-10 addendum relaxed, actually contend. The 2026-12-14 addendum left
the unit batch's worker-collection and outcome fidelity open for CI and could
not measure outcomes locally: the experiment host was too loaded for a serial
unit session to finish. This addendum answers the narrower question #799 asked,
about the three modules alone, and it answers it from a comparison small enough
to complete on that same host.

The three modules named above now form `PYTEST_BUILDING_UNIT_TARGETS` and run
in one serial session of their own, at `-n 0`, deselected from the xdist batch.
The relaxation recorded on 2026-12-10 is withdrawn for them: they again run in
a fresh process, which is the decision driver's original requirement.

The rest of `cuprum/unittests`, and the `tests/test_ci_*` and
`tests/behaviour/*` batches, keep `PYTEST_PURE_WORKERS` and `loadfile`, so the
2026-12-14 addendum's decision per arm still stands for them. What changes is
the unit batch's scope: its unresolved worker-collection and outcome fidelity
now covers the build-free modules only. This addendum does not settle that
fidelity question, and does not claim to; it settles whether the three building
modules contend.

They contended, and the contention was a hard failure rather than a slowdown.
`loadfile` keeps a module's tests on one worker but does not keep a module to
itself, so two building modules can run at once. Neither passes a target
directory to `maturin`, so both stage their cdylib at the one path
`rust/target/maturin/lib_rust_backend_native.so`. Each build therefore deletes
or replaces the file the other is about to audit, and the loser fails while
reading its own wheel with
`Caused by: failed to open file
…/rust/target/maturin/lib_rust_backend_native.so: No such file or directory`.

The evidence is a controlled local comparison of the three modules alone,
alternating one serial run with one four-worker `loadfile` run:

- Six of six serial runs passed, 13 tests each.
- Three of six four-worker runs failed. `test_maturin_build.py` failed twice
  and `test_rust_pump_debug_abort.py` once, all three with the staging-path
  error above.

Each run was bounded by `-o timeout=0`, and no observing wrapper was placed in
front of Cargo, so the failures are the modules' own. The host is shared and
its load varied by an order of magnitude, so wall-clock times from these runs
are not evidence and are not quoted.

The CI record is weaker, and this record says so rather than implying
otherwise. Across 54 `Typecheck and test` legs sampled from the serial era, the
`load` era and the `loadfile` era, no leg failed in any of the three modules:
324 maturin passes, 54 pump passes, and 54 cargo-warning passes plus 270 skips
where the modern-stable toolchain was absent. The sample is biased toward green
runs, so the failing runs since 2026-12-10 were checked separately: their
`Typecheck and test` legs failed in `test_observe.py` and
`test_no_duplicate_module_definitions.py`, not in these modules.

Even so, that is a lower bound rather than a clean bill of health. The modules
capture their build's output and surface it only on failure, so a successful
build's lock-wait lines never reach the job log: not one
`Blocking waiting for file lock` line appears anywhere in the corpus, which is
absence of reporting rather than absence of waiting. A green CI history
therefore cannot show that concurrent builds were not contending; it can only
show that they did not both fail in the legs that ran.

Why the failure is rare in CI and reproducible locally is not settled, and this
record does not claim to know. The shortest defensible statement is that the
modules share a mutable staging path they do not coordinate on, that concurrent
access to it has been observed to fail three times in six, and that a fresh
process per module removes the shared access altogether.

Rollback is one variable: `PYTEST_BUILDING_UNIT_TARGETS=` (empty) leaves the
three modules in the `cuprum/unittests` glob, where the 2026-12-10 relaxation
applies again and `PYTEST_PURE_WORKERS` governs their worker count. That is the
state before this addendum, and it restores the race this record describes.

## References

- Issue #607, "Experiment: reduce pytest session churn and qualify selective
  xdist with CI evidence".
- [ExecPlan](../execplans/pytest-session-churn-and-selective-xdist.md).
- Issue #499 (default-suite collection gaps), issue #452 (a compiler-heavy test
  and its local timeout), issue #258 (native-boundary execution), issue #606
  (evidence format). These are related, not replaced.
- `pytest-xdist` documentation on session-scoped fixtures, which records that
  workers each collect and may each execute session fixtures. A session fixture
  is not automatically one-per-job.
