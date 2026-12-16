# Cuprum roadmap

This roadmap translates the design into actionable increments without calendar
commitments. Phases are ordered and build on one another. Steps group related
workstreams. Tasks are measurable and must meet acceptance criteria to count as
done.

## Unreleased

- [x] Document capture decoding defaults, `REPLACE` locale coercion, and the
  `OWN_GROUP` terminal coupling (issue `#829`): the users' guide states that
  capture decodes as UTF-8 with `errors="replace"` and contrasts it with
  `subprocess.run(..., text=True)`; explains `EnvMode.REPLACE` as excluding
  every inherited variable while still applying the supplied mapping, and notes
  that a platform interpreter may add locale variables at start-up; and records
  that `ProcessGroupPolicy.OWN_GROUP` implies `start_new_session=True`, so it
  cannot provide descendant reclamation and the caller's controlling-terminal
  relationship together; an external supervisor or control group can supply the
  reclamation while the child keeps the caller's session. The decision is
  recorded in
  [ADR-036](adrs/adr-0036-session-leadership-inseparable-from-process-group-ownership.md),
  which amends [ADR-021](adrs/adr-0021-process-group-ownership.md).
  - [x] State the default codec and error handler beside capture, with the
    `subprocess` contrast and an executed example of all three outcomes.
  - [x] Scope the word "empty" for `REPLACE`, including what `UNSET` cannot
    remove, and prove both halves with an executed example.
  - [x] State the session-leadership coupling as a capability choice, with the
    observable `os.getsid(0)` difference and the two honest options for a
    downstream launcher.
  - [x] Gate each clause with a documentation contract test, so a later rewrite
    cannot silently drop it.
- [x] Bounded, supervised teardown for `start_bytes()` (issue `#832`):
  `ExecutionContext.teardown_timeout` bounds the caller's wait for a live byte
  handle's `async with` teardown, and the stop, reap, and settlement continue
  under a supervised task when it expires. The decision is recorded in
  [ADR-037](adrs/adr-0037-bound-a-live-byte-handles-teardown-for-its-caller.md).
  - [x] Add the opt-in context field, appended last and validated on
    construction.
  - [x] Implement the supervised teardown, reusing the existing stop and
    settlement arbitration rather than restating it.
  - [x] Report the overrun on the `teardown_error` event with the bounded
    `reap` operation, and keep the default path untouched.
  - [x] Prove the caller's wait is bounded while the child is still supervised,
    with gated doubles rather than a kernel-level stall.
  - [x] Document the contract, the trade, and the option's interaction with the
    reserved builder keywords.
- [x] Default standalone command stdin to end-of-file (issue `#819`): a
  standalone command that supplies neither a stdin source nor an explicit
  `RunOutputOptions.stdin` target hands its child `devnull`, so it reads zero
  bytes and sees end-of-file at once instead of inheriting the parent's stdin.
  Explicit `StdioTarget.inherit()` still passes the parent's descriptor, an
  explicit `StdioTarget.pipe()` keeps its immediately closed pipe, and the
  pipeline head keeps its existing `DEVNULL`. The decision is recorded in
  [ADR-034](adrs/adr-0034-default-standalone-command-stdin-to-end-of-file.md).
  - [x] Split the plan that meant both "no source" and "inherit" into distinct
    variants, and map both no-writer plans in the spawn layer and the writer
    dispatch.
  - [x] Prove the contract with a real child whose parent stdin is a pipe held
    open, across every standalone entry point and both spawn backends.
  - [x] Correct the pipeline docstrings that claimed the head inherited stdin.
  - [x] Document the migration, including redirected parent input, in the users'
    guide, the migration guide, and the changelog.
- [x] A concurrent live-byte drain (issue `#830`):
  `RunningBytesCommand.drain()` consumes both live readers concurrently and
  reports each stream's actual closure, so an adopter does not have to
  reproduce the concurrency choreography for a child that can fill either
  stream first. The users' guide now leads with the helper, explains the
  backpressure mechanism and why the independent readers remain, and the
  bounded-capture section gains a fail-closed example. The decision amends
  [ADR-032](adrs/adr-0032-owned-live-byte-streams.md).
  - [x] Add the public vocabulary, the reader claim, and the helper without
    changing any existing signature.
  - [x] Supervise both consumers with a sibling-cancelling supervisor, since a
    `TaskGroup` does not cancel siblings for a cancelled consumer.
  - [x] Prove the Ishiban failure with a real-child regression and a
    sequential-reader control, and cover cancellation, contention, and
    recovery deterministically.
  - [x] Rewrite the guide, amend the ADR, and update the design, developer,
    layout, changelog, and migration documents.
