# Investigate import-time cost growth between beta2 and beta3

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS. Issue: <https://github.com/leynos/cuprum/issues/823>.

Branch: `issue-823-investigate-import-time-cost-growth-between-beta2-and-beta3`.

## Purpose / big picture

`import cuprum` is a fixed cost every one-shot caller pays: a command shim, a
script that runs a single quick command through `run_sync`, and every pytest
collection. Between the 0.2.0 beta2 and beta3 releases that cost grew: a bare
`import cuprum` loads 159 `cuprum.*` modules in beta2 and 221 in beta3, and the
downstream Polythene and CmdMox adoption reports both trace real per-process
latency to the import rather than to the launch.

The issue hypothesized that the eager re-exports in `cuprum/__init__.py` are
the cause and proposed deferring them behind a module-level `__getattr__`. This
plan does not accept that hypothesis on inspection. It first *attributes* the
delta with an import graph and an import-time profile, then keeps a
lazily-loaded facade only if the profile supports it and it produces a material
improvement. If it does not, the plan records the measured startup cost and its
attribution so a downstream author can budget for it.

## Constraints

- C1. Do not attribute the delta from module counts alone. Every claim about
  which family costs what must rest on `-X importtime` or an import graph.
- C2. Preserve import-cycle boundaries and the runtime imports that public
  annotations need: `cuprum/sh/safe_cmd.py` deliberately omits
  `from __future__ import annotations` because `typing.get_type_hints`
  evaluates its public signatures, so every name those signatures use is a
  genuine runtime import. A naive `TYPE_CHECKING` move breaks the contract that
  `test_execution_method_type_hints_resolve_at_runtime` pins.
- C3. Any lazy facade preserves the public surface exactly: every name in
  `__all__` resolves, resolves to the same object identity as its defining
  module, and an unknown name raises `AttributeError`. `dir()`,
  `from cuprum import X`, and `import cuprum; cuprum.X` must all behave as they
  do today.
- C4. No Rust, native-extension, dependency, or packaging-metadata change.
- C5. Ordinary CI tests assert import *state* (which names resolve, and by
  identity), never timing. Timing claims live in the benchmark harness and the
  investigation record, not in the commit gates.
- C6. Module files stay under the 400-line cap `AGENTS.md` sets; the Pylint gate
  enforces it for `benchmarks/` and production sources.
- C7. Every quality gate passes before each commit: `make check-fmt`,
  `make typecheck`, `make lint`, `make test`, and for Markdown
  `make markdownlint` and `make nixie`.

## Tolerances (exception triggers)

- Scope: stop and escalate if a lazy facade requires touching more than
  `cuprum/__init__.py` plus its tests and documentation.
- Contract: stop if any existing test's *assertions* must change to keep the
  public surface intact.
- Measurement: stop if the achievable improvement, measured interleaved against
  the same tree, is not material (taken here as a double-digit percentage of
  the one-shot `import cuprum` cost), and choose the documentation outcome
  instead.
- Iterations: stop if a red gate cannot be made green within three attempts
  without breaching another tolerance.

## Progress

- [x] (2026-12-14) Branch renamed; Lody session titled; issue linked.
- [x] (2026-12-14) Reconnaissance of `cuprum/__init__.py` and the families the
  issue names.
- [x] (2026-12-14) Built the reproducible driver
  `benchmarks/import_time_benchmark.py` (sampling, models and reporting split
  for the line cap) with tests, a Make target and a README section.
- [x] (2026-12-14) Attribution with `-X importtime` and an import graph;
  recorded under `Surprises & discoveries` and in
  `docs/profiling/issue-823-import-time/`.
- [x] (2026-12-14) Decision gate evaluated; D4 selects the lazy facade and
  records the run-path closure as the primary follow-up finding.
- [x] (2026-12-14) Lazy `cuprum/__init__.py` and `cuprum/_exports.py`
  implemented; `test_public_api_lazy_exports.py` pins the contract.
- [x] (2026-12-14) Measured: 221 modules / 183.8 ms -> 2 modules / 6.5 ms for a
  bare import, interleaved against beta3.
- [x] (2026-12-14) Developers' guide section on the facade and its measured
  limits; ExecPlan indexed in `docs/contents.md`.
- [x] (2026-12-14) First CodeRabbit `--agent` pass: six findings, all fixed
  (deadline, output bound, relative-root resolution, duplicate statements,
  submodule-order test, interleaving-order test).
- [x] (2026-12-14) CodeScene delta: three complexity findings, refactored to
  clean (`_interleaved_samples`, `_type_checking_imports`,
  `_is_type_checking_guard`).
