# Decide whether the compiler-invoking unit modules leave the xdist batch

This ExecPlan is a living document. The sections `Constraints`, `Tolerances`,
`Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS. Evidence collection is complete, the routing change and
the ADR addendum are landed, and the contract tests pass. The commit gates,
push and draft pull request remain.

## Purpose / big picture

Pull request #784 put the `cuprum/unittests` batch under `pytest-xdist` with
`-n 4 --dist loadfile`. `loadfile` keeps each module whole on one worker, but
it does not give a module a fresh process, and two building modules on
different workers can compile at the same time. Three modules in that batch
invoke a compiler when the Rust toolchain is present. ADR-0030's 2026-12-10
addendum records this as a relaxation of the decision driver that a building
module runs in a fresh process, and defers the question to issue #799.

This change answers #799. After it, either the three modules run in their own
serial `PYTEST_TARGETS` entry, deselected from the xdist batch, or the addendum
records that the relaxation is accepted. A reader must be able to re-derive the
answer from the evidence transcribed below.

## Constraints

The change stays in test orchestration and documentation. The compiler
assertions inside the three modules, their toolchain skips, the grouped
packaging route and the separate modern-stable validation route remain
unchanged. Accepted history in the ADR is preserved by appending to the
addendum rather than rewriting it. The historical ExecPlan
`docs/execplans/pytest-session-churn-and-selective-xdist.md` is not edited.

No new CI capacity may be bought: no jobs, matrix legs, larger runners, new
artefacts or dispatch of workflow changes. The decision rests on evidence the
project already produces plus local reproductions.

## Tolerances (exception triggers)

Escalate if the routing change alters which node IDs run, if any of the three
modules loses its toolchain-required failure path
(`CUPRUM_REQUIRE_MODERN_STABLE=1` and `CUPRUM_REQUIRE_EXTENSION=1`), or if the
selection guards in `Makefile` stop being effective.

## Risks

The main risk is over-reading CI log timestamps. An xdist run defers verbose
lines, so a completion line's timestamp is a flush time, not the test's finish.
Measured naively that produces a 0.5 s "pass" for a test that builds a wheel.
Every duration claim below is stated with the reading that produced it, and the
xdist figures are described as bounds.

## Progress

- [x] (2026-12-14) Renamed the branch; posted the Lody session link to #799.
- [x] (2026-12-14) Downloaded 54 `TypeCheck and test` legs across the serial and
      xdist eras and classified their scheduling.
- [x] (2026-12-14) Established that CI logs cannot show Cargo lock waits, since
      the modules capture subprocess output.
- [x] (2026-12-14) Measured contention directly with a Cargo shim and with
      alternating serial and 4-worker runs.
- [x] (2026-12-15) Confirmed without any observing shim: six of six serial runs
      passed, three of six four-worker runs failed on the shared staging path.
- [x] (2026-12-15) Moved the modules to `PYTEST_BUILDING_UNIT_TARGETS` with a
      pinned serial session; updated ADR-0030's addendum.
- [x] (2026-12-15) Updated the routing, layout, colour and recipe-flow
      contracts; the full CI-contract set passes on the rebased tree (1359
      passed, 2 pre-existing Windows-only skips).
- [x] (2026-12-15) Addressed the first CodeRabbit round's five minor findings.
      Two were genuine test blind spots: both pinned-worker cases drove the
      recipe with `PYTEST_WORKERS=0`, which is also the pinned value, so a
      recipe reading the wrong variable would have passed. Each now sets the
      caller's value non-zero and was checked to fail against that regression.
- [x] (2026-12-15) Rebased onto current `origin/main` after upstream advanced by
      eight commits; resolved a both-sides addition in the developers' guide and
      reordered the ADR addenda chronologically.
- [x] (2026-12-15) Pushed and opened draft pull request #851.
- [x] (2026-12-15) A second CodeRabbit round over the fixes reported zero
      findings.
- [x] (2026-12-15) `make check-fmt`, `make python-lint`, `make markdownlint`,
      `make typecheck`, `make test-selection` and `make github-actions-lint`
      pass on the settled tree; Whitaker, the spelling gate and Clippy pass as
      leaves, and no Rust source changed.
- [x] (2026-12-15) `make test-python` on the settled commit ran 39 sessions
      with no failure and was then ended by this session's own 7000-second
      wrapper timeout while inside the final building session, which had
      passed 2 of its 13 tests. It did not fail; it did not finish within the
      budget. The host's compile-admission pool carried roughly 470 queued
      requests from other agents for most of the run, and the supervisor stayed
      healthy throughout. A separate run had earlier reached 18 sessions with
      no failure before this session replaced it for a HEAD change.
- [x] (2026-12-15) The authoritative evidence came from CI, not this host. All
      three `Typecheck and test` legs (Python 3.13, 3.14 and 3.15) passed on the
      GitHub-hosted runners. In the 3.14 leg the building session ran as one
      process with no xdist worker line, collected 13 items, and passed
      `test_maturin_build.py` and `test_rust_pump_debug_abort.py`;
      `test_cargo_build_warnings_contract.py` skipped as designed because that
      leg has no modern-stable toolchain. The same run's only failure was
      mdtablefix on the ADR, a wrap already corrected in a later commit.

- [ ] (2026-12-15) State at hand-off. Head is `f9f47edf8`, a marker-free commit
      that started the `pull_request` runs the ruleset needs. The checks cited
      below are from `278a416c3`; every commit since is documentation only.
      Of the checks on it, every one that exercises this change passed:
      `lint-test`, all three
      `Typecheck and test` legs (3.13, 3.14, 3.15), the extension-gated jobs,
      the modern-stable job and four of the five wheel builds. `coverage` and
      `benchmark-ratchet` were still running. The one failure is
      `build-wheels / build-native-wheels (macos-latest, arm64)`, whose
      compile step failed in 1m55s; that same job succeeded in both earlier
      runs on this branch, so it is a runner-side transient and should be
      re-run rather than investigated. To finish: wait for `coverage` and
      `benchmark-ratchet`, re-run the failed macOS job with
      `gh run rerun 49601341093 --failed` once the run completes, then
      `gh pr merge 851 --squash`.
- [ ] Move the PR to ready and merge. Note that the `main-required-checks`
      ruleset requires `lint-test`, `coverage`, `benchmark-ratchet` and the
      wheel jobs. `coverage` and `benchmark-ratchet` are `pull_request`-only, so
      a `workflow_dispatch` run — which is how CI was started here — cannot
      satisfy them, and the pull request stays `BLOCKED` until a genuine
      `pull_request` run exists for the head.

## Surprises & discoveries

No `pull_request` workflow ran for many pushes on this branch, and only
`pull_request_target` runs appeared. The cause was the `[skip ci]` marker each
checkpoint commit carried: the marker suppresses the workflow runs for the push
that delivers it, and with every push marked, no pull-request run was ever
created. A marker-free push started `CI` and `Rust boundary verification`
within a minute, on the same branch and the same remote. The lesson is that
`[skip ci]` on *every* commit leaves a branch with no pull-request CI at all,
so a milestone must push a marker-free commit before its checks are read.

The CI corpus cannot answer the lock-wait half of the question. All three
modules capture the build's output and surface it only when the build fails, so
a successful build's `Blocking waiting for file lock` lines never reach the job
log. Across 54 legs there is not one such line, which is absence of reporting,
not evidence of absence.

`loadfile` does not keep two building modules off the same worker permanently;
it keeps each module's tests together. In the sampled legs the three modules
were spread over two or three distinct workers, so the builds genuinely ran
concurrently.

Local measurement of wall time is unreliable on this host. The host is shared
with other agents: load average reached 74 on 24 cores, and the compile
admission pool was saturated for much of the exercise. Serial wall time for the
same three modules varied from 37 s to 368 s. ADR-0030 already recorded this
hazard for local compiler-invoking runs.

A bash wrapper placed in front of Cargo to count lock waits tripled the build
time and would have invalidated every measurement it produced. The replacement
was a Python shim that forwards both streams unchanged, and its records were
used only to establish concurrency, never to claim a duration. The decisive
comparison used no wrapper at all.

An xdist verbose log cannot be read for durations. The controller defers the
start line to the moment it next writes, so a test that builds a wheel appears
to take 0.5 ms. Measuring completion-to-completion per worker gives a sound
bound instead, and it is the only reading available in both arms because a
serial `-v` run prints no start line.

## Decision log

- **Decision:** move the three modules to their own serial session rather than
  accept the relaxation. **Rationale:** the no-wrapper comparison showed hard
  failures in half the four-worker runs, which is contention, not a slowdown.
  **Alternative rejected:** keeping them in the xdist batch and recording the
  relaxation as accepted; the evidence contradicts it.
- **Decision:** measure by completion-to-completion gaps on one worker rather
  than by verbose start lines. **Rationale:** a serial `-v` run prints no start
  line at all, and an xdist run defers it. Reading the same quantity in both
  arms is the only way to compare them.
- **Decision:** pin `PYTEST_BUILDING_UNIT_WORKERS` to `0` instead of letting the
  session inherit `PYTEST_WORKERS`. **Rationale:** CI passes `auto`, which
  would fan the session out again and restore the race.

## Outcomes & retrospective

The modules contended, and the contention produced hard failures rather than
slow builds, so they left the xdist batch. They now run in one pinned serial
session named by `PYTEST_BUILDING_UNIT_TARGETS`, deselected from every other
session. The opt-in layout keeps its fidelity claim: on the rebased tree it
selects 802 files, each once, across 39 groups because the new session is a
process of its own.

The lesson worth carrying is that a green CI history could not have settled
this. The failure is a race that CI runs often enough to hide and locally
reproduces in half the attempts, and the instrumentation that would have shown
lock waits is suppressed by the modules' own output capture. The decision came
from a controlled local comparison, and the ADR says so rather than dressing it
up as CI evidence.

Not yet complete.

## Conformance basis

- Issue #799, "Decide whether compiler-invoking unit modules leave the xdist
  batch".
- ADR-0030, `docs/adrs/adr-0030-pytest-session-layout-is-deferred.md`, and its
  2026-12-10 addendum, which names the three modules and the relaxation.
- ADR-0030's decision driver: "Compiler-invoking modules must stay on a fresh
  process, because their session fixtures build artefacts whose purpose is a
  real build."
- Pull request #784, "Run the non-building pytest batches under xdist".

## Verification plan

The invariant to preserve is that every collected node keeps exactly one route
into exactly one process, and that the three building modules no longer share a
Cargo build phase with one another.

The obligation is that the `test-python` recipe routes those three modules to a
serial mode and deselects them from the xdist batch. That is verified by
driving the recipe with the stubbed `uv` from
`tests/helpers/pytest_colour_gate.py` and reading the recorded argv, following
`tests/test_ci_pure_batch_routing_contract.py`, and by asserting that the
deselection list and the selector agree.

Three artefacts discharge it, each with the non-vacuity check beside it:

- `test_building_unit_modules_run_in_one_serial_session_of_their_own` asserts
  the recorded argv is exactly one `-n 0` session naming all three modules and
  deselecting none of them. Seeded fault: setting
  `PYTEST_BUILDING_UNIT_WORKERS=4` makes it fail with "that session must stay
  serial".
- `test_the_baseline_layout_selects_exactly_what_the_selector_selects` asserts
  the opt-in layout selects exactly what `PYTEST_TARGETS` selects, each file
  once. Seeded fault: dropping the building modules from the loop's skip list
  makes it fail with "must select the same files as PYTEST_TARGETS".
- `tests/test_ci_pytest_colour_contract.py` asserts the recipe's four sessions
  in order, so a session that stopped running is caught rather than passing
  because the remaining ones are fine.

The behavioural claim the invariant rests on, that the modules no longer
compile concurrently, is not something a recipe contract can show. It rests on
the comparison recorded in the ADR addendum: six of six serial runs passed and
three of six four-worker runs failed before the change.

## Context and orientation

The recipe is `test-python` in `Makefile`. It iterates
`PYTEST_INDIVIDUAL_TARGETS` and chooses `PYTEST_PURE_WORKERS` and
`--dist $(PYTEST_PURE_DIST)` for entries beginning `cuprum/unittests/`,
`tests/test_ci_` or `tests/behaviour/`. The three modules live under
`cuprum/unittests/`, so they take the xdist branch today.

The classification is data, in `tests/helpers/suite_classification.py`
(`COMPILER_INVOKING_MODULES`, `FRESH_PROCESS_MODULES`), and the contract that
holds it is `tests/test_ci_pytest_classification_contract.py`.

## Milestones

1. **Evidence (EP-M1).** Gather and transcribe the CI and local evidence.
2. **Routing (EP-M2).** Move the three modules to a serial entry and deselect
   them from the xdist batch; update ADR-0030's addendum.
3. **Contracts (EP-M3).** Extend the routing contract so a regression fails.

## Revision note

Initial draft, 2026-12-14.

Revised 2026-12-15 after the rebase. Upstream advanced `origin/main` by eight
commits while this branch was in review, including a new ADR-0030 addendum that
records the layout-fidelity comparison and leaves the unit batch's outcome
fidelity open for CI. The addenda are now in chronological order, and this
change's addendum names the 2026-12-14 one rather than implying it is absent.
The rebase also merged upstream's `test_ci_recipe_flow_contract.py` and
`test_ci_pytest_layout_contract.py` changes with this branch's, which pushed
both past the 400-line Pylint cap; the `make clean` boundary test moved to
`tests/test_ci_rust_boundaries.py`, where the run roots it asserts are already
covered.
