# Decide whether the compiler-invoking unit modules leave the xdist batch

This ExecPlan is a living document. The sections `Constraints`, `Tolerances`,
`Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS. Evidence collection is complete; the routing change and the
ADR addendum amendment are in progress.

## Purpose / big picture

Pull request #784 put the `cuprum/unittests` batch under `pytest-xdist` with
`-n 4 --dist loadfile`. `loadfile` keeps each module whole on one worker, but it
does not give a module a fresh process, and two building modules on different
workers can compile at the same time. Three modules in that batch invoke a
compiler when the Rust toolchain is present. ADR-0030's 2026-12-10 addendum
records this as a relaxation of the decision driver that a building module runs
in a fresh process, and defers the question to issue #799.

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
- [ ] Decide routing; edit `Makefile` and ADR-0030's addendum.
- [ ] Add or update the contract tests that hold the routing.
- [ ] Run the gates; push; open the draft PR.

## Surprises & discoveries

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

## Decision log

- **Decision:** measure by completion-to-completion gaps on one worker rather
  than by verbose start lines.
  **Rationale:** a serial `-v` run prints no start line at all, and an xdist run
  defers it. Reading the same quantity in both arms is the only way to compare
  them.

## Outcomes & retrospective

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
serial mode and deselects them from the xdist batch. That is verified by driving
the recipe with the stubbed `uv` from `tests/helpers/pytest_colour_gate.py` and
reading the recorded argv, following
`tests/test_ci_pure_batch_routing_contract.py`, and by asserting that the
deselection list and the selector agree.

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