- [x] (2026-12-14) First full hosted CI run exposed two deterministic defects,
  both fixed: the native-wheel snapshot was missing `cuprum/_exports.py`, and
  `interrogate` fell to 99.9% for an undocumented nested test stub.
- [ ] Full local gates (`check-fmt`, `typecheck`, `lint`, `test`,
  `markdownlint`, `nixie`) on the final head, then a full hosted CI run.
- [ ] CodeRabbit formal review and merge.

## Surprises & discoveries

The issue's hypothesis is *not* what the profile shows. The measurements below
were taken on CPython 3.13.13 by extracting each release with `git archive` (so
no wheel and no developer install can shadow the tree) and counting
`sys.modules` after a bare `import cuprum`, with timings from
`benchmarks/import_time_benchmark.py`.

- A bare `import cuprum` reaches the identical module set as `import cuprum.sh`:
  importing any submodule runs the package `__init__` first, and the 221
  modules are the transitive closure of `cuprum.sh`, not of
  `cuprum/__init__.py` alone.
- The *entire* contract of `cuprum.builders` — the class the closure is meant to
  avoid — is inside the same closure: on the shipped beta3 tree both
  `import cuprum` and `import cuprum.builders` reach 221 modules, so importing
  the builder adds nothing the bare import did not already load. An earlier
  draft of this plan quoted 214 for the builder import; that figure does not
  reproduce on the shipped tree and is removed rather than reconciled.
- With an empty `__init__.py` (so the package facade imports nothing), an
  `import cuprum.sh` reaches **209** modules, against 221 with the facade in
  place, so the facade currently contributes **12** modules to that path. The
  same measurement on beta2 puts the facade's contribution there at 11 (159 −
  148). The facade's contribution therefore *grew* by **1** module between
  beta2 and beta3; it accounts for 1 of the 62 extra modules, not 12. The
  12-module figure is the facade's current cost, and the saving on the
  `cuprum.sh` path from deferring it. On the bare `import cuprum` path — no
  `cuprum.sh` — the saving is the entire closure, as the Outcomes table records.
- Deferring every heavy-family re-export in `cuprum/sh/__init__.py` *and*
  `cuprum/__init__.py`, with the `SafeCmd` mixins left intact, still reaches
  **209** modules. The heavy families enter through `cuprum.sh.safe_cmd`'s
  mixin bases (`_OwnedStart`, `_OwnedBytesStart`, `_DetachedLaunchEntryPoints`)
  and through ordinary internal imports (`_command_internals`,
  `_subprocess_execution`, `_streams`, `_pipeline_internals`,
  `_process_lifecycle`, `_bounded_encoding`). Beta2's own floor was **148**.

  `attribution_probe.sh` in the evidence directory reproduces these counts. Its
  conditions are cumulative — it mutates one tree and measures after each
  change — so stubbing the three mixin modules drops beta3 to **206** *with the
  facade already emptied*, and removing the bases from `SafeCmd` altogether
  further drops it to **204** with both earlier changes retained. Deferring
  `cuprum/sh/__init__.py` and `cuprum/sinks/__init__.py` as well as stubbing
  the mixins took the count to **183**, again cumulatively; that figure belongs
  to the combined experiment, not to the mixins alone.

  Because the facades stay eager in the 206 and 204 rows, those counts cannot
  be attributed to the mixins and internal imports exclusively: the eager
  `cuprum/sh/__init__.py` and `cuprum/sinks/__init__.py` remain in the closure
  for every row. The probe therefore bounds the mixin contribution rather than
  partitioning the closure, and the attribution to "the run path" rests on the
  import graph and the `-X importtime` profiles, not on these counts alone.
- A separate, unrelated cross-family edge exists:
  `cuprum._process_handle_errors` imports `cuprum.byte_streams` purely for
  `StreamClosure`, and `cuprum._bounded_encoding` imports
  `cuprum.capture_policy`; both pull a "family" the issue says a plain run
  never touches into the closure of a plain run.

The experiment that measured the *whole* lazy facade in one go (a full PEP 562
`__init__`, a deferred `cuprum/sh/__init__.py`, a lazy
`cuprum/sinks/__init__.py` and stubbed mixins) reached 183 modules and
`import cuprum` in the low single digits of milliseconds, but the
`from cuprum import Program, ProgramCatalogue, sh` shape that every one-shot
caller writes still pays the full `cuprum.sh` closure. So the laziest possible
`__init__` makes a bare `import cuprum` cheap while leaving the realistic path
unchanged.

## Decision log

- D1 (2026-12-14): measure before deciding. The issue's "Hypothesis, not a
  confirmed cause" is treated as a hypothesis. The driver and the import graph
  are the evidence, not the module count alone.