- [x] Owned live byte streams (issue `#706`): `SafeCmd.start_bytes()` returns a
  `RunningBytesCommand` whose `stdout` and `stderr` are independent
  `ByteStreamReader`s over lossless, byte-bounded per-stream queues, with
  per-stream EOF, explicit settlement truncation, an eager supervisor, and a
  settled `BytesCommandResult`. The decision is recorded in
  [ADR-032](adrs/adr-0032-owned-live-byte-streams.md), and the motivating
  consumer is
  [leynos/cmd-mox#469](https://github.com/leynos/cmd-mox/issues/469).
  - [x] Record the ownership and reuse decision, and specify the reader,
    closure, and queue contracts in the design.
  - [x] Compose the byte tap and the end-of-stream hook into the single drain,
    and prove the lossless byte bound.
  - [x] Implement the byte handle, its settlement, and the eager supervisor.
  - [x] Prove the contract with real-child, externally supervised scenarios,
    including POSIX process-group containment.
  - [x] Document the interface, its availability, and its limits.

## 0.2.0 — Direct stdin input (issue `#30`)

- [x] `StdinInput` parameter object with mutual-exclusion enforcement in
  `__post_init__` and `resolve(ctx)` encoding helper.
- [x] `_ExecutionState.stdin_data` field; `_stdin_stdio` asks `Popen` for
  `stdin=asyncio.subprocess.PIPE` for every plan cuprum writes to, and maps the
  two no-writer plans explicitly: `DEVNULL` for omitted input and `None` for
  explicit inheritance. Issue `#445` widened the field from `bytes | None` to
  `bytes | StdinStream | None` and moved the PIPE-or-`None` decision out of
  `_SubprocessExecution` into `_subprocess_spawn`, where it reads a
  `_StdinPlan` resolved from the field. Issue `#819` split the plan that once
  meant both "no source" and "inherit" into `_DefaultStdin` and
  `_InheritStdin`, so a standalone command with no input reads end-of-file
  instead of inheriting the parent's stdin; see
  [ADR-034](adrs/adr-0034-default-standalone-command-stdin-to-end-of-file.md).
  An explicit `StdioTarget.pipe()` on stdin with no source still resolves to
  `_PipeStdin` and gets a library-owned pipe nothing writes to, closed for EOF.
- [x] Concurrent stdin writer task (`_spawn_stdin_writer` / `_write_stdin`)
  with `stdin_error` event emission, `cuprum.stdin` logging, and
  `cuprum_stdin_bytes_total` / `cuprum_stdin_errors_total` metrics for
  throughput and failure tracking.
- [x] `_build_stream_config` and `_handle_stream_timeout` helpers extracted to
  reduce `_run_subprocess_with_streams` complexity.
- [x] `_execute_with_hooks` helper extracted from `SafeCmd.run`.
- [x] `RunOutputOptions` parameter object replacing flat `capture` / `echo`
  kwargs on `SafeCmd.run` and `run_sync`.
- [x] `IOOptions` retained as a deprecated alias for `RunOutputOptions`.
- [x] Streaming stdin and explicit standard-stream redirection (issue `#445`):
  `StdinStream` pulls an async producer one chunk at a time under backpressure;
  `RunOutputOptions.stdout` and `.stderr` accept a `StdioTarget` that names a
  library-owned pipe, the parent's stream, a file cuprum opens and closes
  around the spawn, or a borrowed descriptor cuprum never closes; contradictory
  combinations are rejected at construction.

## 1. Foundation

Focus: Establish the typed core, scoped safety model, and reliable
single-command execution.

### 1.1. Typed command core

- [x] 1.1.1. Introduce the `Program` NewType and a curated catalogue module with
  a default allowlist; block unknown executables by default.
  - [x] Cover allowlist defaults and rejection paths with unit tests.
- [x] 1.1.2. Add `sh.make` to construct `SafeCmd` instances with typed argv
  handling and minimal builder examples.
  - [x] Document the expected builder pattern in `docs/users-guide.md`.

### 1.2. Execution runtime

- [x] 1.2.1. Implement async `SafeCmd.run` with capture/echo toggles, env/cwd
  overrides, structured result object, and cancellation that sends terminate
  then kill after a grace period.
  - [x] Add integration tests asserting cleanup on cancellation.
- [x] 1.2.2. Provide `run_sync` that mirrors async behaviour by driving the
  event loop and ensures identical error and result semantics.
  - [x] Cover parity with tests.
- [x] 1.2.3. Add typed inherited, overlay, and replacement environment
  policies, including explicit deletion and shared single-command and pipeline
  rendering ([#434](https://github.com/leynos/cuprum/issues/434)).
- [x] 1.2.4. Make captured single-command output visible in the type system and
  keep pipeline and timeout limits explicit
  ([#515](https://github.com/leynos/cuprum/issues/515)).
  - [x] Add the runtime `CapturedResult` and checked
    `CommandResult.require_captured()`.
  - [x] Add capture-sensitive `SafeCmd` overloads and pinned `ty` fixtures.
  - [x] Complete boundary tests, documentation, and release notes.

### 1.3. Context and hooks

- [x] 1.3.1. Add `CuprumContext` backed by a `ContextVar`, supporting allowlist
  narrowing plus before/after hooks with deterministic ordering and `.detach()`.
  - [x] Test nesting across threads and async tasks.
- [x] 1.3.2. Ship a basic logging hook emitting start/exit events compatible
  with `logging` and wire it through context registration.
  - [x] Document hook usage patterns.

## 2. Pipelines and observability depth

Focus: Provide pipeline execution, richer events, and concurrency helpers.

### 2.1. Pipeline execution

- [x] 2.1.1. Implement `Pipeline` composition via the `|` operator with
  streaming between stages and backpressure handling; expose exit metadata per
  stage.
- [x] 2.1.2. Report the first non-zero exit in completion order, breaking
  ties within one `asyncio.wait` batch by ascending stage index. Trigger
  fail-fast termination of other eligible stages only when the first failure
  precedes the final position. Cover early, middle and final failures with
  tests.

These completed tasks cover command-only chains. [Section 17][flow-plan]
proposes typed host stages alongside that contract.

### 2.2. Structured events and telemetry

- [x] 2.2.1. Expand execution events to include stdout/stderr line emissions,
  timings, and tag metadata; add `sh.observe` (or equivalent) registration.
- [x] 2.2.2. Provide example adapters for `logging`, Prometheus-style metrics,
  and OpenTelemetry traces, ensuring hooks remain optional and non-blocking.
- [x] 2.2.3. Add the opt-in `cuprum.sinks.GitHubActionsSink` presentation
  adapter (issue `#360`): a `RunOutputOptions.sink` protocol in
  `cuprum.sinks.base`, Actions group framing with a stop-commands lease, one
  `::error::` annotation per failed run, session lifecycle integration on every
  command and pipeline terminal path, and users' guide plus ADR-013
  documentation.
  - [x] Document the sink in the users' guide and record the decision in
    `docs/adrs/adr-0013-opt-in-github-actions-presentation-sink.md`.

### 2.3. Concurrency helpers

- [x] 2.3.1. Add helper to run multiple `SafeCmd` instances concurrently with
  optional concurrency limits, while preserving hook semantics and aggregated
  results.
  - [x] Document common patterns alongside examples.

## 3. Builders and ergonomics

Focus: Enrich the ecosystem around builders and optional ergonomics without
compromising explicitness.

### 3.1. Builder library and validation

- [x] 3.1.1. Publish a core builder set for common tools (git, rsync, tar) using
  typed argument helpers such as `SafePath` and `GitRef`, with validation.
  - [x] Add unit tests that exercise validation and builder output.
- [ ] 3.1.2. Provide a scaffold and guidance for project-specific builders,
  including a template module and checklist in `docs/users-guide.md`.

### 3.2. Optional sugar and compatibility

- [ ] 3.2.1. Introduce an opt-in registration API for attribute-style access
  (for example, `sh.register("ls", LS)`), preserving allowlist enforcement and
  documenting when to avoid the sugar.
- [ ] 3.2.2. Supply static-analysis support (type stubs or a mypy plugin) that
  keeps attribute-style commands type-safe; include sample configuration.
- [x] 3.2.3. Add `ProgramCatalogue.from_programs()` so a standalone script can
  build a single-project catalogue without spelling out `ProjectSettings` and
  the `ProgramCatalogue(projects=(...))` wrapper
  ([#396](https://github.com/leynos/cuprum/issues/396)).
  - [x] Accept programs as `Program` values or strings, derive the default
    project name from their base names, and reject an empty call.
  - [x] Default `ProjectSettings.documentation_locations` and `noise_rules` to
    empty tuples so a one-program project needs no ceremony.
- [x] 3.2.4. Add `ProgramCatalogue.from_project()` so callers with a prepared
  `ProjectSettings` can build a single-project catalogue without repeating the
  `ProgramCatalogue(projects=(...))` wrapper
  ([#374](https://github.com/leynos/cuprum/issues/374)).

### 3.3. Configuration and policy

- [ ] 3.3.1. Add policy toggles for allowlist narrowing, unsafe namespace
  warnings, and default echo behaviour; ensure defaults remain safe and test
  policy interactions. Scoped *executable bindings* ([#440]) are deliberately
  not part of this item: a toggle narrows or widens the existing allowlist
  policy, whereas a binding answers a different question — which executable a
  program that is already permitted runs — and lives on the execution context
  rather than in the policy switch set.
- [ ] 3.3.2. Document policy switches and recommended defaults in
  `docs/users-guide.md` and add release notes describing the migration path for
  existing users.

### 3.4. Execution timeouts

- [x] 3.4.1. Add `timeout` parameters to `SafeCmd.run` / `run_sync` and
  `Pipeline.run` / `run_sync`, matching `subprocess.run` semantics and
  surfacing a `TimeoutExpired` exception with partial output when captured.
- [x] 3.4.2. Introduce scoped runtime defaults via `CuprumContext` so a timeout
  can be set once per scope (for example, `sh.scoped(ScopeConfig(timeout=…))`).
  Precedence should be explicit timeout > `ExecutionContext.timeout` >
  `ScopeConfig.timeout` (scoped default).
- [x] 3.4.3. Add unit and behavioural tests for single-command and pipeline
  timeouts, including cleanup behaviour and partial output capture. Ensure a
  test covers `ExecutionContext(timeout=None)` falling through to the scoped
  default (rather than disabling timeouts). Document usage and semantics in
  `docs/users-guide.md`.

### 3.5. Command composition helpers

This step answers whether four generic argv shapes — a presence flag, an option
value, a repeated option, and a separated positional operand — can be composed
from one vocabulary that in-tree and adopter-written builders share. Its
outcome is the reusable layer the lading adoption assessment §6.4 asks for:
typed construction without a tool-specific schema. The project-builder scaffold
in 3.1.2 can then present this vocabulary as its assembly layer. See
[RFC 0002](rfcs/rfc-0002-command-composition-helpers.md).

- [ ] 3.5.1. Add `cuprum/sh/compose.py` with `OptionSpelling`, `flags`,
  `option`, `repeated_option`, and `separated_operands`, re-exported from
  `cuprum.sh`.
  - See RFC 0002 §"The helper vocabulary".
  - Success: each helper returns `tuple[str, ...]` that splats into
    `SafeCmdBuilder` unchanged, an empty input returns `()`, and a value
    outside `ArgValue` raises the same `TypeError` wording `sh.make` raises.
- [ ] 3.5.2. Make `build_argv` reject keyword flags that would follow the
  separator `separated_operands` emits.
  - Requires 3.5.1.
  - Success: a keyword flag after a helper-composed separator raises
    `TypeError` naming the fix, `build_argv("-f", "--", check=True)` is
    accepted because a literal `--` is an option value rather than a
    separator, and a call without a separator, or with a separator and no
    keyword, produces the same tuple as today.
- [ ] 3.5.3. Migrate `git_status`, `git_checkout`, and `tar_create` to the
  helpers, leaving every emitted argv unchanged.
  - Requires 3.5.1.
  - Success: the existing builder unit, property, and real-tool suites pass
    without an assertion changing.
- [ ] 3.5.4. Add an end-to-end suite that composes a git, an rsync, and a tar
  command from the helpers, compares each composed argv with the handwritten
  builder's, and runs the real tool on a leading-dash operand.
  - Requires 3.5.1 and 3.5.3.
  - Success: a `--checkpoint=1` source is archived as a file, not parsed as an
    option, and the suite skips per tool exactly as
    `test_builder_operand_separation.py` does.
- [ ] 3.5.5. Document the vocabulary in the users' guide and the scripting
  standards, append the ADR-020 addendum recording that RFC 0002 supersedes the
  positional `"--check"` workaround, and add a changelog entry.
  - Requires 3.5.1 and 3.5.2.
  - See adrs/adr-0020-typed-argument-contract-for-sh-make.md.

## 4. Performance extensions

Focus: Provide optional Rust-based stream operations for high-throughput
scenarios whilst maintaining pure Python as a first-class pathway.

### 4.1. Build system integration

- [x] 4.1.1. Add maturin as an optional build backend alongside `uv_build`;
  configure `pyproject.toml` to support both pure Python and native wheel
  builds.
- [x] 4.1.2. Create a `rust/` directory with a Cargo workspace; implement
  minimal PyO3 bindings exposing `is_available()` stub and verify import from
  Python.
- [x] 4.1.3. Extend the CI matrix to build native wheels for Linux (x86_64,
  aarch64), macOS (x86_64, arm64), and Windows (x86_64) using maturin. Windows
  arm64 is tracked in 8.5.1.
- [x] 4.1.4. Add a pure Python fallback wheel job that excludes native code;
  verify both wheel types install correctly and coexist in the same environment.

### 4.2. Core pump extension

- [x] 4.2.1. Implement `rust_pump_stream()` with GIL release, configurable
  buffer size (default 64 KB), and proper error propagation to Python
  exceptions.
  - [x] Add unit tests covering normal operation and error paths.
- [x] 4.2.2. Implement `rust_consume_stream()` with incremental UTF-8 decoding
  matching Python pathway behaviour for `errors="replace"` semantics; verify
  parity with edge-case tests.
- [x] 4.2.3. Add Linux-specific `splice()` code path with runtime detection;
  fall back to read/write loop on unsupported platforms or file descriptor
  types.
- [x] 4.2.4. Create `cuprum/_backend.py` dispatcher with
  `CUPRUM_STREAM_BACKEND` environment variable support (`auto`, `rust`,
  `python`); cache availability check results for performance.
  - [x] Issue `#128`: route `cuprum.is_rust_available()` through the same
    cached resolver used by dispatch to eliminate divergent availability
    results.

### 4.3. Test infrastructure

- [x] 4.3.1. Parametrize existing stream unit tests (`test_pipeline.py`) to run
  against both Python and Rust pathways using a `stream_backend` fixture; skip
  Rust tests when the extension is unavailable.
- [x] 4.3.2. Add behavioural parity tests verifying identical output for edge
  cases: empty streams, partial UTF-8 sequences at chunk boundaries, broken
  pipes, and backpressure scenarios.
- [x] 4.3.3. Create integration tests for pathway selection logic including
  environment variable overrides, forced fallback, and error handling when Rust
  is requested but unavailable.
- [x] 4.3.4. Add property-based tests using Hypothesis for stream content
  preservation across random payloads and chunk boundaries.

### 4.4. Benchmarking CI

- [x] 4.4.1. Create a benchmark suite using `pytest-benchmark` for
  microbenchmarks (pump latency, consume throughput) and `hyperfine` for
  end-to-end pipeline throughput measurement.
- [x] 4.4.2. Define benchmark scenarios: small (1 KB), medium (1 MB), large
  (100 MB) payloads; single-stage and multi-stage pipelines; with and without
  line callbacks.
- [x] 4.4.3. Add a CI job that runs benchmarks on pull requests and main branch
  pushes; store results as JSON artefacts and fail if the Rust pathway
  regresses beyond a 10% threshold.
- [x] 4.4.4. Generate benchmark comparison report (Python vs Rust) and publish a
  summary table to the GitHub Actions workflow summary.
- [x] 4.4.5. Complete issue `#58` by guarding parent-side tee profiling backend
  selection with a process-wide lock plus same-thread reentrancy rejection, and
  document the selector contract for benchmark workers.

### 4.5. Documentation

- [x] 4.5.1. Extend `docs/cuprum-design.md` with Section 13 covering Rust
  extension architecture, API boundary, fallback strategy, and performance
  characteristics.
- [x] 4.5.2. Add performance guidance to `docs/users-guide.md` explaining when
  to use each pathway, how to configure selection via environment variable, and
  expected throughput improvements.
- [x] 4.5.3. Document build prerequisites (Rust toolchain 1.85+, cargo,
  maturin) for contributors building from source with native extensions.
- [x] 4.5.4. Add a troubleshooting section for common issues: missing wheels on
  exotic platforms, forced fallback behaviour, and benchmark result
  interpretation.

## 5. Reclaim the pure-Python consume hot path

Idea: if the cheap, Rust-free tuning that the tee profiling baseline identified
— a larger read size and a lean per-line event path — lands before any consume
dispatcher, the Rust bridge must prove itself against an already-tuned Python
baseline. This keeps the 20% acceptance gate honest rather than crediting Rust
for wins a one-line Python change already captures.

This phase turns the baseline's two pure-Python findings into shipped
improvements: the read-size plateau (about a 20% win on every parent-side
consume path) and the per-line observe-hook dispatch cost (the dominant
tee-path cost when line callbacks are active). Both are independent of the Rust
extension and deliver value on their own.

### 5.1. Bank the read-size win on every parent-side consume path

This step answers how much consume overhead a buffer-size bump alone reclaims
and where it plateaus. Its outcome sets the tuned Python baseline that the
consume dispatcher in phase 6 must beat. See
tee-hotpath-profiling-baseline-2026-06-12.md §1 (Table 3) and
adrs/adr-0002-additional-rust-components.md Proposal 3.

- [x] 5.1.1. Raise `_READ_SIZE` (`cuprum/_streams_pump.py:29`) from 4 KiB to
  the profiled plateau in the 16-64 KiB range, choosing the value from a fresh
  read-size sweep rather than assuming the baseline number.
  - Update
    `test_stream_preserves_random_payloads_around_python_read_size_boundary`
    (`cuprum/unittests/test_stream_property_based.py`) to exercise chunk
    boundaries around the new size through a real two-stage subprocess pipeline
    on both backends, with more than one upstream write and an external
    expected-byte oracle.
  - Success: the `tee-devnull-nocb-s1` scenario median wall time is at least 20%
    lower than the same-session 4 KiB control, with no parity regressions, and
    the chosen value plus its benchmark artefact are recorded alongside the
    baseline document. The 15-round sweep selected 64 KiB: the median tee
    improvement was 22.9997% (95% paired-bootstrap interval 22.5508% to
    23.2037%). The value remains guarded by the inclusive 16-64 KiB V4 range
    assertion. See
    `tee-hotpath-read-size-sweep-2026-08-29.md`.

### 5.2. Make per-line event emission cheap for line-callback workloads

This step answers whether the roughly 46x line-callback slowdown can be cut by
removing per-line work from the observe-hook path without changing observable
event semantics. Its outcome informs whether per-line events ever need to
become opt-in. See tee-hotpath-profiling-baseline-2026-06-12.md §5 (Table 4).

- [x] 5.2.1. Hoist the invariant `ExecEvent` / `_EventDetails`
  (`cuprum/events.py:31`, `cuprum/_pipeline_types.py:40`) fields out of the
  per-line path in `_StageObservation.emit` (`cuprum/_pipeline_types.py:62`),
  precomputing programme, argv (`SafeCmd.argv_with_program`,
  `cuprum/sh.py:363`), cwd, env, and pid once per stream rather than per line.
  Done as `_LineEventEmitter` in `cuprum/_line_event_emitter.py`, one per
  observed stream, built after spawn; evidence in
  `docs/tee-hotpath-line-event-emission-5-2-1.md` with the raw captures under
  `docs/profiling/5-2-1-line-event-emission/`.
  - Success: per-line emission no longer reconstructs invariant fields, the
    callback scenario's dataclass-construction share falls to no more than 30%
    of the consume subtree in a committed profiler artefact, and emitted event
    payloads are unchanged.
  - Met, with one residual. The invariant fields are genuinely precomputed, but
    a per-line `ExecEvent` construction still remains — that is precisely what
    floors the achievable share, and it is recorded as a residual against this
    criterion rather than counted as met in full.
  - Met at **29.9087%** — the median of three matched control/candidate pairs,
    against a control measuring 34.2928%, with a candidate spread of 0.0423
    points. The threshold was 10%, then 28%, then 30%, revised each time with
    user approval; the derivations behind both revisions are in
    `docs/execplans/5-2-1-hoist-the-invariant-exec-event-and-event-details.md`.
  - The criterion has two properties that must not be rediscovered as defects
    when this gate is next re-run. Its **margin is thin** — the tightest pair
    clears by 0.0586 points — and the metric **inverts**, because removing
    pre-constructor work shrinks the denominator and so *raises* the share. In
    particular item 5.2.2 moved the share to 29.3436% **by succeeding**, which
    is why it must be judged on its own criterion rather than this one.
    The analysis, the rejected designs, and the full decomposition are in
    `docs/tee-hotpath-line-event-emission-5-2-1.md`.
- [x] 5.2.2. Remove the per-hook `inspect.isawaitable` call from the per-line
  path in `_emit_exec_event` (`cuprum/_observability.py:111`) by deciding from
  the hook's result rather than classifying the hook at registration.
  - Requires 5.2.1.
  - Success: known-sync hooks dispatch without per-line awaitable detection,
    async hooks retain identical scheduling behaviour, and a committed profiler
    artefact shows `inspect.isawaitable` contributes 0 sampled frames in the
    per-line hot path.
  - Met. A `None` result is dismissed by identity, a native coroutine is
    recognized by exact type, and only the remaining shapes reach
    `inspect.isawaitable`. Three matched control/candidate pairs put the
    detector at 1,932–2,207 sampled frames in the control and **0** in every
    candidate, with 27,660–29,455 anchored samples in the candidate against a
    14,000 floor. The construction share rose from a 28.1409% control median to
    29.3436% by succeeding, as 5.2.1 predicted; the unprofiled `cb` ratio and
    the microbenchmark are in
    `docs/tee-hotpath-observe-hook-dispatch-5-2-2.md`.
  - Follow-up candidate: the `observe_hook_task_scheduled` debug record builds
    its message arguments and `extra` mapping for every scheduled task even
    when debug logging is disabled. Measuring that cost and, if worthwhile,
    guarding it is a separate change.
- [x] 5.2.3. Add a combinatorial event-parity suite proving the optimized path
  is behaviour-preserving across the hook-type and stream-mode matrix.
  - Requires 5.2.1 and 5.2.2.
  - Cover sync and async hooks crossed with capture, echo, and line-callback
    modes.
  - Success: emitted event payloads (programme, argv, cwd, env, pid, line, and
    timestamp semantics) are equivalent before and after the optimization for
    every combination in the matrix.
  - Outcome: `tests/helpers/event_parity/` runs the full product of four hook
    kinds, eight output modes, and three subjects (96 cells) plus 16 byte-mode
    and concurrent items, each one real run judged against one specification.
    Each optimization was validated within its own pair of single-commit trees
    on Python 3.12 and 3.14 with zero violations and matching examined counts;
    the five emitter-field faults (programme, argv, cwd, env, pid) are rejected
    in every non-silent cell of both post-optimization trees. See the
    [developers' guide][event-parity-guide] and the completed execution plan
    `docs/execplans/5-2-3-combinatorial-event-parity-suite.md`.

## 6. Trustworthy, accelerated capture-only consume (issues `#90`, `#127`)

Idea: if a narrowly scoped capture-only consume dispatcher clears the 20%
wall-time gate the baseline projects from the roughly 51% capture double-touch
— measured against the tuned phase 5 baseline — Cuprum can route the measured
hotspot through Rust while keeping Python as the behavioural reference. If it
cannot clear the gate, `rust_consume_stream` stays inert and the negative
result is recorded.

Issue `#127` deliberately took the annotate-first fork: `rust_consume_stream`
is shipped, tested, and documented as "implemented but not integrated", guarded
by tests that fail if production code routes through it. This phase resolves
that ambiguity by either wiring the dispatcher symmetric to
`_pump_stream_dispatch` or recording why the gate was not met. Issue `#90`
(proptest at the PyO3 boundary) is folded in as the correctness de-risking step.

### 6.1. Harden the PyO3 stream boundary so Rust and Python are interchangeable

This step answers whether `rust_pump_stream` and `rust_consume_stream` map
errors and decode identically to Python across the full input domain, not just
scenario fixtures. Its outcome is the correctness foundation the dispatcher
relies on. See issue `#90`, tee-hotpath-profiling-baseline-2026-06-12.md §§3-4,
and adrs/adr-0002-additional-rust-components.md (decoding-drift and
FD-ownership risks).

- [x] 6.1.1. Introduce a `RustStreamError` enum in `rust/cuprum-rust/src/lib.rs`
  and convert it to PyO3 errors at a single boundary point.
  - Success: invalid `buffer_size` raises `ValueError` and I/O failures raise
    `OSError`, with the conversion centralized rather than scattered across call
    sites.
- [x] 6.1.2. Add proptest parity and error-mapping coverage at the boundary.
  - Requires 6.1.1.
  - Cover empty, ASCII, and 2-, 3-, and 4-byte UTF-8 payloads, invalid bytes
    replaced with U+FFFD, and payloads around 1 MiB, plus default-versus-explicit
    `buffer_size` equivalence.
  - Success: proptest proves Rust-versus-Python consume parity across the
    generated domain with shrinking enabled and regression seeds committed.

### 6.2. Establish the wall-time acceptance gate against the tuned baseline

This step answers whether native read-and-decode beats the tuned Python consume
by the 20% the ADR requires, on the one eligible scenario. Its outcome decides
whether wiring proceeds at all. See adrs/adr-0002-additional-rust-components.md
Phase 2, tee-hotpath-profiling-baseline-2026-06-12.md §"Implications" item 1,
and roadmap step 4.4.

- [ ] 6.2.1. Add a Rust-versus-Python consume dispatcher benchmark for the
  fd-backed, UTF-8/replace, capture-only, no-echo, no-callback scenario,
  measured against the phase 5 tuned baseline.
  - Requires phase 5, 6.1.1, and 6.1.2.
  - Success: the benchmark reports median wall time for both paths and publishes
    it to the workflow summary; the gate passes only when the Rust median is at
    least 20% lower on the eligible path, small-output fallback scenarios stay
    within a 5% median wall-time regression budget, Python/Rust parity is
    confirmed before any Rust routing, and the verdict (pass or fail) is recorded
    in adrs/adr-0002-additional-rust-components.md.

### 6.3. Wire `_consume_stream_dispatch` and route capture through it

This step answers whether consume dispatch can reuse the pump-dispatch shape
with a strict eligibility predicate and transparent fallback. It proceeds only
if the gate in 6.2 passed. See `cuprum/_pipeline_streams.py:290`
(`_pump_stream_dispatch`) and the `_StreamConfig` fields in
`cuprum/_streams.py`.

- [ ] 6.3.1. Implement `_consume_stream_dispatch` mirroring
  `_pump_stream_dispatch`, with an eligibility predicate over `_StreamConfig`:
  `capture_output and not echo_output`, UTF-8 `encoding`,
  `errors == "replace"`, no line callback (`on_line is None`), and an
  extractable reader FD; otherwise fall back to the Python `_consume_stream`.
  - Requires 6.1.1 and 6.2.1.
  - Route the consume call sites at `cuprum/_subprocess_execution.py:229,236`
    and
    `cuprum/_pipeline_stage_streams.py:71,94` through the dispatcher.
  - Success: a backend-selection test proves Rust is engaged only when the
    predicate holds and `get_stream_backend()` is `RUST`, and that dispatch falls
    back to Python when the extension is absent, the FD is unavailable, or the
    config is ineligible (verified with a monkeypatched fake and call-count
    assertions).
- [ ] 6.3.2. Remove the inert-status markers and invert the guards now that
  production routes through the symbol.
  - Requires 6.3.1.
  - Update the `rust_consume_stream` docstring in `cuprum/_streams_rs.py`, and
    flip `test_rust_consume_stream_not_referenced_in_production` and
    `test_rust_consume_stream_docstring_not_integrated`
    (`cuprum/unittests/test_rust_consume_integration_guard.py`) to assert the
    wired state.
  - Success: `make check-fmt lint test` is green with the guards asserting
    production routing rather than its absence.
- [ ] 6.3.3. Add a combinatorial fallback E2E suite across the eligibility
      matrix.
  - Requires 6.3.1.
  - Cover backend (`auto`, `rust`, `python`) crossed with capture, echo,
    line-callback, encoding (UTF-8 and non-UTF-8), error policy (`replace` and
    `strict`), and reader kind (fd-backed versus in-memory).
  - Success: every ineligible combination produces byte-identical output to the
    Python reference, and only the single eligible combination engages Rust.

### 6.4. Reflect the outcome in the ADR and the guides

This step answers how readers learn the symbol's true status, whichever way the
gate fell. See adrs/adr-0002-additional-rust-components.md Phase 2,
cuprum-design.md §13, and docs/users-guide.md.

- [ ] 6.4.1. Record the phase 6 outcome in the documentation set.
  - Requires 6.2.1 in all cases. The passed-gate branch also requires 6.3.2.
  - If the gate passed: mark ADR-002 Phase 2 as integrated, update the
    design-doc
    §13 diagrams and prose, and describe the consume eligibility conditions and
    transparent fallback in the users' guide.
  - If the gate failed: record the measured shortfall, keep the inert
    annotation,
    and note the negative result so the symbol is not mistaken for a wired bridge.
  - Success: no documentation describes `rust_consume_stream` in a way that
    contradicts its actual production status.

## 7. Raw-sink echo and tee acceleration (ADR-002 Proposal 2)

Idea: if a Rust raw-sink echo and tee helper removes the Python read-write loop
for fd-backed sinks, the echo and tee paths gain the same native benefit as the
pump. The baseline predicts PTY echo cost is kernel-side, so this slice must
prove where the helper actually helps and refuse to promise wins it cannot
deliver.

This phase extends the established Rust pathway to the echo and tee directions
rather than building a parallel path, reusing the boundary hardening from step
6.1. See adrs/adr-0002-additional-rust-components.md Phase 3 and Proposal 2.

### 7.1. Profile and bound the raw-sink opportunity before building

This step answers which sink types a native echo and tee loop actually
accelerates, given that PTY cost is kernel-side. Its outcome scopes the helper
and prevents building dispatch for sinks it cannot help. See
tee-hotpath-profiling-baseline-2026-06-12.md §"Implications" item 4 and Table 2
(`echo-pty-nocb-s1` at 33 s).

- [ ] 7.1.1. Extend the profiling harness to compare the Python loop with a
  prototype native raw-sink loop across devnull, text-blackhole, and PTY sinks.
  - Success: a documented verdict names which sink kinds clear a 20% gate, with
    PTY explicitly characterized as kernel-bound and excluded from dispatch if it
    does not clear the gate.

### 7.2. Ship the raw-sink helper behind capability checks for qualifying sinks

This step answers whether the native helper can accelerate qualifying sinks
while falling back transparently for the rest. See
adrs/adr-0002-additional-rust-components.md Proposal 2 and cuprum-design.md §13.

- [ ] 7.2.1. Implement the Rust raw-sink echo and tee helper with FD capability
  detection and Python fallback, routing only the sink kinds qualified by 7.1.1.
  - Requires 6.1.1 and 7.1.1.
  - Success: qualifying fd-backed sinks route through Rust with parity to
    Python;
    non-qualifying sinks (including PTY unless 7.1.1 qualified it) fall back
    transparently; and the open question of which raw sink types qualify is
    resolved in adrs/adr-0002-additional-rust-components.md.

## 8. Deferred reliability and native-orchestration extensions

Idea: if the consume and echo acceleration paths are already trustworthy and
boring to operate, the remaining native-orchestration bets and the latent
reliability issues the baseline surfaced can be evaluated on their own merits
rather than gating the acceleration work.

### 8.1. Close the Rust pump file-descriptor close race

This step aims to remove a silent failure observed by the baseline on the
shipped pump path. See tee-hotpath-profiling-baseline-2026-06-12.md
§"Incidental findings" item 1 and adrs/adr-0002-additional-rust-components.md
(FD ownership risk).

The panic-unwind FD ownership hazard tracked under `#125` is **resolved**.
`with_borrowed_reader` now wraps the borrowed reader in `ManuallyDrop`, so a
caller-owned reader FD stays open on both success and panic-unwind;
`pump_stream` and `consume_stream` route through the helper, and
`rust/cuprum-rust/src/lib_tests.rs` regression-tests that the borrowed FD
survives both normal and panicking operations. The implementation is complete;
formal ownership verification is tracked separately by the active issue `#89`,
which now carries a bounded Kani proof of the borrowed-reader and
consumed-writer invariants.

- [x] 8.1.1. Fix the silent `OSError: [Errno 9] Bad file descriptor` raised from
  `_UnixWritePipeTransport._call_connection_lost` during Rust pump shutdown.
  - Completion evidence (2026-08-24): `_run_rust_pump` gives native code a
    duplicate writer descriptor while asyncio retains the original. Python
    closes the duplicate only when blocking-mode setup or executor submission
    fails; after submission, the `_streams_rs` shim closes it on native-load or
    platform-preparation failure, or transfers it to Rust, which closes the
    received resource. Reader resumption and descriptor-mode restoration use
    worker settlement as their boundary, including cancellation. The
    regression tests in
    `cuprum/unittests/test_pump_stream_dispatch_rust_failures.py` reproduce the
    close race and assert clean shutdown without late duplicate closure; the
    ownership contract is recorded in the developers' guide and ADR-002.

- [x] 8.1.2. Add bounded Loom verification for the native-pump lifecycle.
  - Completion evidence (2026-09-16): the dedicated model target exercises the
    event-loop, executor-worker, and completion-callback ownership hand-off
    under `--cfg loom`; it runs a small smoke budget for relevant pull requests
    and a larger daily budget at 17:15 UTC plus an on-demand manual budget.
    The model is separately
    deliverable from [issue #379][issue-379]: it reuses the audited
    borrowed-reader and pump-state seams where available, but does not wait for
    the full unsafe-code extraction. Loom complements Verus/Kani, Miri, and the
    native and Python integration regressions rather than replacing them.

### 8.2. Restore Python-frame attribution in perf captures

This step removes a tooling gap that weakens the evidence base future phases
rely on. See tee-hotpath-profiling-baseline-2026-06-12.md §"Incidental
findings" item 2.

- [ ] 8.2.1. Investigate why distro perf 6.12 drops `py::` trampoline frames in
  `perf script` while resolving them in `perf report`.
  - Success: `stacks.folded` and `summary.json` carry Python-level frames, or
    the
    limitation is documented and the py-spy corroboration workaround is promoted
    to a first-class harness default.

### 8.3. Decide on native subprocess and pipeline orchestration

This step resolves the two heaviest ADR-002 bets, which the design explicitly
defers. See adrs/adr-0002-additional-rust-components.md Proposals 4 and 5
(Phases 4 and 5).

- [ ] 8.3.1. Prototype the synchronous Rust subprocess fast path and record a
  go/no-go decision.
  - Requires phase 6.
  - Success: a benchmark-backed decision is captured in
    adrs/adr-0002-additional-rust-components.md.
- [ ] 8.3.2. Decide whether full native pipeline orchestration graduates from
  deferral.
  - Requires 8.3.1.
  - Success: the decision and its rationale (likely continued deferral) are
    recorded in adrs/adr-0002-additional-rust-components.md.

[Section 17][flow-plan] can reuse eligible native pumps without waiting for
full native orchestration.

### 8.4. Isolate unsafe Rust in audited boundary crates

This step resolves issue #379 by keeping abstract stream policy safe while
placing native descriptor, handle, and syscall obligations behind small
workspace boundaries. See [ADR-011](adrs/adr-0011-audited-rust-boundaries.md)
and [Rust boundary verification](rust-boundary-verification.md).

- [x] 8.4.1. Keep `cuprum-streams` free of unsafe Rust, including test and
  helper targets, and keep `cuprum-rust` limited to the PyO3/maturin hand-off.
  - Success: the safe-crate contract rejects deliberate unsafe probes, the
    workspace allowlist names only approved boundary crates, and Python API,
    optional backend, packaging, and supported-platform behaviour retain
    regression coverage.
- [x] 8.4.2. Maintain native ownership and I/O contracts for borrowed readers,
  uniquely transferred writers, initialized buffers, short or interrupted
  calls, byte accounting, and real cleanup on normal, error, and unwind paths.
  - Success: native Unix/Linux and Windows tests observe descriptor/handle
    effects, EOF, fallback, broken pipes, and setup or cancellation cleanup;
    fault sensitivity detects leaks, double closes, invalid bounds, and bad
    accounting.
- [x] 8.4.3. Run and archive the applicable Verus, Kani, and Miri evidence with
  exact pinned toolchains, bounds, coverage witnesses, exclusions, and trusted
  assumptions.
  - Success: Verus verifies exact production kernels where feasible; Kani is
    used for unsuitable representations with bounded results labelled as such;
    Miri runs applicable isolated targets; CI has affordable pull-request
    checks and documented scheduled or manual heavier validation.

### 8.5. Complete native wheel platform coverage

Native wheels target the CPython 3.12 stable ABI, so each platform needs one
wheel for every supported interpreter. See
[ADR-016](adrs/adr-0016-stable-abi-native-wheels.md).

- [ ] 8.5.1. Publish a Windows arm64 native wheel in a later 0.2.0 beta.
  - Success: the release workflow builds a `cp312-abi3` `win_arm64` wheel, and
    CI installs it and confirms that `is_rust_available()` returns `True`.

## 9. Idle heartbeat for quiet children (issue `#359`)

Idea: a run that emits nothing for minutes is indistinguishable in a CI log
from a run that has wedged, and the caller has no sanctioned way to say so
without polling the child itself. This stage gives output silence a bounded,
opt-in voice on the parent's stderr, without turning the runner into a
supervisor: the heartbeat reports an absence of observed output, never an
absence of progress, and never terminates a child or extends a timeout. It is
the second half of
[leynos/lading#251](https://github.com/leynos/lading/issues/251), whose
subprocess-capture half is already closed.

### 9.1. Give output silence a bounded, opt-in voice

This step answers whether a run that has fallen silent can be given a bounded,
opt-in voice in a CI log without the runner terminating a child, extending a
timeout, or mistaking silence for progress. Its outcome delivers the heartbeat
contract below and leaves the native-consume routing question to 9.1.6.

- [x] 9.1.1. Add `RunOutputOptions(idle_after=…, on_idle=…)` and the
  `cuprum/_idle_heartbeat.py` state machine behind it.
  - Completion evidence (2026-09-14): `idle_after` is a finite, strictly
    positive number of seconds and is `None` (disabled) by default; `on_idle`
    is a synchronous `(elapsed_total, elapsed_idle)` callback, allowed only
    alongside an interval, and any output on a monitored stream resets the
    deadline. The schedule is separated from emission and from the asyncio
    driver, so tests move a controllable monotonic clock instead of sleeping.
    One monitor is owned per run, armed after a successful spawn, and settled
    exactly once through the existing shielded cleanup path.

- [x] 9.1.2. Observe child output without changing what a run retains.
  - Completion evidence (2026-09-14): `_StreamConfig` gained an optional
    `activity` hook invoked immediately after a non-empty raw read in
    `_drain_chunks`, before decoding, echoing, truncation, and line callbacks.
    The parent-consumption gate is now `capture or echo or an idle watchdog
    exists`, applied to the single-command streams, the final pipeline stage's
    stdout, and every stage's stderr. `capture=False, echo=False,
    idle_after=…` therefore drains a child's pipes while leaving `stdout` and
    `stderr` as `None`, and a run that sets neither keeps the existing
    no-stream fast path.

- [x] 9.1.3. Deliver the built-in keepalive and its failure policy.
  - Completion evidence (2026-09-14): `cuprum/_idle_diagnostic.py` renders
    `[cuprum] still running cargo (idle 30s, total 4m10s)` (512-byte bound
    including the newline, ASCII-safe, control-safe, programme name clamped)
    to `ExecutionContext.stderr_sink` or the live `sys.stderr`, resolved when
    the line is due, with a presentation-only separator when the mirrored
    child line it would otherwise join is unfinished. Recorded decision: an
    ordinary callback failure and a destination that refuses the line each
    disable the channel for the remainder of the run with one sanitized
    `cuprum.idle` warning, leaving exit status, capture, and echo untouched;
    `KeyboardInterrupt` and `SystemExit` are never absorbed, and an
    accidentally returned coroutine is closed and reported once.

- [x] 9.1.4. Aggregate a pipeline's silence on one clock.
  - Completion evidence (2026-09-14): a pipeline arms a single monitor when
    its first stage starts and counts only parent-facing output — the final
    stage's stdout and every stage's stderr — so inter-stage transfers do not
    defer it. Recorded decision: the aggregate labels itself
    `pipeline output idle` rather than claiming every child is idle, and
    silence reporting stops when the managed processes have exited rather than
    when their pipes reach end-of-file, so a grandchild holding a descriptor
    open cannot keep a finished run "still running". Inter-stage pumping was
    not modified for a console diagnostic.

- [x] 9.1.5. Cover the contract, the ordering rules, and the aftermath.
  - Completion evidence (2026-09-14): `cuprum/unittests/test_idle_heartbeat*.py`
    pins the option contract, the renderer, the state machine
    (Hypothesis), the drain's activity partition (Hypothesis), the exit paths,
    and concurrent, nested, and pipeline runs; the controlled 30/60/90-second
    sequence produces exactly two notifications, with a real child's
    third-deadline overlap settled by construction rather than by a wall-clock
    race.

- [ ] 9.1.6. Route activity monitoring through any future native consume
  backend, or declare it outside that backend's supported envelope.
  - Requires a native consume dispatcher (issue `#314`).
  - Success: either the backend reports non-empty reads to the run-owned
    tracker, or the feature is disabled for that backend and served by the
    canonical Python fallback, with the boundary recorded in the developers'
    guide. The current implementation needs no new Rust telemetry and no
    per-read cross-language call.

## 10. Free-threaded stable-ABI wheels (after 0.2.0)

Idea: the `cp312-abi3` wheel adopted in
[ADR-016](adrs/adr-0016-stable-abi-native-wheels.md) cannot load on
free-threaded CPython, so those interpreters fall back to the pure Python
wheel. PEP 803 defines `abi3t`, a stable ABI that free-threaded and GIL-enabled
builds of CPython 3.15 and later can both load. If PyO3's `abi3t-py315` feature
and a maturin release that emits `abi3.abi3t` tags can produce one extra wheel
per platform, and the extension and Cuprum's Python layer stay correct without
a GIL, then free-threaded 3.15 users gain Rust acceleration without a
per-interpreter build matrix. This work is out of scope for 0.2.0.

### 10.1. Establish the toolchain and the decision

- [ ] 10.1.1. Confirm the minimum PyO3 and maturin versions that build and tag
  `cp315-abi3.abi3t` wheels, and update the pins in `pyproject.toml`,
  `rust/cuprum-rust/Cargo.toml`, and the wheel workflows together.
  - Success: a prototype build on CPython 3.15 produces a wheel whose file name
    and `WHEEL` metadata carry the `abi3.abi3t` tag set, and the existing
    maturin pin-synchronization tests cover the new pins.
- [ ] 10.1.2. Record the free-threading packaging decision in an ADR that
  amends ADR-016.
  - Requires 10.1.1.
  - Success: the ADR states the wheel set per platform (`cp312-abi3` plus
    `cp315-abi3.abi3t`), whether a version-specific `cp314-cp314t` wheel is
    shipped for free-threaded 3.14 and why, and the conditions under which the
    `cp312-abi3` wheel can later be retired.

### 10.2. Make the extension safe to load without a GIL

- [ ] 10.2.1. Declare the extension module safe to run without the GIL, and
  audit every PyO3 entry point and every Rust structure shared across calls for
  correctness when Python threads call in concurrently.
  - Requires 10.1.2.
  - Success: importing the extension on a free-threaded interpreter leaves
    `sys._is_gil_enabled()` `False` and emits no GIL re-enable warning, and the
    audit is recorded in
    [Rust boundary verification](rust-boundary-verification.md).
- [ ] 10.2.2. Audit Cuprum's Python layer for shared mutable state that relied
  on the GIL, including the backend-resolution caches, observation-hook
  registries, native-pump worker pool, and context variables.
  - Requires 10.1.2.
  - Success: each shared structure is either shown immutable, guarded by an
    explicit lock, or confined to one thread, with the reasoning recorded in
    the developers' guide.

### 10.3. Test rigorously on free-threaded interpreters

- [ ] 10.3.1. Add required free-threaded CI rows that run the full Python and
  extension suites on CPython 3.15t without a `PYTHON_GIL` override, so an
  import that silently re-enables the GIL is detected rather than masked.
  - Requires 10.2.1 and 10.2.2.
  - Success: `make test` passes on 3.15t for both the Python and Rust stream
    backends with the interpreter's GIL re-enable `RuntimeWarning` promoted
    to an error, and a guard test fails if `sys._is_gil_enabled()` becomes
    `True` at any point in the run.
- [ ] 10.3.2. Run the suite in parallel threads with `pytest-run-parallel`,
  and add concurrency stress tests that drive commands, pipelines,
  `run_concurrent`, line observation, and pump and exec observers from many
  threads at once.
  - Requires 10.3.1.
  - Success: repeated threaded runs pass without flaky failures, deadlocks, or
    leaked descriptors, and Hypothesis stateful tests cover concurrent hook
    registration and detachment.
- [ ] 10.3.3. Run the extension-backed suites under ThreadSanitizer on a
  free-threaded interpreter, and extend the Loom models to the concurrent entry
  points identified in 10.2.1.
  - Requires 10.3.1.
  - Success: ThreadSanitizer reports no data races in Cuprum's Rust or Python
    code across the pump, consume, and cleanup paths, and Loom exhausts the
    new models.
- [ ] 10.3.4. Show that byte fidelity and throughput hold without the GIL.
  - Requires 10.3.2.
  - Success: the stream-fidelity property tests pass on 3.15t for both
    backends, and the benchmark suite records free-threaded results beside the
    GIL-enabled baseline without a regression beyond the ratchet threshold.

### 10.4. Build, verify, and publish the wheels

- [ ] 10.4.1. Build a `cp315-abi3.abi3t` wheel on every native platform
  alongside the existing `cp312-abi3` wheel, without renaming required check
  contexts.
  - Requires 10.1.1.
  - Success: each release produces both wheels per platform, and the wheel
    snapshot and tag assertions cover the new wheel.
- [ ] 10.4.2. Verify installer selection and runtime loading across the full
  interpreter matrix.
  - Requires 10.4.1 and 10.3.1.
  - Success: CI installs from a local index containing every published wheel
    and confirms that 3.12, 3.13, and 3.14 select `cp312-abi3`, that 3.15 and
    3.15t select `cp315-abi3.abi3t`, that any interpreter without a matching
    native wheel falls back to the pure Python wheel, and that
    `is_rust_available()` is `True` and a Rust-backed pipeline succeeds
    wherever a native wheel was installed.
- [ ] 10.4.3. Document free-threaded support.
  - Requires 10.4.2.
  - Success: the users' guide lists the supported free-threaded interpreters
    and the wheel each receives, and the changelog records the new wheel.

## 11. Test doubles without a process (RFC 0001)

Idea: if a caller of `run_sync()` can receive the fully resolved invocation —
programme, argv, environment, working directory, stdin, and output options — at
a seam above the process, then a policy module can be tested for what it asked
for, and for what it does with a failure, without a child process, a `PATH`
stub, a handwritten port type, or a bypass of the catalogue check. This is
capability work for adopters: it removes the last reason a test runner
substitutes the process rather than the call. See
[RFC 0001](rfcs/rfc-0001-execution-interception.md). The adopter-parity issue
list for leynos/lading phase 5 is tracked separately in phase 12.

### 11.1. Make the spawn injectable without changing a default run

This step answers whether the already isolated spawn can be lifted behind a
protocol with no behavioural change on the default path. Its outcome is the
permission every later task in this phase depends on. See RFC 0001 §Proposed
design, "The backend protocol" and "Where it is called".

- [ ] 11.1.1. Add `cuprum/backend.py` with the `Invocation` record, the
  `ExecutionBackend` protocol, and `_DirectBackend`.
  - `Invocation` carries the resolved programme, `argv_with_program`,
    environment, cwd, stdin input, `RunOutputOptions`, `ExecutionContext`, and
    tags.
  - Use `backend.py` for the module: the private `cuprum/_backend.py` is taken
    by the stream-backend dispatcher.
  - Success: the existing unit and behavioural suites pass unchanged with no
    backend configured, and `make typecheck` accepts the protocol however the
    `Self`-returning sketch in the RFC is finally spelled.
- [ ] 11.1.2. Move the spawn into `_DirectBackend.execute()`, moved rather than
  duplicated from `_execute_subprocess()`
  (`cuprum/_subprocess_execution.py:295`).
  - Requires 11.1.1.
  - Take the two reads that need the live process with it: the `start` event
    with the real `pid`, and the rusage measurement off the process object.
    Neither is producible without one.
  - Return a normalized outcome record rather than assembling a
    `CommandResult`, so the exit event and the result stay on the calling side
    and are shared by every backend.
  - Success: with the production backend installed, the emitted event sequence
    and the assembled result are byte-identical to the current path.
- [ ] 11.1.3. Re-check a delegated programme against the active scope inside
  `_DirectBackend.execute()` and raise `ForbiddenProgramError` for one outside
  the allowlist.
  - Requires 11.1.2.
  - The check that admitted the original invocation does not cover a
    replacement a substitute supplied, so delegation is a second entry into the
    production path and needs its own.
  - Success: a passthrough that rewrites `program` to an unpermitted path fails
    with the same error a direct run raises, a passthrough that leaves the
    programme alone is unaffected, and the check is exercised for both a named
    programme and an absolute path.
- [ ] 11.1.4. Consult the backend in `_execute_subprocess()` after the
  catalogue and allowlist checks and before the spawn it now delegates, passing
  the production backend as the `real` argument.
  - Requires 11.1.3.
  - Success: a forbidden programme is still rejected by the catalogue, with no
    backend consulted, while a permitted invocation reaches the substitute with
    the effective environment the real path would have spawned with derivable
    from the record, whether the record exposes it as one field or as the
    overlay and the base it composes with.
  - Deliberately neutral on that representation: 11.5.2 settles it from
    adoption evidence. See RFC 0001 §"Open questions".
- [ ] 11.1.5. Keep the observable surface identical on the substituted path:
  the same `ExecEvent` sequence, the same `BeforeHook` and `AfterHook` calls,
  and a `CommandResult` whose `pid` is the documented `-1` "unavailable"
  sentinel with `max_rss_bytes`, `user_cpu_seconds`, and `system_cpu_seconds`
  at their documented "not measured" value of `None`.
  - Requires 11.1.4.
  - See RFC 0001 §"Where it is called" and §"Compatibility and migration".
  - Success: parity assertions cover the event sequence and the result fields,
    not only the returned value.

### 11.2. Configure the substitute per scope and per call

This step answers whether resolution stays comprehensible once a substitute can
be set at two levels. Its outcome decides whether per-call configuration is
worth its ergonomic cost, or whether scoping alone suffices. See RFC 0001
§"Where it is configured".

- [ ] 11.2.1. Thread `backend` through `ScopeConfig` and both `SafeCmd` run
  methods, with innermost-wins resolution and `None` meaning "no substitute".
  - Requires 11.1.4.
  - Success: an override in a nested scope or on one call replaces the outer
    substitute for that scope or call only, the default of `None` leaves the
    production path untouched, and the parameter appears in no positional
    argument list.
- [ ] 11.2.2. Pin the resolution rule against the allowlist in a property test
  so the two scoped-inheritance paths cannot diverge.
  - Requires 11.2.1.
  - Success: Hypothesis generates nested scopes, per-call overrides, and the
    absent case, and the resolved backend matches the allowlist's own nesting
    rule for every generated shape.

### 11.3. Ship the recording double adopters can use

This step answers whether a reference double plus documentation and a changelog
entry is enough for an adopter to drop its stub executable and its handwritten
port type. Its outcome is the evidence behind the claim that the seam removes
the reason to bypass Cuprum. See RFC 0001 §"The reference double".

- [ ] 11.3.1. Add `cuprum/testing.py` with `RecordingBackend`.
  - Requires 11.1.4.
  - Record every invocation in arrival order; consume scripted results in the
    same order; fail an unscripted invocation with an `AssertionError` naming
    the argv, so a test cannot pass by accident.
  - Provide a passthrough action that delegates to `real` with a modified
    environment or executable path.
  - Success: the miss failure names the argv, the scripted results are consumed
    in order, and a passthrough with a filtered environment reaches a real
    process with the resolved mapping the invocation reported.
- [ ] 11.3.2. Reconcile an invocation with Cuprum's own record through the
  `cuprum.testing` entry point.
  - Requires 11.3.1.
  - Construct an `Invocation` through the package's public surface rather than
    by importing a private module, and check that it carries every field the
    run's `ExecEvent` reports: programme, argv, cwd, env, and tags.
  - Success: drifting one side of that correspondence fails a test, and the
    construction recipe is the one the users' guide documents.
- [ ] 11.3.3. Document the seam at the three levels it is used: a users' guide
  section on testing callers without a process, the scripting standards'
  command-mocking guidance, and a changelog entry.
  - Requires 11.3.1.
  - Success: the usage examples are executable, and they state plainly where a
    substitute stops being the right tool and an end-to-end mock of the
    executable takes over.

### 11.4. Prove the promise end to end

This step answers whether the seam holds when a caller under test runs several
substituted commands and when a scope that carries one meets a pipeline: the
first gives the "no process is created" claim its evidence, and the second
settles the deferred scope explicitly rather than by omission.

- [ ] 11.4.1. Add a behavioural scenario in which a caller under test issues
  three commands, the double records all three with their resolved
  environments, and no process is created.
  - Requires 11.3.1.
  - Success: the scenario fails the run at the spawn boundary — the spawn entry
    point is replaced by one that fails the test if it is reached — and the
    `ExecEvent` `pid` observation is asserted alongside it, not in place of it.
    The three recorded invocations also arrive in call order.
  - See RFC 0001 §"Implementation steps".
- [ ] 11.4.2. Raise `NotImplementedError`, naming the pipeline's `parts`, when
  a pipeline runs in a scope that carries a backend, and test that path.
  - Requires 11.2.1.
  - Success: the message names the offending pipeline, and the error is raised
    before any stage spawns.
- [ ] 11.4.3. Cover the configuration matrix in one combinatorial suite:
  scope-level and per-call substitution crossed with nesting, a passthrough
  action, and the pipeline refusal.
  - Requires 11.4.1 and 11.4.2.
  - Success: every combination produces the same resolved invocation and the
    same result shape as the single-command cases, and none of them weakens the
    catalogue or allowlist checks.

### 11.5. Settle the questions an adopter's adoption answers

This step answers whether the seam is proven outside Cuprum's own suite. Its
outcome decides what remains: the environment-delta and idle-heartbeat
questions, and whether pipelines need the seam at all. See RFC 0001 §"Open
questions" and §"Recommendation".

- [ ] 11.5.1. Replace lading's `PATH`-stub property tests with
  `RecordingBackend`, and route its cmd-mox passthrough through a small backend
  instead of a private spawn, before the resolution is treated as settled.
  - Requires 11.3.3. Requires the lading 5.2.4 migration to be ready and the
    pinned Cuprum release to carry the seam.
  - Success: the stub helper survives only for the end-to-end tests that
    genuinely exercise the process boundary, a substituted run still satisfies
    the caller's argument-level and failure-level assertions, and the report
    back states which of the RFC's open questions the adoption settled.
  - Deliberately a cross-repository task: Cuprum tracks it as evidence but
    cannot close it alone, and its result, not a guess, is what decides whether
    pipelines need the seam.
- [ ] 11.5.2. Resolve the RFC's remaining open questions — whether `Invocation`
  carries the full environment, only the overlay delta, or both, and whether a
  substituted run emits idle-heartbeat events — as recorded decisions.
  - Requires 11.5.1.
  - Success: the users' guide and the changelog state the settled behaviour
    with its rationale, or the question is closed as a documented non-goal.

## 12. Adopter parity (leynos/lading phase 5)

Idea: issues #434 through #445 define the acceptance list for
[leynos/lading](https://github.com/leynos/lading) phase 5. Assessment §6.7 maps
each issue to the workaround Lading would otherwise carry. This step gives
adopters one place to see release intent and current GitHub status. GitHub has
deleted #439, so its original title and release cannot be verified; its row now
dates that acceptance record from
[#483](https://github.com/leynos/cuprum/issues/483) rather than recovering it
from the deleted issue. Related downstream work includes the capture issue
[leynos/lading#251](https://github.com/leynos/lading/issues/251) and the
stream-relay note
[leynos/lading#253](https://github.com/leynos/lading/issues/253).

### 12.1. Adopter parity

This step tracks the issues, intended releases, and linked pull requests. It
does not replace detailed execplans or the phase work that delivers each
capability.

- [x] 12.1.1. Add explicit environment replacement and unset policies
  ([#434](https://github.com/leynos/cuprum/issues/434)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#466](https://github.com/leynos/cuprum/pull/466).
  - See 1.2.3. The earlier 0.2.0-beta1 environment-overlay behaviour is the
    base for Lading's remaining migration work.
- [x] 12.1.2. Add an opt-in broken-pipe policy for echoed output
  ([#435](https://github.com/leynos/cuprum/issues/435)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#503](https://github.com/leynos/cuprum/pull/503).
  - See the Lading stream-relay note
    [leynos/lading#253](https://github.com/leynos/lading/issues/253).
- [x] 12.1.3. Support bounded output delivery off the execution loop
  ([#436](https://github.com/leynos/cuprum/issues/436)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#622](https://github.com/leynos/cuprum/pull/622).
- [x] 12.1.4. Expose an owned handle for running command control
  ([#437](https://github.com/leynos/cuprum/issues/437)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#613](https://github.com/leynos/cuprum/pull/613).
- [x] 12.1.5. Add opt-in process-group and descendant cleanup
  ([#438](https://github.com/leynos/cuprum/issues/438)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#583](https://github.com/leynos/cuprum/pull/583); see phase 13 for the
    detailed process-group work.
- [x] 12.1.6. Recover the deleted issue #439 acceptance record for adopters
  ([#439](https://github.com/leynos/cuprum/issues/439)).
  - Release: unavailable; GitHub returns HTTP 410 for the deleted issue.
  - Status: delivered from the surviving record. #439 itself is deleted, so
    its title, milestone, and linked pull request cannot be read back.
  - The record was recovered from
    [#483](https://github.com/leynos/cuprum/issues/483), the same gap and
    substantive twin: "Replace `SafeCmdBuilder` ellipsis with a typed callable
    contract", opened 2026-09-24 with the same lading-phase-5 provenance
    sentence and closed 2026-10-11 by merged PR
    [#502](https://github.com/leynos/cuprum/pull/502), which delivered the
    typed `ArgValue` contract and
    [ADR-020](adrs/adr-0020-typed-argument-contract-for-sh-make.md). The
    [changelog](../CHANGELOG.md) also records the change and credits #483.
- [x] 12.1.7. Bind catalogue identity to a validated executable path
  ([#440](https://github.com/leynos/cuprum/issues/440)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#571](https://github.com/leynos/cuprum/pull/571).
- [x] 12.1.8. Report terminal execution outcomes after spawn failure or
  cancellation ([#441](https://github.com/leynos/cuprum/issues/441)).
  - Release: not yet scheduled; no GitHub milestone is set. The settlement
    contract is documented in the 0.2.0-beta2 [changelog](../CHANGELOG.md).
  - Status: delivered by merged PR
    [#575](https://github.com/leynos/cuprum/pull/575).
- [x] 12.1.9. Add shared opt-in redaction for telemetry projections
  ([#442](https://github.com/leynos/cuprum/issues/442)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#625](https://github.com/leynos/cuprum/pull/625).
- [ ] 12.1.10. Add bounded and file-backed capture policies per stream
  ([#443](https://github.com/leynos/cuprum/issues/443)).
  - Release: not yet scheduled.
  - Status: in progress — PR
    [#635](https://github.com/leynos/cuprum/pull/635).
- [x] 12.1.11. Provide a typed bytes-result mode for command output
  ([#444](https://github.com/leynos/cuprum/issues/444)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#572](https://github.com/leynos/cuprum/pull/572).
- [x] 12.1.12. Support streaming stdin and explicit file redirection
  ([#445](https://github.com/leynos/cuprum/issues/445)).
  - Release: not yet scheduled.
  - Status: delivered by merged PR
    [#511](https://github.com/leynos/cuprum/pull/511).
  - See the 0.2.0 direct stdin section and issue
    [#30](https://github.com/leynos/cuprum/issues/30) for the delivered
    stdin foundation.

## 13. Opt-in process-group ownership (issue `#438`)

Idea: a run that terminates its direct child can leave the child's descendants
holding inherited pipes open, so a timed-out capture waits out its grace window
on a producer that is still running. Today Cuprum terminates only the process
it spawned. If a caller could opt into owning a child's process group, then
teardown could signal every member of that group, the inherited pipes would
reach end-of-file, and the guarantee could be stated precisely: the group the
run created is terminated, descendants that leave it are not, and no caller who
does not opt in is affected. See
[ADR-021](adrs/adr-0021-process-group-ownership.md).

### 13.1. Make group ownership a policy on the execution context

This step answers whether the spawn argument can be carried by the existing
per-call `ExecutionContext` without changing anything a caller does not ask
for. Its outcome is the vocabulary every later task in this phase depends on: a
policy with an unchanged default and one opt-in member.

- [x] 13.1.1. Add the `ProcessGroupPolicy` enum with `INHERIT` and
  `OWN_GROUP`, and add
  `process_group: ProcessGroupPolicy = ProcessGroupPolicy.INHERIT` to
  `ExecutionContext`.
  - Success: the enum is exported from `cuprum` and `cuprum.sh`, the default
    builds the same spawn arguments as before, and existing contexts,
    pipelines, and `ExecutionContext` equality are unaffected by the new
    field.
- [x] 13.1.2. Carry the policy from the context onto the per-spawn argument
  bundle used by single commands.
  - Requires 13.1.1.
  - Success: a `SafeCmd` run and a `SafeCmd.lines()` run built with
    `OWN_GROUP` both reach the spawn with the policy, and neither reads the
    process-global environment nor the concurrent-run configuration for it.

### 13.2. Spawn owned groups and signal them on teardown

This step answers whether the existing teardown lifecycle can deliver the group
signal without losing any of its cancellation guarantees. Its outcome is the
behaviour the phase's acceptance criteria measure.

- [x] 13.2.1. Derive the spawn keyword from the policy in one shared helper:
  no keyword for `INHERIT`, `start_new_session=True` for `OWN_GROUP` on POSIX,
  and a `ValueError` naming the option and the platform for `OWN_GROUP` on
  Windows.
  - Requires 13.1.2.
  - Success: the helper is the only place either spawn site decides the
    keyword, a Windows `OWN_GROUP` run fails before any child is created, and
    `INHERIT` on every platform is byte-identical to the current spawn.
- [x] 13.2.2. Apply the derived keyword at the direct-command spawn and at
  every pipeline stage spawn, and record the ownership each spawn produced
  alongside the process it belongs to.
  - Requires 13.2.1.
  - Success: a pipeline's stages are each their own group leader, a partial
    spawn failure tears down exactly the groups it started, and teardown reads
    the recorded ownership rather than re-deriving it.
- [x] 13.2.3. Signal the owned group with `os.killpg` in the existing
  two-phase teardown, keeping the `is_done()` short-circuit, the grace period,
  the `SIGKILL` escalation, and the shielded cleanup unchanged.
  - Requires 13.2.2.
  - Success: timeout, cancellation, fail-fast, and partial-spawn teardown all
    terminate an owned group; a repeated cancellation during the grace window
    still ends in the escalation; and an already-exited child produces no
    error on either policy.

### 13.3. Prove the guarantee and its limits

This step answers whether the phase's promise survives contact with a real
grandchild, and whether the documentation states the limits as precisely as the
implementation enforces them.

- [x] 13.3.1. Cover a child that spawns a grandchild which ignores `SIGTERM`
  and retains an inherited pipe, asserting the group is terminated, the pipe is
  released, and an unrelated process is untouched.
  - Requires 13.2.3.
  - Success: the test observes process liveness by targeted identifier rather
    than by group, never signals a group the test process belongs to, and
    fails without the opt-in.
- [x] 13.3.2. Cover the pipeline paths — a stage whose descendant holds a pipe,
  a partial startup failure, and an already-exited stage — and repeat
  cancellation during the grace window.
  - Requires 13.2.3.
  - Success: each path terminates the groups it started and leaves no task or
    descriptor behind, and the already-exited case is a no-op.
- [x] 13.3.3. Document the policy in the migration guide, the changelog, and
  the users' guide, stating the POSIX semantics (the child leads a new session
  and process group, `PGID == PID`), the Windows refusal and its reason, and
  the limitation that a descendant which calls `setsid()` escapes the group.
  - Requires 13.3.1.
  - Success: every documented example is executable, the migration guide
    states that the feature is opt-in with an unchanged default, and the
    escape-the-group limitation is stated as a limitation rather than a
    caveat.

[#440]: https://github.com/leynos/cuprum/issues/440
[issue-379]: https://github.com/leynos/cuprum/issues/379

## 14. Bounded and file-backed capture policies (issue `#443`)

Idea: capture was a single joint switch. `capture=True` retained both streams
in full, in the parent's memory, for as long as the result lived;
`capture=False` retained nothing. A command whose output did not fit in memory
therefore had to choose between an unbounded result and no result at all, and
the one bound the library already had — `max_echo_line_bytes` — shortens only
the mirrored copy, which leaves the returned capture complete. If capture
became a per-stream policy that can bound or relocate what a run *retains*
while leaving the relay and the echo path untouched, then a long-running noisy
child could be run to completion with a result whose memory does not track its
output. See
[the design discussion](cuprum-design.md#74-tee-and-output-observation).

This phase is distinct from, and does not duplicate, three earlier changes:
phase 5's echo bound limits line delivery rather than the result buffer; phase
6 accelerates the *full* capture path without bounding it; and phase 7
accelerates echo without changing what is retained. Issue `#355` bounds echoed
*lines* and merged `#365` bounds line-delivery *queues*; neither touches the
result buffer this phase is about.

### 14.1. Give a stream a policy, and give a result the metadata for it

This step answers whether the policy vocabulary can be added without changing
what any existing caller receives. Its outcome is the names every later task
depends on: three policy types, a per-stream field pair with an unchanged
default, and a record that says what a policy actually did.

- [x] 14.1.1. Add `FullCapture`, `BoundedCapture`, and `FileBackedCapture` to
  `cuprum/capture_policy.py` with `CapturePolicyKind`, `CapturedStream`, and
  `CaptureStreamName`.
  - Success: the three policy names are exported, and `BoundedCapture` rejects
    a non-positive bound and `FileBackedCapture` a non-positive threshold, so a
    policy that could not retain anything is a construction error rather than a
    silently empty capture.
- [x] 14.1.2. Add `capture_stdout` and `capture_stderr` to
  `RunOutputOptions` beside the `capture` shorthand, and resolve them in
  `resolved_capture`.
  - Success: `RunOutputOptions()` resolves both streams to `FullCapture` and
    `capture=False` to neither, so the default is unchanged; a per-stream field
    left at `None` inherits the shorthand while an explicit value wins for its
    own stream, so `capture=True, capture_stderr=False` captures stdout in full
    and nothing on stderr. A value that is neither a policy nor a `bool` raises
    `ValueError` before the spawn rather than after a child has run.
- [x] 14.1.3. Add `captures` to `CommandResult` and `PipelineResult`.
  - Success: a captured stream contributes exactly one record, an uncaptured
    stream contributes none, and `captures` is trailing and `kw_only` so no
    existing positional slot moves.
- [x] 14.1.4. Add `HeadBoundedCapture(max_bytes=N)`, the head-keeping mirror of
  `BoundedCapture` ([#825](https://github.com/leynos/cuprum/issues/825)).
  - Success: the policy retains the first `N` bytes, keeps draining, and
    reports the exact `dropped_bytes`; a text capture is admitted under every
    prefix-monotonic codec because only its trailing edge is cut, refusing only
    those whose decoded text is not a prefix of the stream's (IDNA, punycode,
    and the unicode-escape family). A caller can bound a chatty command's
    memory while keeping the head it validates.

### 14.2. Retain through the drain, not beside it

This step answers whether the existing consume path can carry the policies
without a second reader. Its outcome is an accumulator seam the drain drives,
which is what keeps capture, echo, line observation, and idle reporting on one
pass over the child's stream.

- [x] 14.2.1. Add the accumulator types and the spill mechanism.
  - Success: a bounded capture retains the last `max_bytes` bytes at the
    drain's chunk boundary and, in text capture, never splits a code point; a
    byte-exact capture returns the exact byte tail, which need not be
    independently decodable; a file-backed capture stays on the heap until it
    passes its threshold and then appends to a file, so retention stops
    tracking the child's output.
- [x] 14.2.2. Drive the accumulator from `cuprum/_streams.py`.
  - Success: capture, echo, and line observation still see every chunk, and a
    bounded or spilled stream is finalized on the raising route as well as the
    clean-EOF one, so a timeout reports the bytes that arrived before it.

### 14.3. Thread the policies through both execution paths

This step answers whether the single-command and pipeline paths can both
materialize and clean up per-stream captures. Its outcome is the same
guarantees on both, including the one the acceptance criteria single out: a
bound must not shorten what a stage sends to the stage after it.

- [x] 14.3.1. Resolve each stream's policy per command and per pipeline stage,
  and materialize the records on both result types.
  - Success: a pipeline's final stage stdout and every stage's stderr are
    reported independently, and a stage's bound leaves the relay untouched
    because interior stdout is the child's own pipe.
- [x] 14.3.2. Remove every owned spill file, on every route a run can end.
  - Success: success, non-zero exit, timeout, and cancellation each leave the
    directory the policy named as empty as they found it, and `keep_file=True`
    is the one case that inverts it.
- [x] 14.3.3. Absorb a storage failure rather than raising it.
  - Success: the child is still reaped and the caller still receives a result;
    a failed creation leaves the stream in memory and still reported complete,
    while a failed append reports `storage_failed` so an incomplete capture is
    distinguishable from a short one.

### 14.4. Cover the guarantees, and say what they are

This step answers whether the new behaviour is witnessed rather than merely
implemented, and whether a caller can find out what it promises.

- [x] 14.4.1. Unit and behavioural coverage for every policy and every route.
  - Success: a bound's byte-versus-character semantics, its non-splitting of
    code points, the spill threshold's boundary, both storage-failure routes,
    partial output on timeout, and spill removal on cancellation each have a
    case that fails when the behaviour is removed.
- [x] 14.4.2. State the policies, the field list, and the migration path in the
  users' guide and the migration guide.
  - Success: every documented example is executable and is executed by the
    behavioural suite, and the guides state the unchanged default, the
    bounded-memory guarantee's byte-mode exception, and the file lifetime.

## 15. Detached command launch (issue `#647`)

Idea: adopters migrating from `subprocess.Popen` need one pattern Cuprum cannot
express — launching a helper that must outlive the process and event loop that
started it. Every managed entry point keeps its child: `run()` waits, `start()`
hands back a handle that settles, and leaving its `async with` block is
cancellation. The requirement is an explicit transfer of lifetime, with
catalogue identity, allowlist enforcement, argv boundaries, environment policy,
and working directory preserved, and with nothing the launcher must service
left behind. See [ADR-028](adrs/adr-0028-detached-command-launch.md).

### 15.1. Add the entry points and the receipt

This step answers whether the transfer can be a distinct entry point rather
than a flag or an omitted context manager, and whether the launch can reuse the
resolution rules a managed run applies without inheriting its ownership.

- [x] 15.1.1. Provide `SafeCmd.launch_detached()` and
  `launch_detached_sync()` returning a `DetachedLaunch` receipt that names the
  worker's PID, its catalogued program, and the executed file.
  - Success: the receipt's PID is the process `Popen` spawned, the resolution
    rules match a managed run's, and the managed defaults are unchanged.
- [x] 15.1.2. Disconnect all three standard streams, isolate the worker in its
  own POSIX session and process group, and refuse a platform without POSIX
  process groups before any child exists.
  - Success: the worker reads end-of-file on stdin, holds no launcher pipe, and
    a non-POSIX launch raises `ValueError` with no process created.
- [x] 15.1.3. Define the transfer boundary for failures and cancellation.
  - Success: a failure or cancellation before the receipt is returned stops the
    worker it created, a refused launch creates none, and nothing Cuprum owns —
    process object, transport, consumer, task, or registration — outlives the
    receipt.

### 15.2. Prove the contract across a process boundary

This step answers whether survival is witnessed rather than inferred. A worker
that outlives its launcher cannot be observed from inside the launcher, so the
evidence has to come from a second process.

- [x] 15.2.1. Run a launcher in its own interpreter and read back what the
  worker reported after the launcher exited.
  - Success: the worker is still running after the launcher exits, the receipt's
    PID is the worker's own, and the worker leads its session and group.
- [x] 15.2.2. Cover the stream, argument, environment, and start-up cases.
  - Success: stdin reaches end-of-file, no stream is a launcher pipe, argument
    boundaries and the working directory survive, replacement and unset
    environment policies arrive, and a forbidden program or missing executable
    fails without a receipt and without a worker.

### 15.3. State the contract and its limits

This step answers whether a caller can find out what the receipt promises, who
owns the worker afterwards, and where the guarantees stop.

- [x] 15.3.1. Record the decision, the alternatives, and the limitations in
  [ADR-028](adrs/adr-0028-detached-command-launch.md).
  - Success: the ADR states the transfer boundary, the readiness distinction,
    termination and reaping responsibility, PID reuse, and the POSIX limit.
- [x] 15.3.2. Publish the behaviour in the users' guide and the module
  boundaries in the developers' guide.
  - Success: the guide's example is executed by the behavioural suite, and the
    guide states that detachment is never inferred and that managed defaults are
    unchanged.

## 16. Opt-in exit-status guard for a closed output pipe (issue `#671`)

Idea: a command-line tool that relays a child's output still chooses its own
exit status. CPython flushes the standard streams after every `atexit`
callback, so a reader that closes before shutdown makes `Py_FinalizeEx` report
failure and replaces the requested status with 120. The guard is the
per-process complement to `BrokenPipePolicy`, which governs cuprum's echo
writes during a run.

### 16.1. Install and prove the process-level guard

This step answers whether the guard preserves the requested status without
changing how unrelated streams are treated.

- [x] 16.1.1. Install an idempotent `install_exit_status_guard()` hook with no
  import-time side effect.
  - Success: one registration survives concurrent callers, the hook flushes
    each standard stream, acts only on `BrokenPipeError`, leaves `None`,
    healthy, and deliberately closed streams alone, and never raises.
- [x] 16.1.2. Prove status preservation across a real closed pipe.
  - Success: guarded statuses 0 and 3 survive a closed reader, an unguarded
    control reproduces 120, and the ordering rules and limits are documented.
  - Completion evidence (2026-10-30): `cuprum/exit_status_guard.py` exports
    `install_exit_status_guard()`, one idempotent `atexit` registration with no
    import-time side effect. The hook flushes `sys.stdout` and `sys.stderr`
    and, only for `BrokenPipeError`, points an existing descriptor at the null
    device or replaces a descriptorless stream with a discarding sink; `None`,
    healthy, and deliberately closed streams are left alone, and the hook never
    raises. Unit tests cover each branch, including a concurrent install and a
    fresh-interpreter import check, and
    `tests/behaviour/test_exit_status_guard_pipe.py` proves statuses 0 and 3
    survive a real closed pipe while an unguarded control reproduces 120. The
    users' guide, design document §7.4, and developers' guide record the
    ordering rules and limits.

## 17. Heterogeneous typed pipelines

[Issue #818](https://github.com/leynos/cuprum/issues/818) tracks
[RFC 0003][flow-rfc] and [design §8.2.2][flow-design]. Target §17.1 and the
joint record and collector increment for v0.3.0. [RFC 0004][flow-contract] and
[§18][flow-output-plan] under [#835][flow-shared] own shared contracts and
joint issues. Section 17 owns execution and its qualification. The RFC
completes no runtime task and adds no gate to
[beta3](https://github.com/leynos/cuprum/issues/763).

### 17.1. Deliver a bounded linear chain

- [ ] 17.1.1. [#862][flow-862] Prove a private byte path from an async
  source through a real command and host filter to a sink
  ([component algebra][flow-algebra]).
  - Requires RFC review, §2.1 and agreement with
    [18.1.1][flow-857] on byte credit,
    closure and outcome vocabulary. Reuse [ADR-032][flow-live] drainage and
    [#445](https://github.com/leynos/cuprum/issues/445) writer ordering.
  - Success requires exact ordered delivery, a measurable stop in pulls
    under exhausted credit, concurrent stderr progress and zero stage starts on
    invalid joins or denied commands. Run under an external watchdog.
- [ ] 17.1.2. [#863][flow-863] Settle mixed runs and report fail-fast decisions
  ([stopping and settlement][flow-stop]).
  - Requires 17.1.1 and the shared outcomes from [18.1.1][flow-857].
    Reuse [#437](https://github.com/leynos/cuprum/issues/437)
    control. Consult [#809](https://github.com/leynos/cuprum/issues/809)
    for synchronous polling and
    [#810](https://github.com/leynos/cuprum/issues/810)
    for new containment policies only if those capabilities are requested.
  - Success requires stable first failure across generated completion
    orders, one terminal observation per stage and no leaked task, child
    or descriptor after partial start, host faults, early EOF, blocked
    writes, timeout and repeated cancellation.
- [ ] 17.1.3. [#864][flow-864] Expose typed joins and explicit line conversion
  ([proposed design][flow-algebra]).
  - Requires 17.1.2 and the conversion kernel from [18.2.2][flow-859].
  - Success requires positive and negative typing fixtures, runtime
    rejection for untyped misuse, exact split UTF-8 and newline cases,
    and passing command–filter–command and host-only scenarios. Publish
    usage and opt-in migration guidance with the API.
- [ ] 17.1.4. [#865][flow-865] Qualify command segments for release
  ([verification and decision gates][flow-checks]).
  - Requires 17.1.3 followed by [18.3.1][flow-860] and the mandatory
    delivery scenarios of [18.3.2][flow-861]. Keep §8.3 independent.
    Require the shared capture taps from [#861][flow-861] in v0.3.0.
    Prove bounded retention and failed storage cannot truncate mandatory
    delivery. Repeat file cases after [18.2.1][flow-858].
  - The joint scenarios must deliver nominal records to a collector,
    distinguish a present count or sink `None` from unavailable results,
    and withhold values after early closure or late failure.
  - Success requires unchanged
    [#444](https://github.com/leynos/cuprum/issues/444)
    byte and text contracts, output options and events, equivalent Python
    and eligible native results, and paired command-only measurements
    within pre-agreed baseline tolerances. Withhold promotion if ownership,
    parity or overhead remains unresolved.

### 17.2. Evaluate extensions after the core

Each candidate requires 17.1.4 and a separate release decision. Defer these
until the core establishes the resource costs in [RFC 0003][flow-rfc].

- [ ] 17.2.1. Add explicit iterable and file adapters only where cancellation
  tests prove bounded cooperative shutdown and exactly-once owned close.
- [ ] 17.2.2. Add an explicit lossless byte tee for multiple mandatory
  consumers. A slow branch must backpressure the chain and all branches must
  receive identical bytes regardless of the core capture limits
  ([#443](https://github.com/leynos/cuprum/issues/443)). Require measured
  benefit before adding native specialization. Defer arbitrary object storage
  and tee pending resource accounting and replay rules.

[flow-shared]: https://github.com/leynos/cuprum/issues/835
[flow-plan]: #17-heterogeneous-typed-pipelines
[flow-rfc]: rfcs/rfc-0003-heterogeneous-typed-pipelines.md
[flow-design]: cuprum-design.md#822-heterogeneous-typed-pipelines-proposed
[flow-live]: adrs/adr-0032-owned-live-byte-streams.md
[flow-algebra]: rfcs/rfc-0003-heterogeneous-typed-pipelines.md#component-algebra
[flow-stop]: rfcs/rfc-0003-heterogeneous-typed-pipelines.md#stopping-and-settlement
[flow-checks]: rfcs/rfc-0003-heterogeneous-typed-pipelines.md#verification-and-decision-gates
[flow-857]: https://github.com/leynos/cuprum/issues/857
[flow-858]: https://github.com/leynos/cuprum/issues/858
[flow-859]: https://github.com/leynos/cuprum/issues/859
[flow-860]: https://github.com/leynos/cuprum/issues/860
[flow-861]: https://github.com/leynos/cuprum/issues/861
[flow-862]: https://github.com/leynos/cuprum/issues/862
[flow-863]: https://github.com/leynos/cuprum/issues/863
[flow-864]: https://github.com/leynos/cuprum/issues/864
[flow-865]: https://github.com/leynos/cuprum/issues/865
[flow-contract]: https://github.com/leynos/cuprum/blob/59b161c22d49bfc207481e27ea096d1b99b5021e/docs/rfcs/rfc-0004-typed-stream-output-and-result-contracts.md
[flow-output-plan]: https://github.com/leynos/cuprum/blob/59b161c22d49bfc207481e27ea096d1b99b5021e/docs/roadmap.md#18-typed-output-and-settlement

## 18. Typed output and settlement

For v0.3.0, let callers parse exact output, read partial diagnostics and trust
a typed sink result. [RFC 0004][output-rfc] and [design §6.1.5b][output-design]
propose separate capture and delivery contracts over one drain.
[#835][output-issue] delivers the proposal only. [Section 17][output-peer]
belongs to [#818][output-composition]. Agree shared signatures, credit, closure
and outcome tags before either byte slice. Record accepted changes in new ADRs.
Keep v0.2.0 independent.

### 18.1. Parse one command without mistaking a tail for a result

- [ ] 18.1.1. Add scoped inline output and outcomes ([#857][output-slice])
  over [#820][output-views] and §14. Prove strict parsing, exact bytes and
  partial timeout diagnostics with real children. Reject the design if zero
  drops can masquerade as EOF or legacy result selection changes.

### 18.2. Read the same data across storage and representation boundaries

After 18.1.1, run these independently. Require their combined file and inline
parity fixtures before the v0.3.0 release.

- [ ] 18.2.1. Deliver scoped spill, transfer and bounded replay
  ([#858][output-files]). Inject storage faults and cancellation. Require
  readable verified prefixes, explicit overflow and no leaked handles.
- [ ] 18.2.2. Deliver incremental projections ([#859][output-conversion]).
  Check split marks, newlines and cut characters against the reference decode.
  Agree the framing profile with [§17.1.3][output-joins]
  ([#864][output-join-issue]) before exposing lines.

### 18.3. Trust a summary only after delivery

- [ ] 18.3.1. After [§17.1.3][output-joins], expose nominal record adapters and
      collectors
  ([#860][output-records]). Require typed summaries, invalid join rejection and
  distinct empty, failed and abandoned reductions.
- [ ] 18.3.2. Integrate taps and prove [joint acceptance][output-joint-tests]
  ([#861][output-joint]) after 18.2.2 and 18.3.1. Hold the sink across child
  exit, verify exact delivery and clean repeated cancellation, and publish
  paired measurements. Repeat file cases after 18.2.1. Feed
  [§17.1.4][output-qualify] ([#865][output-qualify-issue]) independently of
  storage only if delivery credit, parity and baseline-derived tolerances hold.

Each issue ships its public contract tests, users' guide examples and migration
guidance. Keep arbitrary object storage and general tee outside the core until
replay and resource accounting are demonstrated.

[output-rfc]: rfcs/rfc-0004-typed-stream-output-and-result-contracts.md
[output-design]: cuprum-design.md#615b-typed-output-and-settlement-proposed
[output-issue]: https://github.com/leynos/cuprum/issues/835
[output-peer]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/roadmap.md#17-heterogeneous-typed-pipelines
[output-composition]: https://github.com/leynos/cuprum/issues/818
[output-views]: https://github.com/leynos/cuprum/issues/820
[output-slice]: https://github.com/leynos/cuprum/issues/857
[output-files]: https://github.com/leynos/cuprum/issues/858
[output-conversion]: https://github.com/leynos/cuprum/issues/859
[output-records]: https://github.com/leynos/cuprum/issues/860
[output-joint]: https://github.com/leynos/cuprum/issues/861
[output-joint-tests]: rfcs/rfc-0004-typed-stream-output-and-result-contracts.md#joint-acceptance-scenarios
[output-join-issue]: https://github.com/leynos/cuprum/issues/864
[output-qualify-issue]: https://github.com/leynos/cuprum/issues/865
[output-joins]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/roadmap.md#L1538-L1544
[output-qualify]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/roadmap.md#L1545-L1560
[event-parity-guide]: developers-guide.md#proving-event-parity-across-hooks-and-output-modes
