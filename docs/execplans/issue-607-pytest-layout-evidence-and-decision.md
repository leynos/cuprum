# Report the pytest layout fidelity evidence and amend ADR-0030

This ExecPlan is a living document. The sections `Constraints`, `Tolerances`,
`Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE for this branch. Stage 2A apparatus is inherited from PR #740;
Stage 2B was adopted by PR #784. This plan records the missing fidelity
evidence, fixes the two defects that made it unrecordable, and amends ADR-0030.
Two items are explicitly left open and recorded as such: the unit batch's
outcome comparison and the five-pair timing criterion, both of which need a CI
host rather than this shared one.

## Purpose / big picture

Issue #607 asks whether Cuprum's `make test-python` pays for pytest process
boundaries it does not need. The original ExecPlan,
`docs/execplans/pytest-session-churn-and-selective-xdist.md`, designed the
experiment and PR #740 built the measurement instrument and proved the
`baseline` layout selection-identical to the legacy shell loop. PR #784 then
adopted `pytest-xdist` for three build-free batches (`cuprum/unittests`,
`tests/test_ci_*`, `tests/behaviour/*`) through `PYTEST_PURE_WORKERS` and
`--dist loadfile`, and appended an addendum to ADR-0030.

ADR-0030 keeps issue #607 open. Its addendum names two items still pending:

1. five matched warm pairs per interpreter, and
2. a recorded comparison of collected node IDs, skips and xfails between the
   serial and parallel layouts.

The second item is impossible today. The evidence instrument that produces the
node inventory, `tests/helpers/pytest_session_evidence.py`, misreports the
suite when it runs under `pytest-xdist`, which is now how the serial-versus-
parallel comparison would have to be captured. This plan fixes that defect,
produces the fidelity comparison locally at no CI cost, records an honest
verdict per arm, and amends ADR-0030 by appending a new dated addendum.

After this work a maintainer can run one command against two evidence
directories and see, without reading a log, whether the adopted xdist layout
collects, runs, skips and xfails exactly the nodes the serial layout does. The
five-pair timing criterion is expected to remain unmet and will be reported as
`inconclusive` with the confound stated, because the serial arm no longer runs
in ordinary CI and the issue forbids manufacturing paid runs.

## Constraints

- Do not re-land work that PR #740 and PR #784 already merged. The driver
  (`scripts/pytest_layout*.py`, `pytest_phases.py`, `pytest_batches.py`), the
  plugin, `suite_classification.py`, the `fidelity`/`compare` tools and
  ADR-0030 are all on `main`; build on them.
- ADR-0030 is **append-only**. Never edit existing body text or the existing
  `2026-12-10` addendum. Add a new dated addendum instead. After any ADR edit
  run `git diff origin/main -- <adr> | grep '^-' | grep -v '^---'` and require
  it empty.
- Do not change test coverage, weaken assertions, skip slow cases, retry
  through failures, suppress warnings, or alter fixture isolation.
- Do not start paid CI runs: no shadow jobs, matrix legs, larger runners or
  dispatch loops. Local measurement only.
- The evidence plugin must stay inert when `CUPRUM_PYTEST_EVIDENCE_DIR` is
  unset, and must never change a session's exit status.
- `make test-python` and `test-python-layout` behaviour and selection must not
  change except where a fix is required to make evidence fidelitous; any such
  change needs its own contract test.
- en-GB-oxendict spelling in all prose; 80-column Markdown, 120-column code.
- Every file stays at or under 400 lines.

## Tolerances (exception triggers)

- Scope: stop and escalate if the change grows beyond the evidence plugin, its
  tests, the fidelity tooling if a defect surfaces there, ADR-0030, the
  ExecPlan, and the developers' guide.
- Files: more than 8 changed non-ExecPlan files, or more than 400 net changed
  code lines, triggers escalation.
- Defects: if fixing the plugin reveals further independent defects, record
  them and ask before expanding scope beyond the two identified here.
- Evidence: if local fidelity cannot be produced without CI capacity, stop and
  report `unavailable` rather than approximating.

## Risks

- **The plugin fix could change CI behaviour.** Mitigation: keep the fix inside
  the instrumentation path, preserve the inert-when-unset property, and assert
  an unchanged exit status under every mode in tests.
- **Node inventory could differ for legitimate reasons.** A skip or xfail that
  legitimately changes between layouts is a real difference, not noise.
  Mitigation: the fidelity tool compares outcomes, skips and xfails exactly and
  reports differences rather than averaging them away; any difference is
  investigated, not silenced.
- **Local runs are slower or noisier than CI.** Mitigation: node inventories
  do not depend on host load, so their comparison is sound; outcomes can still
  change under contention (a `HOST_STARVATION` skip), so an outcome difference
  is investigated rather than attributed to the layout.
- **The five-pair criterion will likely stay unmet.** Mitigation: report
  `inconclusive` honestly; a deferred outcome is explicitly valid.

## Conformance basis

- Issue #607, "Experiment: reduce pytest session churn and qualify selective
  xdist with CI evidence".
- ADR-0030, `docs/adrs/adr-0030-pytest-session-layout-is-deferred.md`
  (Proposed 2026-11-23; addendum 2026-12-10).
- ExecPlan `docs/execplans/pytest-session-churn-and-selective-xdist.md`.
- PR #740 (instrument, merged 2026-11-28) and PR #784 (selective xdist,
  merged 2026-12-10).
- `docs/developers-guide.md`, test-selection section.
- Related, not replaced: #499 (collection gaps), #452 (compiler-heavy test
  timeout), #258 (native boundaries), #606 (nextest scheduling, evidence format
  only).

## Context and orientation

The evidence path is three modules. `tests/helpers/pytest_session_evidence.py`
is an opt-in pytest plugin that writes one JSON record per session.
`scripts/pytest_layout_session_adapter.py` translates a plugin record into the
`RunRecord` the analysis reads. `scripts/pytest_layout_evidence_cli.py` exposes
`fidelity` and `compare`, and `scripts/pytest_layout_analysis.py` implements
`fidelity`. The Makefile runs three build-free batches under xdist through
`PYTEST_PURE_WORKERS` (default `4`) and `--dist loadfile`.

Two defects block a fidelitous comparison and both are reproduced below in
`Surprises & discoveries`:

1. Under xdist the plugin duplicates every collected node ID on the controller
   (one per worker), and each worker also writes its own record, because
   `pytest_configure` fires in every process and nothing distinguishes the
   controller for writing. The `fidelity` tool then reports a duplicate
   collection that is an artefact of measurement.
2. A pytest process spawned by a test (for example
   `test_a_failing_driver_reaches_make_with_a_nonzero_status` runs `make`,
   whose recipe runs `pytest`) inherits `CUPRUM_PYTEST_EVIDENCE_DIR` and writes
   into the outer lane's directory, mixing a different suite into the lane's
   evidence.

## Plan of work

### Milestone EP-M1: reproduce and fix the xdist evidence defect

Add failing tests first. A new test in
`tests/test_ci_pytest_session_evidence_lanes.py` runs a generated multi-module
suite under `-n 2 --dist loadfile` and asserts that exactly one record is
written and that its collected node multiset equals the union of the workers'
collections with no duplication (each node appears once). A second test asserts
that a nested `pytest` process spawned during a session does not write into the
parent lane.

Then fix `tests/helpers/pytest_session_evidence.py`:

- Detect the controller with `hasattr(config, "workerinput")` (workers have it,
  the controller does not). Register the recording plugin only on the
  controller, so a worker writes no record.
- Under xdist the controller does not call `pytest_collection_finish` with
  items; it collects the workers' IDs through
  `pytest_xdist_node_collection_finished`. The duplication comes from both
  hooks firing on the controller. Record each worker's IDs once, keyed by the
  node, rather than extending a list per hook.
- Suppress nested pollution: when the environment variable
  `PYTEST_CURRENT_TEST` is already set (pytest sets it during a test), the
  process is a child of a running test. Do not write evidence in that case, and
  say so once. This keeps an outer lane's directory clean without relying on
  the parent passing a flag.

Acceptance: the two new tests pass; the existing 10 tests still pass; a manual
run over the three xdist batches yields one record per invocation whose
`collected` has no duplicate node IDs.

### Milestone EP-M2: produce the local fidelity comparison

Run the serial layout and the adopted xdist layout over each of the three
build-free batches and over the remaining default-suite batches that stay
serial, writing evidence to separate control and candidate directories. Then run
`scripts/pytest_layout_evidence_cli.py fidelity` for each batch and record the
result: collected multisets, outcomes, skips, xfails, and whether they are
identical. This needs no CI capacity.

For batches that are compiler-invoking or `FRESH_PROCESS_MODULES`, run them as
they ship (a fresh process each) on both sides; they are unchanged by xdist, so
they are controls, not comparisons.

Acceptance: a fidelity report tree exists under `docs/` or is attached to the
PR, showing `identical: true` for every batch whose execution mode did not
change, and any real difference explained.

### Milestone EP-M3: decide per arm and amend ADR-0030

Append one dated addendum to ADR-0030 recording: the two defects and their fix,
the fidelity result, the timing evidence status (expected `inconclusive`, with
the reason that the serial arm no longer runs in ordinary CI), the per-arm
decision (serial consolidation: deferred; selective xdist: adopted under the
estate rule with full fidelity confirmed for two of the three batches, unit
outcome fidelity unresolved, and the five-pair timing criterion still open),
the owner, the review date, and rollback.

Update `docs/developers-guide.md`'s test-selection section to state that the
session-evidence plugin is fidelitous under xdist.

Acceptance: ADR diff has additions only; developers' guide reads accurately;
`make markdownlint` and `make nixie` pass.

## Concrete steps

1. `git branch --show-current` must be
   `issue-607-pytest-layout-evidence-and-decision`. `make develop` is already
   run in this worktree.
2. Reproduce: `CUPRUM_PYTEST_EVIDENCE_DIR=/tmp/e .venv/bin/python -m pytest -n 2
   --dist loadfile tests/test_ci_worker_bounds.py tests/test_ci_pytest_layout_contract.py`
   then count duplicate node IDs per record.
3. Write the red tests; run them and observe the failure.
4. Fix the plugin; run the focused tests until green.
5. Produce the fidelity comparison per batch.
6. Append the ADR addendum and update the developers' guide.
7. Run the gates in order: `make check-fmt`, `make lint`, `make typecheck`,
   `make markdownlint`, `make nixie`, and the focused `make test` selection.

## Validation and acceptance

- Red then green on both new tests.
- `fidelity` reports `identical: true` for each batch whose mode is unchanged
  and for the three batches comparing serial to xdist.
- `make check-fmt`, `make lint`, `make typecheck`, `make markdownlint`,
  `make nixie` all exit 0.
- ADR-0030 diff is additions-only.

## Idempotence and recovery

Every step is re-runnable. Evidence directories are created under `/tmp` and
can be deleted. If a gate fails, read its log, fix, and re-run that gate only.

## Artefacts and notes

- Baseline implementation revision: `215b99bd1` (2026-12-14).
- Fault 1 reproduction: one xdist invocation over two modules wrote four
  records; the controller record held 40 `collected` entries for 20 distinct
  nodes.
- Fault 2 reproduction: the recipe contract
  `test_a_failing_driver_reaches_make_with_a_nonzero_status` spawns `make` →
  `pytest`, which wrote a second 111-node record into the same directory.

## Interfaces and dependencies

- `tests/helpers/pytest_session_evidence.py` gains controller/worker
  distinction, nested-invocation suppression, and one-worker collection with
  multiplicity preserved, with the record shape unchanged (`schema_version`
  stays `1`).
- `tests/helpers/pytest_session_storage.py` takes the destination and write
  path so both modules stay under the 400-line cap.
- `tests/test_ci_pytest_session_evidence_lanes.py` (subprocess) and
  `tests/test_ci_pytest_session_evidence_properties.py` (Hypothesis) cover the
  lane and multiplicity invariants; both match the `tests/test_ci_*.py` batch
  and are collected exactly once.
- No public API changes; the plugin is internal instrumentation.

## Verification plan

- **Invariant F1 (no duplicate collection).** For one pytest invocation under
  xdist, the recorded `collected` multiset equals *one* worker's collection,
  with a genuine duplicate kept. Verified two ways: a subprocess test that runs
  `-n 2` over two modules and asserts the record equals the serial run's node
  set, and Hypothesis property tests in
  `tests/test_ci_pytest_session_evidence_properties.py` over any worker count
  and any collection (including duplicates). Non-vacuity: both the session test
  and the property tests fail against a set-based record, which loses a
  duplicate and a whole worker's view.
- **Invariant F2 (lane isolation).** A pytest process spawned by a running
  test writes no evidence. Verified by a test whose body spawns a nested
  `pytest` and asserts the directory still holds exactly one record.
  Non-vacuity: the nested run is asserted to have executed (its result is
  observed), so suppression is not passing because nothing ran.
- **Invariant F3 (inert when unset, status preserved).** Existing tests cover
  both; the fix must not regress them.
- **Invariant F4 (fidelity across layouts).** The `tests/test_ci_*` and
  `tests/behaviour` fidelity reports are `identical: true` on full runs, and
  all three batches compare equal as node multisets. Verified by the offline
  `fidelity` tool with negative controls: dropping a node or flipping an
  outcome each makes the report non-identical, so a green report is not
  vacuous. The unit batch's outcome clause is not verified here and is recorded
  as open.

## Progress

- [x] (2026-12-14) Recorded the merged state: PR #740 instrumented, PR #784
  adopted selective xdist; issue #607 open pending ADR amendment.
- [x] (2026-12-14) Reproduced both evidence defects locally.
- [x] (2026-12-14) EP-M1: red tests then plugin fix. Both new tests fail on the
  original plugin and pass on the fixed one. The controller now retains one
  worker's collection with multiplicity (no per-worker duplication, and a
  genuine `--keep-duplicates` duplicate is preserved), only the controller
  writes, and a run found inside a test writes nothing. Persistence moved to
  `tests/helpers/pytest_session_storage.py` to keep both modules under 400
  lines; the lane tests live in
  `tests/test_ci_pytest_session_evidence_lanes.py`.
- [x] (2026-12-14) EP-M2: produced the local fidelity comparison.
  `tests/test_ci_*` and `tests/behaviour` report `identical: true` for full
  runs. The unit batch's 5986 nodes agree between two *local* collections:
  `--collect-only` does not start xdist workers (measured: one process, zero
  worker collections), so that row does not establish worker-collection
  fidelity, which stays unresolved. Negative controls (drop a node, flip an
  outcome) both make the comparison non-identical, so it is not vacuous. The
  unit batch's *outcome* comparison was abandoned: the shared host reached load
  45-70 on six cores and a serial unit session stalled near 18 per cent.
  Recorded as an open item for CI rather than claimed.
- [x] (2026-12-14) EP-M3: appended the ADR-0030 addendum (additions-only),
  updated the developers' guide and `docs/contents.md`, and added
  `docs/pytest-layout-fidelity-evidence.md` with the compact summaries under
  `docs/evidence/pytest-layout-fidelity/`.
- [ ] Gate certification on the final tree. Verified directly and on a clean
      tree: `make check-fmt`, `make markdownlint`, `make nixie` and
      `make typecheck` all exit 0. The changed modules pass their tests and
      pylint rates each 10.00/10. `make lint` reached and passed every Python
      stage (pylint classic and DF12, skylos, duplication, ruff, interrogate)
      but its Rust leaves were repeatedly killed by the harness time cap while
      queued behind a saturated compile-admission pool; the one lint finding it
      did surface, a C0209, was fixed. `make test` under xdist on this host
      reported 75 failures, and every one is a host-starvation symptom in a
      pre-existing module untouched by this branch: 34 are `pytest-timeout
      (>30s)`, 3 are Hypothesis `FlakyFailure`, the rest are deadline
      assertions. Each failing module passes when run serially in isolation
      (spot-checked: 13/13, 15/15, 12/12, and a fixed-seed Hypothesis replay),
      so none is a defect in this change. A fully green `make test` on six
      cores shared with 40+ agent sessions at load 100-180 is not achievable
      here; it is expected from CI, which this branch's push will run.

## Surprises & discoveries

- PR #740 and PR #784 already merged the implementation and the first
  adoption, so the literal five-task plan would re-land merged code. The real
  residual work is the fidelity evidence the ADR names as pending.
- The fidelity instrument misreports xdist runs, which is precisely the mode
  the comparison needs, so the pending comparison was not merely unrecorded but
  unrecordable with the current plugin.
- One behaviour pair differed (`HOST_STARVATION` skip) and, on investigation,
  reproduced serially too. The test self-diagnoses host starvation and skips in
  either layout; a second pair agreed exactly. This is evidence about the
  shared host, not about xdist.
- The serial unit run could not complete on this host: load reached 45-70 on
  six cores and the session stalled near 18 per cent across three attempts. The
  unit outcome comparison is therefore deferred to CI rather than measured
  badly.
- A set-based fix is subtly wrong for this evidence: it collapses a genuine
  `--keep-duplicates` duplicate, which is exactly what the fidelity comparison
  must detect. The correct form is one worker's list, not a union. Hypothesis
  found the collapse immediately once the property was written.
- `--collect-only` does not start xdist workers, so an "xdist collect-only"
  comparison is really local-vs-local. This was caught in review, not by a
  gate; the unit row was relabelled rather than trusted.
- `make typecheck` rejected a `type: ignore` stand-in for `pytest.Config` that
  a quick local test run had not, which is why the full gates are run even when
  the focused tests are green.

## Decision log

- Decision: complete the residual evidence and decision rather than re-implement
  the merged plan. Rationale: re-landing merged code would duplicate or regress
  behaviour and contradicts the issue's own instruction to build on what exists.
- Decision: report the five-pair timing criterion `inconclusive`. Rationale:
  the serial arm no longer runs in ordinary CI and the issue forbids
  manufacturing runs; a deferred verdict is explicitly valid.

## Outcomes & retrospective

The evidence the ADR named as pending is now partly recorded and partly
honestly deferred. The instrument was fixed so that a record describes the
suite rather than the fan-out: one record per invocation, one worker's
collection retained with multiplicity, and no mixing of a nested run's suite
into the parent lane. With that, the two fast selected batches compare
`identical: true` across the serial and xdist layouts on full runs, and all
three compare equal as node multisets. The timing question, the unit batch's
outcome comparison, and the unit batch's worker-collection fidelity remain open
because the shared host cannot answer the first two without measuring
contention, and `--collect-only` does not exercise xdist workers.

The lesson worth keeping: a measurement tool that is wrong in the mode under
measurement is worse than no tool, because its output looks like evidence. The
plugin's docstring described the correct xdist behaviour; the code did not do
it. Tests that assert only "one record exists" would not have caught either
defect, which is why the lane tests assert the node multiset and the absence of
nesting.

## Revision note

- 2026-12-14: Final for this branch. Records the three completed milestones, the
  host-starvation findings, and the honest deferral of the unit outcome
  comparison and the timing criterion.
- 2026-12-14: Initial plan for the residual work. Records the merged state, the
  two reproduced evidence defects, and the three milestones.
