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

| Path                                          | Responsibility                                                                                                                                                                                             |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `.github/`                                    | GitHub Actions workflows, Dependabot configuration, and reusable workflow actions.                                                                                                                         |
| `.cache/`                                     | Gitignored worktree-local state: Pylint caches, boundary-harness evidence, and the `cuprum-environment.lock` ownership file.                                                                               |
| `.rules/`                                     | Python coding rules referenced by `AGENTS.md` and maintainer guidance.                                                                                                                                     |
| `benchmarks/`                                 | Benchmark drivers, profiling helpers, deterministic fixtures, and benchmark validation code.                                                                                                               |
| `benchmarks/_archive_backup_inspection.py`    | Incremental read-only backup inspection requiring a pinned `ManifestTarget`, recorded signatures, and parent identities, yielding each outcome and original exception before the next query.               |
| `benchmarks/_archive_backup_copy.py`          | Destination-local backup creation: bounded independent snapshot copy, metadata application, and descriptor-derived copy identity checks.                                                                   |
| `benchmarks/_archive_cleanup.py`              | Low-level descriptor-anchored backup removal and refusal errors, yielding each disposal outcome to its orchestration caller without logging.                                                               |
| `benchmarks/_archive_disposal.py`             | Backup disposal commands that update records, collect interrupted outcomes, and emit the single batch warning per retained backup.                                                                         |
| `benchmarks/_archive_disposal_diagnostics.py` | Adds destination and backup context to durable-disposal failures reported by rollback.                                                                                                                     |
| `benchmarks/_archive_durability.py`           | `finalize_recovery` owns rollback finalization policy and orders the sync and cleanup phases.                                                                                                              |
| `benchmarks/_archive_directory_cleanup.py`    | Removal of publication-created directories, retaining and reporting entries whose identity is unverified or removal fails.                                                                                 |
| `benchmarks/_archive_exclusive.py`            | Exclusive file creation and source metadata application shared by backups and restore temporaries.                                                                                                         |
| `benchmarks/_archive_commit.py`               | Commit phase of the publication transaction: all-target preflight, destination backups, per-rename ownership signatures, and mode preservation.                                                            |
| `benchmarks/_archive_descriptor.py`           | Data-descriptor presence, truncation, signature, and central-record consistency checks for streamed members.                                                                                               |
| `benchmarks/_archive_destination.py`          | Destination resolution for member paths: resolves through a caller-owned link and reports a symlink loop on every supported interpreter.                                                                   |
| `benchmarks/_archive_fs.py`                   | Shared descriptor-relative filesystem primitives: open flags, anchor and entry walks, creation, rename, identity, and fd-relative cleanup used across publication modules.                                 |
| `benchmarks/_archive_leaf.py`                 | `open_payload_file`, `leaf_mode`, `require_regular_leaf`, and `open_regular_at` implement no-follow leaf operations moved from `_archive_fs.py`.                                                           |
| `benchmarks/_archive_layout.py`               | Raw-name and lexical destination policy: rejects traversal, duplicate, case, Windows-equivalent, file-versus-directory, and reserved-lock names before staging.                                            |
| `benchmarks/_archive_limits.py`               | Expanded-size and member-count ceilings shared by the streaming reader and the extraction preflight.                                                                                                       |
| `benchmarks/_archive_manifests.py`            | `ManifestTarget` and durable backup and unresolved manifest writes.                                                                                                                                        |
| `benchmarks/_archive_manifest_directory.py`   | Creation, inspection, identity verification, and removal of the recovery manifest directory.                                                                                                               |
| `benchmarks/_archive_members.py`              | Local-header, metadata, ZIP64 local-size, and bounded member-range validation.                                                                                                                             |
| `benchmarks/_archive_naming.py`               | Canonical `TokenFactory` definition and validated generation of single-component backup, restore, and manifest temporary names.                                                                            |
| `benchmarks/_archive_ownership.py`            | Read-only destination ownership and signature queries used to guard rollback mutations.                                                                                                                    |
| `benchmarks/_archive_preflight.py`            | End- and central-directory parsing, member counting, and the shared `ArchiveLayout`; rejects ZIP64 and oversized directories before `ZipFile`.                                                             |
| `benchmarks/_archive_preparation.py`          | Destination-local backup preparation, backup name allocation, claim tracking, and the leaf-type recheck taken before each backup.                                                                          |
| `benchmarks/_archive_publication.py`          | Fail-closed descriptor-anchored replacement: all-target preflight, per-rename rechecks, and the install step that makes a member visible.                                                                  |
| `benchmarks/_archive_publication_context.py`  | Publication transaction context and construction of the recovery context for a failed commit.                                                                                                              |
| `benchmarks/_archive_recovery.py`             | Incomplete-recovery manifest persistence and error detail construction for rollback orchestration.                                                                                                         |
| `benchmarks/_archive_restore.py`              | Descriptor-anchored restore primitives for backup reads, sibling temporary names, metadata copying, replacement, and removal.                                                                              |
| `benchmarks/_archive_rollback.py`             | Orchestrates ownership-checked restoration or removal of published destinations, including restore attempts and incomplete-recovery reporting.                                                             |
| `benchmarks/_archive_rollback_cleanup.py`     | Rollback cleanup commands for created directories and surviving-parent syncs, preserving failure details for recovery reporting.                                                                           |
| `benchmarks/_archive_rollback_sync.py`        | Identity-verified directory syncs for rollback changes through the pinned root or reopened nested descriptors.                                                                                             |
| `benchmarks/_archive_root.py`                 | Descriptor-relative output-root creation that creates only missing components below a verified parent and yields the created root's held descriptor.                                                       |
| `benchmarks/_archive_stage_apply.py`          | Verification of staged payload identity and application and synchronization of the replaced destination mode before commit.                                                                                |
| `benchmarks/_archive_state.py`                | Publication record, rollback state, and the file identity signatures ownership is inferred from.                                                                                                           |
| `benchmarks/_archive_snapshot.py`             | Bounded independent snapshot copy primitive with exact-length SHA-256 hashing, snapshot budget charging against `ArchiveLimits`, and metadata-change checks shared by backup creation and restore.         |
| `benchmarks/_archive_temporary_cleanup.py`    | Descriptor-anchored cleanup and permission handling for restore temporaries owned by rollback.                                                                                                             |
| `benchmarks/_archive_sync.py`                 | Low-level directory descriptor sync adapter, including identity checks and the Windows no-op.                                                                                                              |
| `benchmarks/_archive_stream.py`               | Bounded STORED/DEFLATE member decompression, declared-size and CRC validation, and zlib-error translation.                                                                                                 |
| `benchmarks/_archive_verify.py`               | Path-chain verification: rewalks the root, already-opened parents, and the member parent without following links and compares recorded identities.                                                         |
| `benchmarks/_archive_walk.py`                 | Directory-chain walks and `ChainCreated` and `on_created` reporting for verified component creation.                                                                                                       |
| `benchmarks/_archive_zip64.py`                | ZIP64 local-size resolution and local extra-field validation.                                                                                                                                              |
| `benchmarks/_archive_zip64_layout.py`         | Structural ZIP64 end-record and locator classification, including comment-content and extensible-record handling.                                                                                          |
| `benchmarks/_artefact_archive.py`             | Extraction orchestration; composes preflight, layout policy, staging, the publication transaction, and the output lock.                                                                                    |
| `benchmarks/_artefact_lock.py`                | POSIX `flock` and Windows `LockFileEx` locking, reserved lock-filename matching, and reparse-point rejection at the persistent lock file.                                                                  |
| `benchmarks/_artefact_lock_handle.py`         | Descriptor-pinning POSIX lock entry point that holds the publication lock and opens the output root with `O_NOFOLLOW`; callers must already have passed `require_operations()`.                            |
| `benchmarks/_artefact_member_staging.py`      | `StagingContents`, `StagingContext`, `stage_contents`, and `record_staged_signatures` stage members and retain writer identities and signatures.                                                           |
| `benchmarks/_artefact_ranges.py`              | Pure byte-range and parser-input helpers: member data bounds and the ZIP64-locator neutralization applied before `ZipFile` reads the archive.                                                              |
| `benchmarks/_artefact_staging_create.py`      | `StagingArea` creation and ownership tracking for the private staging tree below the verified output root.                                                                                                 |
| `benchmarks/_artefact_staging.py`             | Private staging lifecycle: creates the `0700` staging tree under the pinned root, tracks and removes only owned payload entries, retains it for recovery, and notes cleanup failures on the primary error. |
| `cuprum/`                                     | Python package source for the command catalogue, safe command builders, execution runtime, streams, and Rust backend adapter.                                                                              |
| `cuprum/_line_callbacks.py`                   | Dispatches line hooks and routes awaitable results through the synchronous scope when present.                                                                                                             |
| `cuprum/_stream_cancellation.py`              | Supplies the reader cancellation query to command and pipeline line handlers.                                                                                                                              |
| `cuprum/_sync_callbacks.py`                   | Tracks and shields the callback tasks owned by one synchronous run.                                                                                                                                        |
| `cuprum/_sync_callback_loop.py`               | Owns the private loop and orders the shutdown steps before closing it.                                                                                                                                     |
| `cuprum/_sync_callback_observation.py`        | Reports skipped hooks and shutdown outcomes and publishes unowned failures to the loop exception handler.                                                                                                  |
| `cuprum/_sync_callback_shutdown.py`           | Settles supplied tasks and the executor within injected deadlines and returns typed outcomes.                                                                                                              |
| `cuprum/sh/_sync_entry.py`                    | Guards synchronous entry and selects the loop strategy using the supplied shutdown policy.                                                                                                                 |
| `cuprum/sh/_text_run.py`                      | Shares command and pipeline text execution between synchronous and asynchronous callers and propagates callback scope.                                                                                     |
| `docs/`                                       | User, maintainer, design, decision, roadmap, and reference documentation.                                                                                                                                  |
| `docs/execplans/`                             | Durable execution plans for non-trivial implementation work.                                                                                                                                               |
| `scripts/`                                    | Isolated maintenance tooling (`scripts.` namespace package), including the worktree environment guard and its policy and lock backend, with tests under `scripts/tests/`.                                  |
| `.tools/`                                     | Gitignored install root for pinned external tools; `.tools/nose` holds the duplication detector provisioned by `make duplication`.                                                                         |
| `rust/`                                       | Cargo workspace for Rust extension code and Rust-specific build/test targets.                                                                                                                              |
| `rust/.config/`                               | nextest repository configuration, resolved from the Cargo workspace root.                                                                                                                                  |
| `rust/clippy.toml`                            | Shared Clippy thresholds and environment-access policy used by every workspace member.                                                                                                                     |
| `rust/cuprum-rust/`                           | Thin PyO3/maturin integration crate for the optional native backend; raw Python resource hand-off lives here.                                                                                              |
| `rust/cuprum-streams/`                        | Safe stream orchestration, pump policy, state machine, errors, and `encoding_rs`-backed UTF-8 replacement decoding; unsafe Rust is forbidden.                                                              |
| `rust/cuprum-native-io/`                      | Audited native descriptor/handle ownership, single-call I/O, progress kernels, and platform test fixtures.                                                                                                 |
| `test-wheelhouse/`                            | Local wheel artefacts used by validation workflows and compatibility tests.                                                                                                                                |
| `tests/`                                      | Behavioural, integration, and regression tests for the Python package and user-visible workflows.                                                                                                          |
| `tools/dev-fast/`                             | Linux-only explicit Cargo adapter and approved dev-fast configuration for debug work.                                                                                                                      |
| `tools/mold/`                                 | Pinned checksums for the prebuilt Linux linker used by the dev-fast route.                                                                                                                                 |
| `AGENTS.md`                                   | Repository-specific assistant and contributor instructions.                                                                                                                                                |
| `Makefile`                                    | Canonical entry point for build, format, lint, typecheck, test, documentation lint, and diagram validation gates.                                                                                          |
| `pyproject.toml`                              | Python project metadata, dependency declarations, and tool configuration.                                                                                                                                  |
| `uv.lock`                                     | Locked Python dependency graph for reproducible `uv` environments.                                                                                                                                         |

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