- D2 (2026-12-14): the driver asserts no threshold. A measurement establishes a
  number; a human decides. This keeps the gate honest on a loaded host, where a
  wall-clock threshold is flaky.
- D3 (2026-12-14, historical): a lazy `__init__.py` alone is **not** material
  *on the `cuprum.sh` import path*. There, deferring `cuprum/__init__.py`'s
  re-exports removes about 12 of 221 modules, because the closure of
  `cuprum.sh` dominates. The remaining decision was between (a) a scoped
  structural change (deferring the mixins and the two cross-family edges) and
  (b) documenting the measured cost. The bare `import cuprum` path, where no
  `cuprum.sh` is imported, is a separate case: there the lazy facade removes
  the whole closure, which is why D4 still delivers it. Recorded at the
  decision gate below.

## Decision gate

The gate was evaluated on 2026-12-14 with the driver, interleaving every sample
between roots on one pinned CPython 3.13.13:

| variant                               | `import cuprum` modules | `import cuprum` min | `... import sh` min |
| ------------------------------------- | ----------------------- | ------------------- | ------------------- |
| beta3 (baseline)                      | 221                     | 178.9 ms            | 149.2 ms            |
| `__init__` fully lazy (bare import)   | 1                       | 6.8 ms              | —                   |
| combined experiment (`... import sh`) | 183                     | —                   | 194.2 ms            |

The 183 row is the **combined** experiment, not a lazy `__init__` alone: it
also deferred `cuprum/sh/__init__.py` and `cuprum/sinks/__init__.py` and
stubbed the `SafeCmd` mixins. Attributing it to the package facade would claim
for one change what three produced.

Two facts decide it. First, a bare `import cuprum` collapses to a couple of
modules and single-digit milliseconds under a lazy `__init__`, so the change is
real for a caller that imports the package and touches nothing. It is *not* a
claim about a caller that reaches the catalogue: resolving `ProgramCatalogue`
runs `__getattr__`, which imports `cuprum.catalogue`, so that path still pays
for the catalogue's own closure. Second, the
`from cuprum import Program, ProgramCatalogue, sh` shape — the one every
one-shot command shim and the README's own example write — still loads the whole
`cuprum.sh` closure: 183 modules in the combined experiment (a lazy `__init__`
plus deferred `cuprum/sh` and `cuprum/sinks` facades and stubbed mixins), and
its measured time there is indistinguishable from beta3's 221 modules on a
loaded host. The cost is in the run path, not in the package facade.

- D4 (2026-12-14): implement the lazy `cuprum/__init__.py` (issue Task 2). It is
  the change the issue asked for, it is compatible (every name still resolves
  by identity), and it removes the facade's ~12-module contribution and the
  cost of importing the package without touching it. It is *not* claimed to fix
  the one-shot `run_sync` path, whose cost is the `cuprum.sh` closure, nor the
  catalogue-access path, which imports `cuprum.catalogue` on first access; the
  plan records that cost as the primary finding and proposes it as follow-up
  work rather than attempting a risky restructuring of the run-path import
  graph under this issue's scope tolerance (C1 — the deliverable, not the
  profiled family, is what the issue's third task scopes).
- D5 (2026-12-14): the lazy facade caches each resolved object in the module
  globals and raises `AttributeError` for an unknown name, so
  `from cuprum import X`, `cuprum.X`, `dir(cuprum)` and `help(cuprum)` keep
  their behaviour. Static type checkers and IDEs read the `if TYPE_CHECKING:`
  block, which redeclares the same names for `ty` and `pyright` with no runtime
  cost.

## Outcomes & retrospective

The lazy facade is delivered and measured. Interleaved against beta3 on the
same host, on the same pinned CPython 3.13.13:

| import                  | beta3    | delivered |
| ----------------------- | -------- | --------- |
| `import cuprum` modules | 221      | 2         |
| `import cuprum` minimum | 183.8 ms | 6.5 ms    |
| `... import sh` modules | 221      | 210       |
| `... import sh` minimum | 164.2 ms | 156.6 ms  |

The delivered bare import loads two modules rather than the prototype's one
because the export table, `cuprum/_exports.py`, is a real module that must be
imported to know the mapping. That is the irreducible cost of the facade
itself, and `cuprum/__init__.py` imports it unconditionally, so every path
through the package — including the command-run path — includes it. It is two
modules out of the hundreds a command run loads, not an avoided cost.

