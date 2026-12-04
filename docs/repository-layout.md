# Repository layout

This document describes the major paths in the Cuprum repository and the
responsibilities attached to each area. It is an orientation guide, not an
exhaustive file listing.

## Top-level structure

```plaintext
.
├── .github/
├── .rules/
├── benchmarks/
├── cuprum/
├── docs/
├── rust/
├── test-wheelhouse/
├── tests/
├── AGENTS.md
├── Makefile
├── pyproject.toml
└── uv.lock
```

_Figure 1: Simplified repository tree for contributor orientation._

## Path responsibilities

| Path                     | Responsibility                                                                                                                                |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `.github/`               | GitHub Actions workflows, Dependabot configuration, and reusable workflow actions.                                                            |
| `.rules/`                | Python coding rules referenced by `AGENTS.md` and maintainer guidance.                                                                        |
| `benchmarks/`            | Benchmark drivers, profiling helpers, deterministic fixtures, and benchmark validation code.                                                  |
| `cuprum/`                | Python package source for the command catalogue, safe command builders, execution runtime, streams, and Rust backend adapter.                 |
| `docs/`                  | User, maintainer, design, decision, roadmap, and reference documentation.                                                                     |
| `docs/execplans/`        | Durable execution plans for non-trivial implementation work.                                                                                  |
| `scripts/`               | Isolated maintenance tooling (`scripts.` namespace package) and its tests under `scripts/tests/`.                                             |
| `.tools/`                | Gitignored install root for pinned external tools; `.tools/nose` holds the duplication detector provisioned by `make duplication`.            |
| `rust/`                  | Cargo workspace for Rust extension code and Rust-specific build/test targets.                                                                 |
| `rust/.config/`          | nextest repository configuration, resolved from the Cargo workspace root.                                                                     |
| `rust/clippy.toml`       | Shared Clippy thresholds and environment-access policy used by every workspace member.                                                        |
| `rust/cuprum-rust/`      | Thin PyO3/maturin integration crate for the optional native backend; raw Python resource hand-off lives here.                                 |
| `rust/cuprum-streams/`   | Safe stream orchestration, pump policy, state machine, errors, and `encoding_rs`-backed UTF-8 replacement decoding; unsafe Rust is forbidden. |
| `rust/cuprum-native-io/` | Audited native descriptor/handle ownership, single-call I/O, progress kernels, and platform test fixtures.                                    |
| `test-wheelhouse/`       | Local wheel artefacts used by validation workflows and compatibility tests.                                                                   |
| `tests/`                 | Behavioural, integration, and regression tests for the Python package and user-visible workflows.                                             |
| `tools/dev-fast/`        | Linux-only explicit Cargo adapter and approved dev-fast configuration for debug work.                                                         |
| `tools/mold/`            | Pinned checksums for the prebuilt Linux linker used by the dev-fast route.                                                                    |
| `AGENTS.md`              | Repository-specific assistant and contributor instructions.                                                                                   |
| `Makefile`               | Canonical entry point for build, format, lint, typecheck, test, documentation lint, and diagram validation gates.                             |
| `pyproject.toml`         | Python project metadata, dependency declarations, and tool configuration.                                                                     |
| `uv.lock`                | Locked Python dependency graph for reproducible `uv` environments.                                                                            |

_Table 1: Major repository paths and their ownership boundaries._

## Owned running-command handle modules