## Event parity harness

The modules under `tests/helpers/event_parity/` run the combinatorial
event-parity suite (roadmap item 5.2.3). They split by job:

| Module                | Job                                                                                                  |
| --------------------- | ---------------------------------------------------------------------------------------------------- |
| `__init__.py`         | the package docstring: test-only harness, module division, and historical-tree import rule           |
| `matrix.py`           | the cell matrix: `HookKind`, `Subject`, `OutputMode`, `Cell`, and the items                          |
| `workload.py`         | the child scripts, literal lines, witness file, and command builders                                 |
| `runner.py`           | `run_cell` and `fresh_workdir`: one real run per cell, returning a `CellRun`                         |
| `runner_hooks.py`     | the recorders, the parking awaitable hook, and the injected step clocks                              |
| `runner_support.py`   | preparing and running a cell: commands, context, clocks, and results                                 |
| `runner_dispatch.py`  | dispatching a cell's subject to the public entry point that runs it                                  |
| `runner_types.py`     | `StageWitness`, `JournalEntry`, `_Journal`, and `CellRun`                                            |
| `backend_pin.py`      | pins the pure-Python stream backend for one cell run (D11)                                           |
| `spec.py`             | the vocabulary and non-circular event attribution                                                    |
| `expectation.py`      | the fixed literals one cell is judged against, and `build_expectation`                               |
| `checks.py`           | `check`, `applies`, and `render`: run each rule where it has content, and render a failure           |
| `rules.py`            | the lines, hook, and order rules                                                                     |
| `time_rules.py`       | the time rule: T1–T6, including unused readings, the start-reading sequence, and each `LineEvent.at` |
| `field_rules.py`      | the field and literal rules, and their helpers                                                       |
| `mode_rules.py`       | the mode rule: capture, echo, callback, iterator, and overlap each witness themselves                |
| `echo_witness.py`     | the echo witness: the shared sink is one interleaving of every contributor, each once                |
| `iterator_witness.py` | the `lines()` iterator witness: per-stream order and the whole-delivery multiset                     |
| `byte_capture.py`     | the byte-mode capture witness: raw bytes rather than decoded text                                    |
| `faults.py`           | the whole-factory, clock, mode and line fault installers, and `installed`                            |
| `emitter_faults.py`   | the emitter-field fault installers, split from `faults.py` to stay under the line cap                |
| `hook_faults.py`      | the hook, drain, and stamp fault installers                                                          |
| `stamp_buffer.py`     | the event buffer shared by the stamp-swap fault and its buffering-only control                       |
| `callback_faults.py`  | the caller-callback fault installers, split from `hook_faults.py` to stay under the line cap         |
| `faults_support.py`   | the shared counter, emitter wrapper, module lookups, and seam types                                  |
| `fault_rows.py`       | the seeded-fault tables: each row's cell, predicted rules, and application count                     |
| `fault_tables.py`     | the mode-coupled and skipped-drain fault tables, split from `fault_rows.py`                          |
| `property_inputs.py`  | the Hypothesis strategies, the oracle values, and the class labels                                   |
| `property_support.py` | the synthesized observation, stand-ins, and field reader the property drives                         |
| `property_checks.py`  | the oracle comparison shared by the generated property and its negative control                      |