Against the PR's own comparison base rather than beta3, the same driver and
sample count on CPython 3.13.13 give `main` 227 modules and the head 216, and
the one-shot workload — catalogue, `sh.make`, `run_sync` — is unchanged within
noise: import minimum 157.5 → 150.5 ms and workload minimum 12.36 → 12.28 ms,
with every sample on both trees reporting a successful command. That is the
comparison the coding plan's decision rule needs, and the change does not
regress the path the issue is about. Raw records are `base-vs-head-3.13.json`
and `run-sync-base-vs-head-3.13.json`.

The two-module figure belongs to `import cuprum` with no subsequent access.
Touching a name resolves it through `__getattr__`, which imports the module
that defines it, so the cost depends on which name is reached. Measured by the
same driver with 20 samples per statement, **on a different interpreter from
the beta2/beta3 comparison above**: CPython 3.15.2 free-threaded, not the
3.13.13 those interleaved runs used. The module counts are a property of the
code and are comparable; the milliseconds are not, and none of these figures
should be set beside a 3.13.13 timing:

| statement (delivered tree)    | modules | min      | median   |
| ----------------------------- | ------- | -------- | -------- |
| `import cuprum`               | 2       | 6.6 ms   | 7.4 ms   |
| `from cuprum import Program`  | 3       | 6.6 ms   | 7.4 ms   |
| `... import ProgramCatalogue` | 6       | 19.2 ms  | 22.6 ms  |
| `... import Program, ... sh`  | 216     | 176.2 ms | 189.9 ms |
| `import cuprum.sh`            | 216     | 178.2 ms | 195.4 ms |

The raw document is `candidate-statement-paths.json` beside the other evidence;
it records the interpreter it ran on, which is the authority for the paragraph
above.

What did *not* move is the honest limit: the `sh` import is 210 modules against
221 and its time is within noise of beta3. The regression the issue reported is
in `cuprum.sh`'s run path, not in `__init__.py`, so a one-shot caller that
builds and runs a command still pays it. That is recorded here and in the
developers' guide as the follow-up the profile justifies, not quietly claimed
as fixed.

The `sh` row of the table above reads 216 rather than the 210 recorded in the
3.13.13 interleaved comparison, and two things differ, not one. The tree is
newer: `main`'s head-bounded capture work (#825) added six modules to the run
path — `cuprum._capture_bound`, `cuprum._capture_head_accumulator`,
`cuprum._capture_head_policy`, `cuprum._capture_outcome`,
`cuprum.sh.output_views` and `cuprum.sh.partial_output_views` — and comparing
the two module sets shows exactly those six added and none removed. The
interpreter is also different: 210 came from CPython 3.13.13, 216 from 3.15.2
free-threaded.

Neither count is a discrepancy to reconcile, because the module count is a
property of the import graph rather than of the interpreter, and the six-module
delta is fully explained by the tree. The conclusion — the run path dominates,
the facade does not — holds on both. The timings in the two tables are not
comparable with each other, and this document does not compare them.

Lessons:

- The issue's hypothesis was wrong in a way only an import graph shows. A
  module-count delta says nothing about *which* eager import caused it; the
  parent attribution showed the facade's contribution grew by 1 module (11 →
  12) while the run path accounts for the other 61 of the 62.
- The first generator draft emitted single-element "tuples" as strings
  (`("PACKAGE_NAME")`), and a submodule published from its own namespace
  (`cuprum.builders.builders`) does not exist. Both were caught by the identity
  and submodule tests rather than by inspection, which is why those tests exist.
- `ty` is a real gate on this change: the `TYPE_CHECKING` block must name
  exactly the published set, and `from ... import sh as sh` re-declared inside
  it made every fixture's inference collapse to `Unknown`. The typecheck gate
  caught it; a presence-only runtime test would not have.
- Replaying this branch onto a `main` that adds a public name is not a
  mechanical rebase: the conflict is structural, not textual. `main` added
  `InvalidExecutableBindingError` as an eager import plus an `__all__` entry,
  while this branch had replaced that whole block with a lazy table. Taking
  either side wholesale is wrong — the eager side reintroduces the cost this
  issue removes, and the lazy side silently drops a name `main` publishes. The
  resolution is to keep the lazy facade and add the name to
  `cuprum/_exports.py`, the `TYPE_CHECKING` block and `__all__`; the export
  contract tests then prove the three agree. Every later rebase onto a `main`
  that touches `cuprum/__init__.py` needs the same three-place addition.

## Conformance basis

Pending; to be filled from the final gate run.

## Verification plan

- `make check-fmt`, `make typecheck`, `make lint`, `make test` for the code.
- `make markdownlint`, `make nixie` for documentation.
- The driver, interleaved on a pinned interpreter:

  ```shell
  uv run python -m benchmarks.import_time_benchmark --repeat 30 \
    --compare <beta2-root> --compare <beta3-root>
  ```

  and the same comparison against the candidate tree.
