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

| Path                                  | Responsibility                                                                                                                                                                              |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `.github/`                            | GitHub Actions workflows, Dependabot configuration, and reusable workflow actions.                                                                                                          |
| `.cache/`                             | Gitignored worktree-local state: Pylint caches, boundary-harness evidence, and the `cuprum-environment.lock` ownership file.                                                                |
| `.rules/`                             | Python coding rules referenced by `AGENTS.md` and maintainer guidance.                                                                                                                      |
| `benchmarks/`                         | Benchmark drivers, profiling helpers, deterministic fixtures, and benchmark validation code.                                                                                                |
| `benchmarks/_archive_limits.py`       | Expanded-size and member-count ceilings shared by the streaming reader and the extraction preflight.                                                                                        |
| `benchmarks/_archive_destination.py`  | Destination resolution for member paths: resolves through a caller-owned link and reports a symlink loop on every supported interpreter.                                                    |
| `benchmarks/_archive_fs.py`           | Archive-tree descriptor operations: open flags, anchor and entry walks, creation, rename, identity, and fd-relative cleanup. `benchmarks/_artefact_lock.py` opens the output root directly. |
| `benchmarks/_archive_layout.py`       | Raw-name and lexical destination policy: rejects traversal, duplicate, case, Windows-equivalent, file-versus-directory, and reserved-lock names before staging.                             |
| `benchmarks/_archive_publication.py`  | Fail-closed descriptor-anchored publication with all-target preflight and per-file rechecks; transactional rollback is tracked in [#785](https://github.com/leynos/cuprum/issues/785).      |
| `benchmarks/_archive_preflight.py`    | End- and central-directory parsing and member counting; rejects ZIP64 and oversized directories before `ZipFile`.                                                                           |
| `benchmarks/_archive_root.py`         | Descriptor-relative output-root creation that creates only missing components below a verified parent and yields the created root's held descriptor.                                        |
| `benchmarks/_archive_stream.py`       | Bounded STORED/DEFLATE member decompression, declared-size and CRC validation, and zlib-error translation.                                                                                  |
| `benchmarks/_archive_verify.py`       | Path-chain verification: rewalks the root, already-opened parents, and the member parent without following links and compares recorded identities.                                          |
| `benchmarks/_archive_walk.py`         | Directory-chain walks composed over the boundary: existing-parent lookup and verified component creation with a pre-create recheck.                                                         |
| `benchmarks/_artefact_ranges.py`      | Pure byte-range and parser-input helpers: member data bounds and the ZIP64-locator neutralization applied before `ZipFile` reads the archive.                                               |
| `benchmarks/_artefact_archive.py`     | Bounded member staging and extraction orchestration; composes preflight, paths, streaming, publication, and the output lock.                                                                |
| `benchmarks/_artefact_lock.py`        | POSIX `flock` and Windows `LockFileEx` locking, reserved lock-filename matching, and reparse-point rejection at the persistent lock file.                                                   |
| `benchmarks/_artefact_lock_handle.py` | Descriptor-pinning POSIX lock entry point that holds the publication lock and opens the output root with `O_NOFOLLOW`; callers must already have passed `require_operations()`.             |
| `benchmarks/_artefact_staging.py`     | Private staging lifecycle: creates the `0700` staging tree under the pinned root, tracks and removes only owned payload entries, and notes cleanup failures on the primary error.           |
| `cuprum/`                             | Python package source for the command catalogue, safe command builders, execution runtime, streams, and Rust backend adapter.                                                               |
| `docs/`                               | User, maintainer, design, decision, roadmap, and reference documentation.                                                                                                                   |
| `docs/execplans/`                     | Durable execution plans for non-trivial implementation work.                                                                                                                                |
| `scripts/`                            | Isolated maintenance tooling (`scripts.` namespace package), including the worktree environment guard and its policy and lock backend, with tests under `scripts/tests/`.                   |
| `.tools/`                             | Gitignored install root for pinned external tools; `.tools/nose` holds the duplication detector provisioned by `make duplication`.                                                          |
| `rust/`                               | Cargo workspace for Rust extension code and Rust-specific build/test targets.                                                                                                               |
| `rust/.config/`                       | nextest repository configuration, resolved from the Cargo workspace root.                                                                                                                   |
| `rust/clippy.toml`                    | Shared Clippy thresholds and environment-access policy used by every workspace member.                                                                                                      |
| `rust/cuprum-rust/`                   | Thin PyO3/maturin integration crate for the optional native backend; raw Python resource hand-off lives here.                                                                               |
| `rust/cuprum-streams/`                | Safe stream orchestration, pump policy, state machine, errors, and `encoding_rs`-backed UTF-8 replacement decoding; unsafe Rust is forbidden.                                               |
| `rust/cuprum-native-io/`              | Audited native descriptor/handle ownership, single-call I/O, progress kernels, and platform test fixtures.                                                                                  |
| `test-wheelhouse/`                    | Local wheel artefacts used by validation workflows and compatibility tests.                                                                                                                 |
| `tests/`                              | Behavioural, integration, and regression tests for the Python package and user-visible workflows.                                                                                           |
| `tools/dev-fast/`                     | Linux-only explicit Cargo adapter and approved dev-fast configuration for debug work.                                                                                                       |
| `tools/mold/`                         | Pinned checksums for the prebuilt Linux linker used by the dev-fast route.                                                                                                                  |
| `AGENTS.md`                           | Repository-specific assistant and contributor instructions.                                                                                                                                 |
| `Makefile`                            | Canonical entry point for build, format, lint, typecheck, test, documentation lint, and diagram validation gates.                                                                           |
| `pyproject.toml`                      | Python project metadata, dependency declarations, and tool configuration.                                                                                                                   |
| `uv.lock`                             | Locked Python dependency graph for reproducible `uv` environments.                                                                                                                          |

_Table 1: Major repository paths and their ownership boundaries._

## Idle heartbeat modules

- `cuprum/idle_observation.py` exposes the frozen `IdleEvent`, `IdleHook`,
  `observe_idle`, and `IdleRegistration`. Its private `_IdleObservers` owns
  each watchdog's snapshot and retires failing observers for that run.
- `cuprum/_idle_heartbeat.py` remains private. It imports the observation
  channel from `cuprum.idle_observation` and owns timing and dispatch.
- `cuprum/_idle_diagnostic.py` handles rendering and write failures.
- `cuprum/adapters/idle.py` supplies `IdleMetricsHook` and `IdleTracingHook`
  for a caller's collector and span. The
  [developer guide](developers-guide.md#structured-idle-observation-channel)
  describes registration, label bounds, and failure handling.

## Owned running-command handle modules

| Module                                  | Responsibility                                                                                                                                                                                                               |
| --------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum/_process_handle/state.py`       | Holds `RunningCommand`, the text-result specialization of `_OwnedCommandHandle`: its public `wait` and `result` annotations and the text settlement plan.                                                                    |
| `cuprum/_process_handle/base.py`        | Holds `_OwnedCommandHandle`, the lifecycle both public handles share: the process record, the one settlement, the control operations, the optional stop hook, and the shielded `async with` teardown.                        |
| `cuprum/_process_handle/settlement.py`  | States the one-settlement rule every operation goes through, the outcome that settlement recorded, and the rule deciding which caller hears about a deadline. It is generic over the result type.                            |
| `cuprum/_process_handle/tasks.py`       | Owns the record a run is held by — `_HandleRun` — and the spawn and task wiring that builds it.                                                                                                                              |
| `cuprum/_process_handle/control.py`     | Delivers signals, escalates from `SIGTERM` to `SIGKILL`, and holds the ordering of the platform and child-state checks.                                                                                                      |
| `cuprum/_process_handle/coordinator.py` | Waits, reconciles the run's tasks, runs the reconcile hooks, and emits the exit event — the one convergence point every route to the end passes through.                                                                     |
| `cuprum/_process_handle/results.py`     | Assembles a settled handle result, narrowing its payload to `CommandResult` or `BytesCommandResult` through the overloaded `_assemble_handle_result`.                                                                        |
| `cuprum/_process_handle_errors.py`      | Owns the handle's two signal-delivery refusals and the platform predicate, beside the error that reports when it declines.                                                                                                   |
| `cuprum/_process_handle/owned_start.py` | Contributes `SafeCmd.start()` — the run inputs it resolves, capture forced on, and the spawn behind it — through the `_OwnedStart` mixin.                                                                                    |
| `cuprum/_process_handle/reclaim.py`     | Owns `_reclaim_failed_start`: the guarded termination and transport release both `start()` and `start_bytes()` use when the child exists but announcement or attachment fails; reports each stage through `_ReclaimFailure`. |
| `cuprum/_cleanup_reporting.py`          | Owns `_report_discarded_cleanup`, the best-effort record for a shielded cleanup failure that a cancelled caller cannot receive.                                                                                              |
| `cuprum/_teardown_supervisor.py`        | Owns a teardown that outlived its caller's `ExecutionContext.teardown_timeout`: the strong-reference retention, the done callback that reports how it ended, and the `reap` handoff event.                                   |

_Table 2: modules that implement the owned running-command handles._

## Owned-handle lifetime-budget recipe modules

The published recipe and the cases that prove it are split by responsibility:

| Module                                                | Responsibility                                                                                                                                                                  |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cuprum/unittests/_lifetime_budget_support.py`        | The published composition: `_bounded`, `_Budget`, the watchdog's remaining-budget, wait, and arming helpers, `_run_watchdog`, and the shared `_watchdog_expiry` classification. |
| `cuprum/unittests/_lifetime_budget_launch_support.py` | The start path and `_run_bounded`: observer announcement, cancellation-count sampling, and observer-failure settlement.                                                         |
| `cuprum/unittests/_lifetime_budget_join.py`           | Shield-retry joins and cancellation accounting.                                                                                                                                 |
| `cuprum/unittests/_lifetime_budget_cancellation.py`   | Cancellation policy: whether to request interaction cancellation, never request it twice, and how an interaction that ended cancelled is classified.                            |
| `cuprum/unittests/_lifetime_budget_precedence.py`     | ADR-033's outcome ranking and the teardown and independent-cancellation selection.                                                                                              |
| `cuprum/unittests/_lifetime_budget_race.py`           | Race orchestration inside the owned context.                                                                                                                                    |
| `tests/helpers/lifetime_cleanup.py`                   | `ExternalWatchdog` and the process-level guard's reclaim expectation.                                                                                                           |
| `tests/helpers/task_cleanup.py`                       | `assert_owned_cleanup` and `loop_task_exception_recorder`.                                                                                                                      |

The cases are split the same way: `test_running_command_lifetime_budget.py`
(real-child recipe and compatibility), `..._doubles.py` (deterministic race
outcomes), `..._cancellation.py` (cancellation orderings), `..._failures.py`
(injected stop and settlement failures), `..._clock.py` (deadline origin),
`..._descendants.py` and `..._registration.py` (`INHERIT` and `OWN_GROUP`
descendants), `..._reclaim_cancellation.py` (reclaim barriers),
`..._precedence.py` and `..._selection.py` (Hypothesis properties), and
`..._stateful.py` (the composition's orderings). `test_lifetime_cleanup.py`
covers the guard itself, and `test_async_timeout_docs.py` pins the published
wording.

_Table 3: modules and cases for the owned-handle lifetime-budget recipe._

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
- `cuprum/_stream_spawn_types.py` owns `_StreamSpawnOptions`, the record that
  carries the live taps into `_prepare_stream_spawn`, so the spawn seam gains
  no extra parameter per stream.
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

_Table 4: The observe-hook dispatch harness modules and their jobs._

The specification these modules verify, and the procedure for comparing a
dispatcher against it, are described under
[verifying dispatch against a specification oracle][dispatch-oracle].

[dispatch-oracle]: developers-guide.md#verifying-dispatch-against-a-specification-oracle

## Live-byte supervised scenario modules

| Module                                            | Responsibility                                                        |
| ------------------------------------------------- | --------------------------------------------------------------------- |
| `tests/helpers/supervised_scenario.py`            | Runs one scenario in a new session and rescues it at a hard deadline. |
| `tests/helpers/live_byte_scenarios.py`            | Dispatcher and the portable scenario stories.                         |
| `tests/helpers/live_byte_blocking_scenarios.py`   | Cancellation and stalled-consumer scenarios.                          |
| `tests/helpers/live_byte_failure_scenarios.py`    | Held-handle failure scenarios.                                        |
| `tests/helpers/live_byte_descendant_scenarios.py` | POSIX descendant containment scenarios.                               |
| `tests/helpers/live_byte_orphan_scenario.py`      | Windows orphan-pipe rescue regression.                                |
| `tests/helpers/live_byte_support.py`              | Shared probes the scenario modules use.                               |

_Table 5: The supervised live-byte scenario modules and their jobs._

`CUPRUM_LIVE_SCENARIO_WAIT_ROUTE=fallback` makes the dispatcher select the
asyncio reaping route instead of `wait4`, which is how the POSIX scenarios run
under both routes.

## Supervised-descendant modules

`ProcessGroupPolicy.SUPERVISE_DESCENDANTS` runs a per-run child-subreaper
supervisor. Its modules, the process-group ownership seams the policy shares,
and the shared teardown modules own one responsibility each:

| Module                                    | Responsibility                                                                                   |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `cuprum/_supervise.py`                    | The supervisor entry point and its stdlib-only import graph                                      |
| `cuprum/_supervisor_runtime.py`           | Subreaper setup, child-list discovery, and the supervision loop                                  |
| `cuprum/_supervisor_signals.py`           | The supervisor's signal dispositions, wake-up pipe, standard-stream release, and failure reclaim |
| `cuprum/_supervisor_spawn.py`             | Host-side supervisor spawn through the memfd request and the startup handshake                   |
| `cuprum/_supervisor_process.py`           | The host process handle: the command's pid, its stdio pipes, and signal delivery                 |
| `cuprum/_supervisor_record.py`            | The supervisor's records, the command's status and usage, and cleanup bookkeeping                |
| `cuprum/_supervisor_protocol.py`          | Frame encoding/decoding and record decoding                                                      |
| `cuprum/_supervisor_records.py`           | Record validation and rendering                                                                  |
| `cuprum/_supervisor_channel.py`           | The async frame reader over the control socket                                                   |
| `cuprum/_supervisor_control.py`           | The control-channel wait, its selector, and the incremental request decoder                      |
| `cuprum/_supervisor_handshake.py`         | The bounded read of the supervisor's first record                                                |
| `cuprum/_supervisor_reclaim.py`           | Stopping, reaping, and reporting a supervisor whose startup handshake did not complete           |
| `cuprum/_supervisor_messages.py`          | The exit and final wire messages the supervisor sends                                            |
| `cuprum/_supervisor_payload.py`           | The compound environment and resource-usage validators                                           |
| `cuprum/_supervisor_validation.py`        | The scalar and list validators for every control record                                          |
| `cuprum/_supervisor_fds.py`               | Descriptor relocation, so supervisor internals stay out of 0, 1, and 2                           |
| `cuprum/_supervisor_errors.py`            | The constants and errors shared by the wrapper and its teardown                                  |
| `cuprum/_supervisor_pipes.py`             | The host-side stdio helpers behind `communicate()`                                               |
| `cuprum/_supervisor_cleanup.py`           | Direct-child scanning, signal delivery, and the cleanup ledger                                   |
| `cuprum/_supervisor_cleanup_round.py`     | One cleanup round's decisions and escalation                                                     |
| `cuprum/_supervisor_teardown.py`          | Host-side teardown and the bounded allowance                                                     |
| `cuprum/_supervisor_failures.py`          | Startup-failure records and their staging                                                        |
| `cuprum/_supervisor_diagnostics.py`       | The final-record diagnostic predicate and the supervisor-failure record                          |
| `cuprum/_supervised_cleanup_report.py`    | The supervised cleanup records and their bounded `group_teardown` outcomes                       |
| `cuprum/_subprocess_stream_direct.py`     | The direct reconciliation routes, their cleanup allowance, and the release they owe              |
| `cuprum/_subprocess_stream_reconcile.py`  | The policy split choosing a bounded or unbounded streamed reconciliation                         |
| `cuprum/_subprocess_stream_settlement.py` | The bounded settlement wait, its timer, and the expiry reclamation                               |
| `cuprum/_subprocess_stream_release.py`    | The parked-writer close and the release an abandoned settlement owes                             |
| `cuprum/_stream_drain_bound.py`           | The bounded reader settlement: `_gather_within_window` and `_consumer_awaitable`                 |
| `cuprum/_stream_capture_finalize.py`      | Finalizing capture handles when late I/O overran the work window                                 |
| `cuprum/_stream_late_io.py`               | Pure predicates for whether a line callback or stdin writer overran its work window              |
| `cuprum/_stream_writer_completion.py`     | Recording when the stdin writer actually finished, for the drain's late-work check               |
| `cuprum/_cleanup_windows.py`              | The shared cleanup windows, observation clock, and task-outcome retrieval leaf                   |
| `cuprum/_process_owner_seams.py`          | Typed protocols for processes that publish owners' own readings and actions                      |
| `cuprum/_shielded_cleanup.py`             | The cancellation-safe cleanup primitive every teardown route runs under                          |
| `cuprum/_process_group.py`                | The liveness probe, the backoff poll, and the capped wait                                        |
| `cuprum/_process_signal.py`               | The signal target and the settlement decision                                                    |
| `cuprum/_process_lifecycle.py`            | The two-phase escalation and the fail-fast stage selection                                       |
| `cuprum/_teardown_policy.py`              | The grace period and the per-process ownership record                                            |
| `cuprum/_subprocess_context.py`           | The policy-to-spawn-argument conversion (`_ownership_spawn_kwargs`)                              |
| `cuprum/_group_teardown.py`               | The unsettled-teardown reports and the `group_teardown` execution event                          |
| `cuprum/_signal_reporting.py`             | The signal-target wrapper `signal_target_or_report` and its refusal report                       |

_Table 6: Supervised-descendant, process-group ownership, and teardown modules._

The internals, the ownership rules, and the test seams are described under
[supervised descendant internals][dg-supervised].

[dg-supervised]: developers-guide.md#supervised-descendant-internals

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