| Module                                  | Responsibility                                                                                                                                                                                        |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum/_process_handle/state.py`       | Holds `RunningCommand`, the text-result specialization of `_OwnedCommandHandle`: its public `wait` and `result` annotations and the text settlement plan.                                             |
| `cuprum/_process_handle/base.py`        | Holds `_OwnedCommandHandle`, the lifecycle both public handles share: the process record, the one settlement, the control operations, the optional stop hook, and the shielded `async with` teardown. |
| `cuprum/_process_handle/settlement.py`  | States the one-settlement rule every operation goes through, the outcome that settlement recorded, and the rule deciding which caller hears about a deadline. It is generic over the result type.     |
| `cuprum/_process_handle/tasks.py`       | Owns the record a run is held by — `_HandleRun` — and the spawn and task wiring that builds it.                                                                                                       |
| `cuprum/_process_handle/control.py`     | Delivers signals, escalates from `SIGTERM` to `SIGKILL`, and holds the ordering of the platform and child-state checks.                                                                               |
| `cuprum/_process_handle/coordinator.py` | Waits, reconciles the run's tasks, runs the reconcile hooks, and emits the exit event — the one convergence point every route to the end passes through.                                              |
| `cuprum/_process_handle/results.py`     | Assembles a settled handle result, narrowing its payload to `CommandResult` or `BytesCommandResult` through the overloaded `_assemble_handle_result`.                                                 |
| `cuprum/_process_handle_errors.py`      | Owns the handle's two signal-delivery refusals and the platform predicate, beside the error that reports when it declines.                                                                            |
| `cuprum/_process_handle/owned_start.py` | Contributes `SafeCmd.start()` — the run inputs it resolves, capture forced on, and the spawn behind it — through the `_OwnedStart` mixin.                                                             |

_Table 2: modules that implement the owned running-command handles._

## Owned live byte-stream seams

The shared seams the byte path builds on are deliberately small:

- `cuprum/_byte_bound.py` owns the one validation of a positive byte bound,
  used by the queue and by the read-size cap, so a new byte-bounded surface
  validates identically.
- `cuprum/_stream_live.py` owns the per-stream callback record
  (`_LiveStreamSink`), the pair the spawn attaches (`_LiveStreamSinks`), and
  the serialized `_StopRequest` an eager failure uses. It is the only
  vocabulary the stream spawn needs to know about live delivery.
- `cuprum/_live_task_outcomes.py` owns the done-callback rules: a consumer
  publishes its failure or confirms its noted end, a cancelled consumer
  publishes neither, and a failed writer requests a stop with its cause
  retained.
- `cuprum/_process_handle/results.py` owns result assembly for both handles,
  and `_OwnedCommandHandle` in `cuprum/_process_handle/base.py` owns the
  lifecycle they share, including the optional stop hook that releases a live
  byte run's queues. `_ReconcileHooks` in
  `cuprum/_process_handle/coordinator.py` carries the byte run's before-drain
  queue release and after-drain transport release.

## Dispatch specification harness

Six modules under `cuprum/unittests/` split the observe-hook dispatch harness
by job:

| Module                              | Job                                                                                                       |
| ----------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `_observe_hook_dispatch_shapes.py`  | edge shapes: stand-in values, mocks, failures, and awaitables whose classification raises                 |
| `_observe_hook_dispatch_support.py` | `HOOK_KINDS` and `make_probe`: one fresh probe per shape, recording its calls, raised errors, and results |
| `_observe_hook_dispatch_oracle.py`  | the specification: `expected_dispatch` returns a `DispatchExpectation`                                    |
| `_observe_hook_dispatch_records.py` | the log specification: `expected_records` gives each record's level, message, `exc_info` type, and fields |
| `_observe_hook_dispatch_compare.py` | `mismatch`, which runs one dispatch and returns its first departure                                       |
| `_observe_hook_dispatch_logs.py`    | the record comparison: each dispatch record's logger, level, message, fields, and `exc_info` type         |

_Table 3: The observe-hook dispatch harness modules and their jobs._

The specification these modules verify, and the procedure for comparing a
dispatcher against it, are described under
[verifying dispatch against a specification oracle][dispatch-oracle].

[dispatch-oracle]: developers-guide.md#verifying-dispatch-against-a-specification-oracle

## Conventions

Source code for the Python package belongs under `cuprum/`. The Rust workspace
keeps PyO3 integration in `rust/cuprum-rust/`, safe stream policy in
`rust/cuprum-streams/`, and native resource operations in
`rust/cuprum-native-io/`. Cross-language behaviour should be documented in
[Cuprum design](cuprum-design.md) and surfaced in the
[users' guide](users-guide.md) when it affects public behaviour. See
[ADR-011](adrs/adr-0011-audited-rust-boundaries.md) and
[Rust boundary verification](rust-boundary-verification.md) for the safety and
verification contracts.

Long-lived documentation belongs under `docs/`. New architectural decisions
should be recorded as ADRs in `docs/adrs/` and new proposals as RFCs in
`docs/rfcs/`, both linked from [documentation contents](contents.md). New
roadmap or planning work should use the `docs/execplans/` directory only when
an execution plan is explicitly requested.

Repository-wide quality gates should be run through `Makefile` targets rather
than invoking underlying tools directly. Documentation-only changes should pass
`make markdownlint` and `make nixie`; code changes should additionally use the
relevant build, format, lint, typecheck, and test targets.