_Table 5: The event-parity harness modules and their jobs._

The suite is run by `cuprum/unittests/test_event_parity_matrix.py` (the matrix),
`test_event_parity_seeded_faults.py` (the fault rejections),
`test_event_parity_properties.py` (the generated workloads), and
`tests/behaviour/test_event_parity_behaviour.py` (the public-API feature,
`tests/features/event_parity.feature`). The specification and the procedure for
reading a failure are in the [developers' guide][event-parity-guide].

[event-parity-guide]: developers-guide.md#proving-event-parity-across-hooks-and-output-modes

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

_Table 6: The supervised live-byte scenario modules and their jobs._

`CUPRUM_LIVE_SCENARIO_WAIT_ROUTE=fallback` makes the dispatcher select the
asyncio reaping route instead of `wait4`, which is how the POSIX scenarios run
under both routes.

## Pipeline stream modules

`cuprum/_pipeline_internals.py` selects the backend before spawning any stage.
`_pipeline_collect.py` passes that choice to the modules below.

| Module                                  | Owns                                                                                                                                    |
| --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `_pipeline_streams.py`                  | Dispatch using the startup selection and coordination of the ordered native hand-off                                                    |
| `_pipeline_pump_entry.py`               | Typed pipeline backend resolution (`AVAILABLE`, `ABSENT`, `LOAD_FAILED`) and the private `rust_pump_pipeline_stream` entry point        |
| `_pipeline_dispatch_hooks.py`           | Dispatch dependencies and the `_PumpStreamDispatchPlan` fields `stream_backend`, `pipeline_backend`, `cleanup_grace_s`, and `read_size` |
| `_pipeline_stream_results.py`           | Stream-task collection, cancellation, and outcomes                                                                                      |
| `_pipeline_stream_fds.py`               | Raw-descriptor hand-off for the Rust pump                                                                                               |
| `_pipeline_stream_native_cleanup.py`    | The hand-off steps the coordinator calls: acquisition, activation, and submission                                                       |
| `_pipeline_stream_native_drain.py`      | The buffered drain while the pair is held, and each way that window settles or fails                                                    |
| `_pipeline_stream_native_completion.py` | Post-submission settlement: descriptor cleanup, blocking restoration, and reader resume                                                 |

_Table 7: Pipeline stream modules and their responsibilities._

## Subprocess execution boundaries

The subprocess execution implementation is split by lifecycle concern across
`cuprum/_subprocess_execution.py`, `cuprum/_subprocess_spawn.py`,
`cuprum/_subprocess_stream_run.py`, `cuprum/_subprocess_streams.py`,
`cuprum/_stdio_plan.py`, `cuprum/_stdio_ownership.py`,
`cuprum/_subprocess_stdin.py`, `cuprum/_subprocess_stdin_stream.py`,
`cuprum/_subprocess_stdin_errors.py`, `cuprum/_subprocess_stdin_reclaim.py`,
`cuprum/_subprocess_stdin_write.py`, `cuprum/_subprocess_stream_exit.py`,
`cuprum/_subprocess_stream_deadline.py`, `cuprum/_subprocess_stream_direct.py`,
`cuprum/_subprocess_stream_recovery.py`, `cuprum/_subprocess_stream_wait.py`,
`cuprum/_subprocess_stream_settlement.py`,
`cuprum/_subprocess_stream_reconcile.py`, `cuprum/_subprocess_stdin_hold.py`,
`cuprum/_stream_drain_bound.py`, `cuprum/_cleanup_windows.py`,
`cuprum/_stream_capture_finalize.py`, `cuprum/_stream_late_io.py`,
`cuprum/_stream_writer_completion.py`, `cuprum/_process_owner_seams.py`,
`cuprum/_stdio_binding_guards.py`, `cuprum/_stdio_diagnostics.py`,
`cuprum/stdio_events.py`, `cuprum/_subprocess_timeout.py`,
`cuprum/_subprocess_deadline.py`, `cuprum/_subprocess_rendezvous.py`,
`cuprum/_subprocess_task_outcomes.py`, `cuprum/_stream_consumer_errors.py`,
`cuprum/_subprocess_stream_release.py`, `cuprum/_subprocess_wait.py`,
`cuprum/_stream_drain.py`, `cuprum/_subprocess_direct_run.py`,
`cuprum/_command_finalization.py`, and `cuprum/_pipeline_settlement.py`.
`cuprum/_subprocess_task_outcomes.py` owns the classification of a settled
stdin writer or stream consumer — the `_StdinWriterLog` publication, the writer
and consumer outcome queries, and the completion-ordered post-exit wait
`_await_consumer_outcomes` — while `cuprum/_stream_consumer_errors.py` is the
leaf that owns `ConsumerCancelledError` and `ConsumerStreamName`. Pipeline
startup has its own boundary in `cuprum/_pipeline_spawn.py`, which starts the
stages and tears down a partial spawn; `cuprum/_process_lifecycle.py` keeps
termination, while the shared `_shielded_cleanup` primitive lives in its own
`cuprum/_shielded_cleanup.py` — the seam every teardown route imports, so no
route's module owns another's cancellation policy — and
`cuprum/_process_signal.py` owns the two decisions teardown makes about a
single process — what a signal is delivered to, and what a completed teardown
waits for. Keep the public observer API separate from private heartbeat timing
and rendering. See [idle heartbeat modules](#idle-heartbeat-modules) for the
dependency direction. See [Cuprum design](cuprum-design.md) §8.1.5 and
[ADR-007](adrs/adr-0007-subprocess-execution-module-boundaries.md) for the
accepted rationale and compatibility constraints.

`_subprocess_stream_wait.py` owns one round of the post-exit drain: the
auxiliary waiters a round needs (the line activity's idle and started events,
and the stdin writer's idle event), the bounded `asyncio.wait` that cancels and
settles them in a `finally`, and `_abandon_suppressed`, which gives a consumer
that ignores cancellation the cleanup window before the run abandons it.
`cuprum/_cleanup_windows.py` is the leaf that owns the bounded cleanup windows
shared by modules that cannot import one another: `_INCOMPLETE_CLEANUP_DRAIN_S`
(the two-second allowance for settled cleanup) and `_READER_SETTLE_S` (its
half, the window in which a drain's readers must settle), together with
`_observation_clock` and `_retrieve_task_outcome`, which lets the stdin reclaim
and the bounded drain observe a task's outcome without importing each other.
`cuprum/_stream_drain_bound.py` owns the bounded reader settlement itself:
`_gather_within_window` gathers a drain's consumers inside `_READER_SETTLE_S`,
and `_consumer_awaitable` supplies an already-settled stand-in for a stream
with no consumer task so result slots stay aligned with their streams.
`_stream_drain.py` calls `_gather_within_window` for the bounded join, and
`_subprocess_stream_deadline.py` reads `_INCOMPLETE_CLEANUP_DRAIN_S` and
`_observation_clock` when it decides whether an unproven drain's window has
expired. `_subprocess_stream_settlement.py` reaches the reader window through
`_stream_drain`, and reads `_INCOMPLETE_CLEANUP_DRAIN_S` for its own
caller-cancellation wait; `_subprocess_task_outcomes.py` and
`_subprocess_stdin_reclaim.py` use `_observation_clock` and
`_retrieve_task_outcome` from the same leaf.
`cuprum/_subprocess_stream_reconcile.py` owns the policy split that chooses a
bounded streamed reconciliation for a supervised run and an unbounded one for
every other policy. `_subprocess_stream_settlement.py` owns the reconciliation
that follows a collection expiry, including the bounded caller-cancellation
wait: a settlement that suppresses cancellation is abandoned after
`_INCOMPLETE_CLEANUP_DRAIN_S` rather than holding the caller's cancellation
indefinitely. Abandonment also runs `_release_abandoned_run`, which closes the
spill files and the parent-side output pipes itself, because the settlement's
own teardown — the only other place those are closed — never runs once the
settlement is abandoned.

## Supervised-descendant modules

`ProcessGroupPolicy.SUPERVISE_DESCENDANTS` runs a per-run child-subreaper
supervisor. Its modules, the process-group ownership seams the policy shares,
and the shared teardown modules own one responsibility each:

| Module                                     | Responsibility                                                                                   |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `cuprum/_supervise.py`                     | The supervisor entry point and its stdlib-only import graph                                      |
| `cuprum/_supervisor_runtime.py`            | Composition of supervisor startup and command supervision                                        |
| `cuprum/_supervisor_startup.py`            | Descriptor arguments, subreaper setup, request validation and child-list discovery               |
| `cuprum/_supervisor_supervision.py`        | Command spawn, supervision, cleanup and reaping                                                  |
| `cuprum/_supervisor_spawn_request.py`      | Host configuration and bounded encoding of command inputs                                        |
| `cuprum/_supervisor_signals.py`            | The supervisor's signal dispositions and wake-up pipe                                            |
| `cuprum/_supervisor_standard_streams.py`   | Release inherited standard streams                                                               |
| `cuprum/_supervisor_failure_reclaim.py`    | Use the cleanup ledger to stop and reap the command when supervision fails after process startup |
| `cuprum/_supervisor_attachment_cleanup.py` | Bound raw supervisor settlement and recover cleanup records after pipe attachment fails          |
| `cuprum/_wait4_process_pipe_release.py`    | Close connected transports and remaining pipe files after failed attachment                      |
| `cuprum/_supervisor_spawn.py`              | Host-side supervisor spawn through the memfd request and the startup handshake                   |
| `cuprum/_supervisor_process.py`            | The host process handle for the command's PID, stdio pipes and wait operations                   |
| `cuprum/_supervisor_signal_routing.py`     | Host signal requests over the control channel and direct supervisor fallback                     |
| `cuprum/_supervisor_record_reader.py`      | Channel reads and record decoding without state publication                                      |
| `cuprum/_supervisor_record.py`             | The supervisor's records, the command's status and usage, and cleanup bookkeeping                |
| `cuprum/_supervisor_protocol.py`           | Frame encoding and decoding, record decoding and validation                                      |
| `cuprum/_supervisor_records.py`            | Wire record type declarations                                                                    |
| `cuprum/_supervisor_channel.py`            | The async frame reader over the control socket                                                   |
| `cuprum/_supervisor_control.py`            | The control-channel wait, its selector, and the incremental request decoder                      |
| `cuprum/_supervisor_handshake.py`          | The bounded read of the supervisor's first record                                                |
| `cuprum/_supervisor_reclaim.py`            | Stopping, reaping, and reporting a supervisor whose startup handshake did not complete           |
| `cuprum/_supervisor_messages.py`           | Rendering and sending supervisor records, including failure diagnostics                          |
| `cuprum/_supervisor_payload.py`            | The compound environment and resource-usage validators                                           |
| `cuprum/_supervisor_validation.py`         | The scalar and list validators for every control record                                          |
| `cuprum/_supervisor_fds.py`                | Descriptor relocation, so supervisor internals stay out of 0, 1, and 2                           |
| `cuprum/_supervisor_errors.py`             | The constants and errors shared by the wrapper and its teardown                                  |
| `cuprum/_supervisor_pipes.py`              | The host-side stdio helpers behind `communicate()`                                               |
| `cuprum/_supervisor_cleanup.py`            | Direct-child scanning, signal delivery, and the cleanup ledger                                   |
| `cuprum/_supervisor_cleanup_round.py`      | One cleanup round's decisions and escalation                                                     |
| `cuprum/_supervisor_teardown.py`           | Host-side teardown and the bounded allowance                                                     |
| `cuprum/_supervisor_failures.py`           | Translation of failure records into host exceptions                                              |
| `cuprum/_supervisor_diagnostics.py`        | The final-record diagnostic predicate and the supervisor-failure record                          |
| `cuprum/_supervised_cleanup_report.py`     | The supervised cleanup records and their bounded `group_teardown` outcomes                       |
| `cuprum/_subprocess_stream_direct.py`      | The direct reconciliation routes, their cleanup allowance, and the release they owe              |
| `cuprum/_subprocess_stream_reconcile.py`   | The policy split choosing a bounded or unbounded streamed reconciliation                         |
| `cuprum/_subprocess_stream_settlement.py`  | The bounded settlement wait, its timer, and the expiry reclamation                               |
| `cuprum/_subprocess_stream_release.py`     | The parked-writer close and the release an abandoned settlement owes                             |
| `cuprum/_stream_drain_bound.py`            | The bounded reader settlement: `_gather_within_window` and `_consumer_awaitable`                 |
| `cuprum/_stream_capture_finalize.py`       | The `_LateIoFinalization` inputs and capture finalization after late I/O                         |
| `cuprum/_stream_late_io.py`                | Pure predicates for whether a line callback or stdin writer overran its work window              |
| `cuprum/_stream_writer_completion.py`      | Recording when the stdin writer actually finished, for the drain's late-work check               |
| `cuprum/_cleanup_windows.py`               | The shared cleanup windows, observation clock, and task-outcome retrieval leaf                   |
| `cuprum/_process_owner_seams.py`           | Typed protocols for processes that publish owners' own readings and actions                      |
| `cuprum/_shielded_cleanup.py`              | The cancellation-safe cleanup primitive every teardown route runs under                          |
| `cuprum/_process_group.py`                 | The liveness probe, the backoff poll, and the capped wait                                        |
| `cuprum/_process_signal.py`                | The signal target and the settlement decision                                                    |
| `cuprum/_process_lifecycle.py`             | The two-phase escalation and the fail-fast stage selection                                       |
| `cuprum/_teardown_policy.py`               | The grace period and the per-process ownership record                                            |
| `cuprum/_subprocess_context.py`            | The policy-to-spawn-argument conversion (`_ownership_spawn_kwargs`)                              |
| `cuprum/_group_teardown.py`                | The unsettled-teardown reports and the `group_teardown` execution event                          |
| `cuprum/_signal_reporting.py`              | The signal-target wrapper `signal_or_publish_refusal` and its refusal report                     |

_Table 8: Supervised-descendant, process-group ownership, and teardown modules._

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
