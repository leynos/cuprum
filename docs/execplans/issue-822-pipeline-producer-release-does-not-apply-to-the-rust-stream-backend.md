# Release a producer on an early-closing hop in the Rust stream backend

This ExecPlan is a living document. The sections `Constraints`, `Tolerances`,
`Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE — the implementation was reworked (see the decision log) to
follow the approved Coding Plan's private pipeline entry point, keeping the
standalone pump's drain-to-end-of-input contract. The implementation and the
pull-request repair rounds passed the full deterministic gate sequence
(recorded under EP-M4 and `Outcomes & retrospective`), and all review findings
have been addressed for the pull-request round. The residual limit is the
release's own: it is best-effort, so a run that must settle whatever its
producer does still needs a pipeline `timeout=`.

Issue: [#822](https://github.com/leynos/cuprum/issues/822).

Lody session:
<https://lody.ai/leynos/sessions/5fa18d12-8e74-4c77-8958-d9b1eaa334a3>.

## Purpose and big picture

The early-close producer release added for
[#552](https://github.com/leynos/cuprum/issues/552) is a property of the
**pure-Python pump**. When a later pipeline stage exits before an earlier one
has finished writing, `_relay_chunks` keeps draining the upstream reader for a
bounded window (`_POST_CLOSE_DRAIN_TIMEOUT_S`, 0.25 s), then calls
`_release_stream_reader_transport` to close the reader transport, so a
still-writing producer receives `BrokenPipeError` and the stage exits. The
pipeline then settles.

A successful native Rust hand-off has no such window. Its transfer loop drains
the reader for the entire transfer, so an early downstream close never expires
anything. A producer that keeps writing therefore holds a Rust hop busy for as
long as it writes: the pipeline runs until its own `timeout=` — or for ever
when no timeout is set. The divergence is documented in the users' guide, but
the release is a *feature* whose documentation reads as uniform until one
qualifying paragraph, so an application that relies on early-close completion
and happens to have the wheel installed hangs silently.

The outcome of this plan is that a Rust hop releases its producer in the same
situation as a Python hop, using the same existing platform mechanism and
without adding a pipeline option:

- The Rust transfer loop stops at the first non-fatal downstream-close write
  failure instead of draining the reader to EOF.
- It reports that close as a typed value, not an error.
- Once the native worker has settled, the existing post-worker cleanup resumes
  the asyncio reader transport; the hand-off then performs the same best-effort
  reader release that the Python pump performs, so a still-writing producer
  meets a broken pipe.

The standalone pump contract is preserved: a direct `pump_stream` caller still
drains its source to end of input and reports the bytes written, while a
private pipeline entry point carries the stopping contract to the coordinator.
No new syscall, dependency, cross-thread descriptor close, or pipeline option
is introduced.

## Constraints

- Rust source floor is 1.88.0 (`rust/Cargo.toml`). No newer `std` API.
- `cuprum-streams` is `#![forbid(unsafe_code)]`: all new policy stays in the
  safe crate; raw descriptor ownership stays in `cuprum-native-io` and
  `cuprum-rust`.
- No descriptor is closed from a thread other than the one that owns it. The
  worker must not close the asyncio transport's descriptor; the release runs on
  the event loop, after the worker has settled, through the existing
  `_RustPumpState.release_reader` / `_ReaderPause.release` seam.
- Descriptor acquisition stays before the hand-off's first suspension, and
  activation stays after the buffered drain (non-Linux `os.dup` shares status
  flags).
- Windows `ProactorEventLoop` keeps its `platform_unsupported` fallback; the
  native pump is Unix-only, so the Windows arm of the transfer loop only needs
  to keep compiling.
- Production and benchmark Python files stay under 400 lines (the Pylint cap
  for those sources), and Rust files stay under the repository's per-file
  guidance. Test modules newly created or split by this work stay under 400
  lines; pre-existing test modules already above that threshold on the base
  remain governed by the test-tree exemption from Pylint's `too-many-lines`
  check (`PYLINT_TEST_TARGETS`), and the newly crossed test/support modules
  were split rather than left above it. The changed test modules in that
  pre-existing class are recorded under *Surprises & Discoveries*.
- Assertions in Rust carry a custom diagnostic message
  (`missing_assert_message` is denied).
- `unwrap_used`/`expect_used`/`indexing_slicing`/`integer_division` are denied;
  `panic_in_result_fn` is denied.
- Every new behaviour needs a named regression that fails against the old
  implementation.

## Tolerances

- The pipeline deadline in any subprocess test is a watchdog only. No assertion
  may depend on exact wall-clock timing; the release is best-effort and the
  bound is generous (10 s deadline, assert the run took less than half of it,
  as the existing `_EARLY_CLOSE_DEADLINE_S` scenario already does).
- Lifecycle tests use deterministic coordination (a real pipe plus a controlled
  reader), not sleeps.

## Risks

- **Turning off the drain breaks a producer that needs it.** The reader drain
  exists so an upstream producer is not left blocked on a full pipe while the
  pump discards. If the loop stops draining and the reader is *not* released,
  the producer hangs worse than before. Mitigation: the release is not optional
  in the pipeline path — the dispatcher runs the bounded settle and releases
  the reader after the worker settles, and the standalone pump keeps draining
  to end of input. This is the exact trade the Python pump already makes at the
  far side of its 0.25 s window.
- **Closing the reader from the wrong thread.** The worker runs on a daemon
  thread with its own blocking duplicate; the asyncio transport descriptor
  belongs to the loop. Mitigation: the release is routed through the loop-only
  seam that already exists for grace expiry, and the worker never touches the
  transport's descriptor.
- **The typed close leaks into the public Python API.** `rust_pump_stream` is
  documented to return an `int` and is covered by contract tests. Mitigation:
  the standalone `rust_pump_stream` keeps returning the byte total and drains
  to end of input; the private `rust_pump_pipeline_stream` entry point returns
  `(bytes_written, downstream_closed)` for the pipeline coordinator, which
  already owns the reader it must release.
- **Splice path divergence.** The Linux splice fast path has its own broken-pipe
  branch and its own `accumulate_splices`/`finish_after_close` loop.
  Mitigation: both paths return the same `PumpSummary` and accept the same
  `TransferMode`; the read/write loop centralizes its transitions in the shared
  pure `advance_with` state machine, while the splice loop implements the
  equivalent mode rule in `finish_after_close`. Each loop has its own direct
  tests and Unix BDD coverage, and the Kani harnesses cover only the pure state
  machine, not splice I/O or the pipeline lifecycle.

## Progress

- [x] Reconnaissance of the Python hand-off, the Rust transfer loop, the
      observation channels, and the existing early-close regressions.
- [x] Plan written. The design settled on: typed `PumpSummary` from Rust, stop
      at the close, and a shared bounded post-close window in the coordinator.
- [x] EP-M1: Rust transfer policy (`PumpSummary`, stop at close, drop drains).
      The standalone `rust_pump_stream` still drains to end of input and returns
      an `int`; the private `rust_pump_pipeline_stream` entry point was added
      so the pipeline hop can report the close verdict without changing that
      contract.
- [x] EP-M2: Python hand-off wiring. The shared window
      (`_settle_downstream_close`) lives in `_streams_pump_settle` and the
      reader release lives in `_streams_pump_release`; `_pump_stream_dispatch`
      calls the window after a native hop settles, and `_relay_chunks` calls
      the same helper.
- [x] EP-M3: Tests. rstest, pytest, and the unix BDD scenario cover the
      stop-on-close contract; `test_native_pump_early_close_release.py` pins the
      shared window's outcome and release; the stream-backend BDD scenarios
      run the continuing-producer pipeline with no pipeline deadline under an
      outer asyncio watchdog for the Python, Rust, and auto backends, require
      a real native submission on POSIX, and assert producer status 42,
      consumer status 0, `ok == False`, `failure_index == 0`, and stdout
      `done`; and the extension-gated
      `test_native_pump_early_close_release_extension.py` recovers the reported
      pipeline regression through the real wheel. The Windows-only
      `windows_tests.rs` is compiled and run by `Native contracts
      (windows-2022)`, which caught a tail assertion that had only ever passed
      on the Unix fallback; it now pins the exact unread tail.
- [x] EP-M4: Full gates and review. Head `4f0a336da` passed the nine-gate
      sequence: `make check-fmt` (2 s), `make typecheck` (1 s), `make lint`
      (804 s, including Clippy, Whitaker, and spelling), `make markdownlint`
      (33 s), `make nixie` (1 s), `make lint-windows` (1 s, warm cache after
      the 427 s run on `77e8dbba3`), `make test-extension` (233 s), and
      `make boundary-contract` (412 s). `make test` passed on its rerun
      (1979 s: 6681 Python tests passed with 33 skipped, 315 nextest tests
      passed with 40 skipped, and the doctests passed). Its first run on this
      head failed only on a pre-existing timing-sensitive Hypothesis property
      in `test_byte_teardown_bound_properties.py` (`FlakyFailure`: a 0.019 s
      budget was overrun by host scheduling delay); the branch does not touch
      that module, and the rerun passed. `make boundary-kani` passed all 13
      reviewed harness identities (Kani 0.67.0 / CBMC 6.8.0, 0 failures, 629 s).
      Reviews and pull-request workflows are tracked on PR #849.

      The hosted run on `02c961054` exposed two platform failures. The Loom
      model smoke test imported the test-gated `advance` helper under
      `--cfg loom`; the Loom bridge now uses a local `advance` wrapper that
      calls `advance_with(..., TransferMode::StopAtClose, ...)`. The Windows
      continuation scenarios saw the CRT report a closed pipe as
      `OSError(EINVAL)` rather than a broken pipe and ran native scenarios
      that require POSIX; the producer maps both `EINVAL` and `EPIPE` to
      status 42 and the scenarios skip on `win32`.

      CodeRabbit's review of `02c961054` raised ten inline findings and five
      pre-merge checks. Repair commits `d53eab048`, `8d04a461f`, `b4de6703a`,
      and `0e274fa1b` made the capability probe report a failed native import
      as absent capability, closed the writer when a direct pipeline load
      fails, released the reader on cancellation of the post-close drain,
      logged a failed reader close at `WARNING` with bounded context,
      tightened the prefix-close assertion, removed the `SUBMITTED` race by
      reading 512 KiB in the early-close consumer, gave the splice rig single
      descriptor ownership, and brought the design, developer, users', and
      migration documentation into line. They also replaced the test-only
      capability hook with a direct `has_pipeline_pump` seam and validated
      the native result tuple at submission.

      The final repair round moved result validation and descriptor cleanup
      into `_pipeline_stream_native_completion`, extracted the splice rig and
      byte validators to clear CodeScene's complex-method advisory, brought
      `_pipeline_streams` and `_pipeline_stream_native_cleanup` back under 400
      lines, updated the descriptor-reuse spy to the tuple contract, and moved
      the duplication-gate exception to the completion module. The final gate
      results are recorded under `Outcomes & retrospective`.

      The last review round replaced the mutable substitution seams with
      explicit values at the dispatch edge: `PipelinePumpBackend` carries the
      resolved capability and pump, `resolve_pipeline_pump_backend` and
      `_prepare_pipeline_pump_call` accept an optional loader for resolution
      tests, and tests pass backends through `make_pump_dispatch_plan` rather
      than patching module globals. It also split the settle policy
      (`_streams_pump_settle`) from the reader release
      (`_streams_pump_release`), and moved the broken-pipe splice regression
      into a child-process probe (`_rust_splice_probe`) so a stuck pump can be
      terminated and reaped without holding descriptors or worker threads in
      the test runner. The final gate results are recorded under
      `Outcomes & retrospective`.

## Surprises & Discoveries

- The Rust hand-off already owns a `release_reader` seam on `_RustPumpState`,
  populated from `_ReaderPause.release`. It turned out to be the wrong place
  for the normal release: a worker that is still running holds reader
  duplicates that keep the pipe readable, so releasing at settlement time
  achieves nothing. The release runs in the dispatcher instead, after
  `_run_rust_pump_with_blocking_fds` has returned and every duplicate is closed
  — the first frame that holds both the `StreamReader` and is guaranteed the
  duplicates are gone.
- `_relay_chunks` already contains exactly the release the native path needs, so
  it can be extracted into one shared helper with identical logging and
  outcomes rather than duplicated.
- `pump_stream_files` selects between the Linux splice path and the read/write
  fallback; the two paths share the `TransferMode` and `PumpSummary` contract
  but not one loop. The read/write loop delegates transitions to the pure
  `advance_with` state machine; the splice path keeps its own mode-aware
  accumulation loop.
- **The BDD drain scenario kept the standalone contract.** After the
  stop-at-close change, the Unix BDD scenario for the standalone `pump_stream`
  failed because it expected a `DownstreamClosed` verdict. The public pump
  drains, so its scenario keeps `the pump logged the broken-pipe drain` and
  `the source is drained to end of input`; only the pipeline scenario asserts
  `the pump stopped before draining the source`. The close steps shared by both
  scenarios live in `unix_tests/steps/close.rs`.
- **Clippy's module naming shaped the test layout.** Adding the
  `unix_tests/steps/close.rs` child made `steps.rs` a self-named module file,
  which `clippy::self_named_module_files` rejects, so the parent moved to
  `unix_tests/steps/mod.rs`. Passing the pump entry points through wrapper
  closures also tripped `clippy::redundant_closure`; the step helpers now take
  the function items directly.
- **A pre-existing timing property can flake under host load.** The
  `test_byte_teardown_bound_properties.py` Hypothesis properties assert a
  wall-clock bound with 20 ms of scheduling slack; one run on this head
  exceeded it by less than a millisecond and Hypothesis reported a
  `FlakyFailure` it could not reproduce. The module is untouched by this branch
  and passed on the rerun. The spelling gate likewise caught a non-oxendict
  `-isable` spelling in a new test docstring; en-GB-oxendict requires
  `recognizable`.
- **Review repairs crossed two structural caps.** The new result validation
  pushed `_pipeline_stream_native_cleanup` past Pylint's 400-line limit, and
  the new splice-rig method and byte validation crossed CodeScene's
  complex-method threshold. Moving result validation and descriptor cleanup into
  `_pipeline_stream_native_completion`, and extracting helpers from the splice
  rig, restored both modules to a 10.00 health score and kept the touched
  modules under 400 lines.

**Discovery: test-owned descriptor hand-off needs an explicit opt-in.** When
the mutable dispatch hooks were replaced by `_PumpStreamDispatchDependencies`,
the old automatic permission for a closing reader (any non-`None`
`raw_fd_extractor`) became the explicit `permit_closing_reader` flag; a later
review round moved that exception out of production entirely (see the final
repair note). The synthetic native-pump behaviour support still needs the
permission: with a fast-exiting producer such as `echo`, the reader transport
can already be closing when the hop hands off, so without the test-owned
permission the hop declines and the cancellation scenario never starts its
native worker. The telemetry cancellation behaviour test exposed this; the
synthetic support now wraps `_pause_reader_transport` in its own context and
the closing-reader tests pin the default-declined case.

**Discovery: which read end releases the producer.** The producer's next write
fails only when *every* read end of its stdout pipe is closed. The native
hand-off holds three: the asyncio transport's descriptor, the worker duplicate
opened from `/proc/self/fd`, and the `os.dup` of that duplicate which Rust
borrows. Closing the transport alone therefore releases nothing while the
worker is still running — its duplicates keep the pipe readable. This is why
the Rust loop must stop at the first downstream close: until the worker
settles, the completion callback cannot close the duplicates, so an unbounded
drain holds the pipe open for ever.

**Discovery: the bounded window belongs in the coordinator, not the worker.**
The Python pump discards for 0.25 s and then releases. The same policy can be
applied to a native hop after the worker has settled, at which point the
worker's duplicates are gone and only the transport's descriptor remains. So
the coordinator resumes the reader (the completion callback already does), runs
the *same* bounded post-close drain the Python pump runs, and releases only if
that window expires. Both backends then share one implementation of the
window's length and of the release, and a producer that finishes within it is
never broken-piped. The native worker itself does no discarding after the
close; the pipeline pump entry's contract is "stop at the close, report it",
while the standalone pump still drains to end of input.

**Discovery: the 400-line guideline and the Pylint test exemption differ.** At
the rebased base, `test_pipeline_streams_acquisition_failure.py` (741 lines),
`test_pipeline_streams_handoff_concurrency.py` (500),
`test_pipeline_streams_handoff_faults.py` (427), `test_pump_metrics_adapter.py`
(402), and `test_pump_metrics_held_pairs.py` (451) were already over 400 lines;
they are under `PYLINT_TEST_TARGETS`, where `too-many-lines` is disabled. Three
changed modules this work did push from below to above 400
(`_pump_stream_dispatch_support.py` 378 to 423,
`test_pipeline_streams_duplicate_setup.py` 392 to 410, and
`test_pump_stream_dispatch_selection.py` 338 to 546); they were split into
focused modules, each under 400, and all new modules also stay under 400.

## Decision log

- **Decision:** report the downstream close as a typed `PumpSummary` rather than
  reusing `PumpError::BrokenPipe`. **Rationale:** the close is a normal outcome
  for a pipeline hop, and the Python pump models it as a value
  (`_WriteOutcome.CLOSED`, `StreamOperationOutcome.DOWNSTREAM_CLOSED`). Raising
  it would force the native boundary to convert a success into an exception and
  the hand-off to catch it to distinguish "closed" from "failed". **Date:**
  2026-12-14.

- **Decision:** stop the transfer loop at the first non-fatal downstream-close
  failure instead of draining the reader to EOF. **Rationale:** this is the
  policy that makes an early close terminate the hop. The read end is what the
  producer blocks on; the hop must relinquish it, and it must do so
  deterministically rather than after an unbounded drain. **Date:** 2026-12-14.

- **Decision:** keep `rust_pump_stream` returning an `int`, with the private
  pipeline entry point added below. **Rationale:** the documented Python
  contract and its tests pin the integer return. The pipeline coordinator needs
  the close verdict, so `rust_pump_pipeline_stream` returns
  `(bytes_written, downstream_closed)` while the standalone entry point never
  needs to expose it and no exported API changes. This entry is superseded by
  the next decision. **Date:** 2026-12-14.

- **Decision (supersedes the previous entry):** add a private pipeline entry
  point, `rust_pump_pipeline_stream`, returning
  `(bytes_written, downstream_closed)`, and restore the standalone
  `rust_pump_stream` to draining its source to end of input. **Rationale:** the
  previous decision changed the standalone pump's behaviour to stop at the
  close, which broke a documented contract its callers rely on: a caller that
  expects the pump to consume the reader no longer gets that. The approved
  Coding Plan (design choice 2) chose a private pipeline entry point precisely
  so the two contracts stay separate. `cuprum-streams` therefore carries a
  `TransferMode`: `DrainToEof` is the standalone default and `StopAtClose` is
  the pipeline one. `pump_stream_files` dispatches to the Linux splice path or
  the read/write fallback; both accept the same `TransferMode` and report the
  same `PumpSummary`, while the read/write loop shares its transitions through
  the pure `advance_with` state machine and the splice path retains its own
  `accumulate_splices`/`finish_after_close` loop. The dispatcher probes the
  capability per hop (initially through `has_pipeline_pump`, later replaced by
  the explicit backend decision below) and declines with
  `pipeline_pump_unavailable` on a wheel that predates the entry point, falling
  back to the Python pump rather than silently draining a pipeline hop.
  **Date:** 2026-12-15.

- **Decision:** perform the reader release on the event loop, from
  `_pump_stream_dispatch`, after `_run_rust_pump_with_blocking_fds` has
  returned (which is after the completion callback closed every duplicate and
  resumed the transport). **Rationale:** no descriptor is closed from another
  thread, the worker's duplicates are provably gone, and the coordinator is the
  only frame that holds both the `StreamReader` and the active read size.
  Routing through `_RustPumpState.release_reader` at settlement would either
  release while the duplicates were still open — achieving nothing — or require
  carrying the `StreamReader` down into the completion callback. **Date:**
  2026-12-14.

- **Decision:** the post-close window and the release are one shared helper,
  `_settle_downstream_close`, used by both `_relay_chunks` and the native hop.
  **Rationale:** the two backends must not drift on the window's length, the
  logged diagnostics, or the suppressed-error classes. The native hop passes no
  `measurement`, so a native transfer is not counted as a pure-Python
  `pipeline_transfer`. **Date:** 2026-12-14.

- **Decision (supersedes the earlier drain-module placement):** the native
  hop's post-submission settle lives in `_pump_stream_dispatch` in
  `cuprum/_pipeline_streams.py`. **Rationale:** `_pipeline_streams.py` sits
  close to the 400-line cap, so the window and release helpers were moved out
  of it, while the call stays in the dispatcher — the only frame that holds
  both the `StreamReader` and the settled worker's result. The drain module
  settles the hold outcome and releases the unactivated pair before submission;
  it performs no post-close settlement. **Date:** 2026-12-14.

- **Decision (supersedes the single `_streams_pump_release` placement):** the
  bounded drain policy lives in `cuprum/_streams_pump_settle.py` and the
  transport release in `cuprum/_streams_pump_release.py`. **Rationale:** the
  settle module owns the timeout and cancellation policy, while the release
  module owns only the best-effort close and its terminal diagnostics; keeping
  the policy and the side-effect adapter separate makes each independently
  testable and keeps both modules well below the 400-line cap. **Date:**
  2026-12-19.

- **Decision (supersedes the capability and substitution-hook seam):** the
  pipeline pump capability is resolved into an explicit immutable
  `PipelinePumpBackend` (`AVAILABLE`, `ABSENT`, or `LOAD_FAILED`) by
  `resolve_pipeline_pump_backend`, with an optional loader for tests, and
  dispatch receives that backend in its immutable dispatch plan. **Rationale:**
  a mutable module-global hook couples tests to import order and hides the
  capability state; an explicit value makes the load-failure path a typed
  state, keeps production resolution at the dispatch edge, and lets tests
  inject a backend without patching module internals. The direct entry point
  also accepts an optional loader so its refusal path can be tested without
  replacing module state. **Date:** 2026-12-19.

- **Decision (compatible with the private pipeline entry point above):** the
  native `PumpSummary` does not cross the Python boundary as a summary type.
  `cuprum-rust` projects it to `(bytes_written, downstream_closed)` on
  `rust_pump_pipeline_stream`, and the Python coordinator consumes the close
  flag to decide whether to run `_settle_native_hop`; `rust_pump_stream` still
  returns only `bytes_written` and drains to end of input. **Rationale:** the
  release runs in the coordinator after the worker settles, and the close
  verdict tells it when the worker stopped short so an ordinary end of input is
  not treated as a downstream close. **Date:** 2026-12-14.

- **Decision (refines the explicit-backend decision above):** a dispatch plan
  built without an explicit backend defers the capability probe to
  `_try_rust_pump`, after raw descriptor extraction and before pausing or
  duplicating anything. **Rationale:** resolving in `make_pump_dispatch_plan`
  made every pipeline, including one selected for the Python backend, import
  the native extension. Deferring keeps Python dispatch free of native loading
  while still reporting the typed `LOAD_FAILED`/`ABSENT` capability decline at
  the Rust hand-off boundary. **Date:** 2026-12-20.

## Outcomes & retrospective

The design that shipped is the one the plan chose: the Rust transfer stops at
the downstream close and returns a typed `PumpSummary`, and the Python
coordinator runs the shared bounded window after the worker settles, so both
backends release a still-writing producer through the same rule. The standalone
`rust_pump_stream` still drains to end of input and returns an `int`; the
private `rust_pump_pipeline_stream` carries the stopping contract and close
verdict to the pipeline coordinator.

What the plan did not anticipate:

- **Where the release runs.** `_RustPumpState.release_reader` already existed,
  but releasing at settlement from inside the worker's own teardown achieves
  nothing: a running worker holds reader duplicates that keep the pipe
  readable. The window has to run in `_pump_stream_dispatch`, after
  `_run_rust_pump_with_blocking_fds` has returned. This is recorded in
  *Surprises & Discoveries* and in design § 13.6.
- **Observability is part of the change.** CodeRabbit's pre-merge review
  correctly held that extending the release to native hops made the feature
  less observable, because a forced close was visible only at `DEBUG`. The
  release now reports `stream_reader_released` and
  `stream_reader_release_skipped` at `WARNING` with bounded fields, and a
  native hop measures its settle as a `native_hop_settle` stream operation
  rather than masquerading as a Python `pipeline_transfer`.
- **A test that only ever passed on one platform.** The Windows regression
  asserted that the whole payload remained unread, which holds on the Unix
  fallback (a suffix check) but not on Windows, where the adapter reads one
  chunk before its first write. Linux gates never compile `#[cfg(windows)]`, so
  only `Native contracts (windows-2022)` could catch it. `make lint-windows`
  type-checks that arm, but nothing substitutes for a Windows test *run*.

Residual limits, unchanged from the design: the release is best-effort. A
finite burst can outlast the 0.25 s window, a skipped or failed close may leave
the reader open, and a producer that handles the broken pipe without exiting
keeps running — so a run that must settle whatever its producer does still
needs its own pipeline `timeout=`. The change makes the hang unlikely and
shared across backends; it does not remove the need for a deadline.

## Conformance basis

- Users' guide § "When a stage stops reading early" (`docs/users-guide.md`):
  states the shared rule for both backends, the best-effort caveat, the
  `WARNING` diagnostics, and the pipeline `timeout=` as the bound of last
  resort.
- Design § 13.6 (`docs/cuprum-design.md`): records the native transfer rule,
  the release ordering and grace-expiry exception, and the `native_hop_settle`
  measurement.
- Developers' guide: documents the typed close, the two transfer contracts,
  the shared release helper, and the Unix behavioural step layout.
- Migration guide (`docs/v0-2-0-migration-guide.md`): records the behaviour
  change for Rust-backend pipelines that previously waited for a producer.
- ADR-0002 (`docs/adrs/adr-0002-additional-rust-components.md`): its addendum
  records the native pipeline stop-at-close lifecycle decision.
- `CHANGELOG.md`: carries the entry under the next unreleased section.

## Verification plan

Acceptance commands, run in order, each logged under
`/tmp/<gate>-cuprum-<branch>.out`:

1. `make check-fmt`
2. `make typecheck`
3. `make lint`
4. `make test`
5. `make markdownlint`
6. `make nixie` (if any Mermaid diagram changes)
7. `make lint-windows`
8. `make test-extension`
9. `make boundary-contract`
10. `make boundary-kani` for the proof evidence (the hosted `extended` job
    runs the same target).

Rust-specific focused commands:

- `cd rust && cargo nextest run -p cuprum-streams` (via the Makefile's
  `RUST_DEBUG_CARGO` route if a direct run is not configured).
- `cd rust && cargo test -p cuprum-streams --doc`.

New regressions:

- Rust: the pipeline `pump_pipeline_stream` stops at a broken downstream
  before draining the source and reports `downstream_closed: true` with the
  bytes accepted before the close; the standalone `pump_stream` drains the
  source to end of input and reports `downstream_closed: false`; a normal
  transfer reports `downstream_closed == false`; the splice path honours the
  same `TransferMode`.
- Python: a native hand-off whose worker reports a downstream close releases
  the upstream reader transport exactly once; a normal hand-off does not.
- Behaviour: the continuing-producer pipeline settles within its deadline under
  the Rust backend on Linux (the exact scenario that times out with the old
  drain).

Outcome of this plan's acceptance: head `4f0a336da` passed the nine
deterministic gates recorded under EP-M4, and `make boundary-kani` passed all
13 reviewed harness identities (7 `cuprum-native-io` and 6 `cuprum-streams`;
Kani 0.67.0, CBMC 6.8.0; 0 failures in 629 s; log
`/tmp/boundary-kani-cuprum-822.out`). The pull-request repair round passed the
same gates on the current head: `make check-fmt` (9 s), `make typecheck` (10 s),
`make markdownlint` (109 s, including spelling), `make nixie` (2 s),
`make lint-windows` (1 s, warm cache), `make test-extension` (207 s),
`make boundary-contract` (899 s), `make lint` (1990 s, including Clippy,
Whitaker, interrogate, duplication, spelling, and actionlint), and `make test`
(4102 s: 6690 Python tests passed with 33 skipped, 315 nextest tests passed
with 40 skipped, and the doctests passed). The first `make test` attempt failed
on the descriptor-reuse spy, which was updated to the tuple contract.

The final review round passed the same gates after replacing the mutable
dispatch hooks with explicit `PipelinePumpBackend`/plan injection, splitting
the settle and release modules, and moving the splice regression into a child
process. Local results: `make check-fmt` and `make typecheck` passed;
`make lint` passed (including the duplication gate after removing the
now-unmatched `_streams_pump` allowlist entry); `make test` passed in 1998 s
with all Python sessions green (9103 passed, 45 skipped across 43 sessions; the
main unit session ran 6695 passed, 33 skipped), 315 nextest tests passed with
40 skipped, and the doctests passed. Two in-process timing-sensitive tests
(`test_public_run_releases_the_fallback_pipes_a_descendant_holds` and
`test_blocked_observer_stops_the_child_writing`) failed once under host load
and passed alone and on the full rerun. `make markdownlint` passed (51 s,
including spelling), `make nixie` passed (3 s), `make lint-windows` passed (259
s), `make test-extension` passed on rerun (272 s; 472 passed, 12 skipped, plus
40 native-boundary tests; the first attempt failed four 1 s deadline tests
under host load, all of which passed alone). `make boundary-contract` passed
(228 s), and `make boundary-kani` passed all 13 reviewed harness identities (54
s; Kani 0.67.0, CBMC 6.8.0; 0 failures). The focused Rust suite reports the
stop-on-close contract from both transfer loops and the draining standalone
contract, the Python modules pin the settle outcome, the release record, and
the dispatcher wiring (including a negative control that fails when the
dispatcher bypasses the measured settle), and the extension-gated regression
observes a `SUBMITTED` native hand-off before asserting the producer exited
non-zero. `Native contracts (windows-2022)` is the only runner that compiles
and executes `windows_tests.rs`; `make lint-windows` type-checks that arm but
does not run it.

The second final review round addressed six CodeRabbit findings and ten
CodeScene findings on top of `d8a4fdc3a`. Backend resolution now runs inside
the pipeline entry's writer-cleanup guard, so any loader failure closes the
transferred writer. The paused-reader completion callback checks the settlement
future before setting it, so cancellation cannot surface `InvalidStateError`.
The failing-pump test double closes its adopted writer on every exit path, and
the clean-transfer test requires `TRANSFERRED`. `cuprum-streams` moved the
platform transfer adapters and shared read/write loop into `transfer.rs`
(`lib.rs` is now 346 lines), and the real-pipe stop-at-close regressions share
a bounded harness that keeps the source writer open but releases it on timeout
and fails with a diagnostic. The monolithic `_rust_pump_test_helpers.py` was
split into cohesive `_test_helpers` and `_support` modules by responsibility,
`load_pipeline_pump` delegates to `require_pump`, `_try_rust_pump` delegates
capability decisions to `_pipeline_backend_can_pump`, and four oversized test
methods were decomposed; local `cs review` scores for every touched Python,
test, and Rust file are 10.0. An unverified CodeRabbit concern about
cancellation during the post-pump writer close was checked and refuted: the
pipeline's timeout, error, and non-positive-deadline routes terminate stages
before cancelling pipe tasks, so the producer's write end closes independently.
An initial lint run caught four `clippy::shadow_reuse` denials in the new
bounded-test bindings, and a later attempt failed at spelling until the staged
index matched the deleted helper module; both were corrected.

Local gates then passed sequentially: `make check-fmt` (4 s), `make typecheck`
(3 s), `make lint` (210 s; pylint 10.00/10, Skylos, duplication, interrogate
100%, Clippy, Whitaker, spelling, yamllint, actionlint), `make test` (837 s;
main unit session 6697 passed, 33 skipped, nextest 315 passed with 40 skipped,
doctests passed), `make markdownlint` (70 s, including spelling), `make nixie`
(11 s), `make lint-windows` (29 s), `make test-extension` (377 s; 472 passed,
12 skipped, plus 40 boundary-parity tests), `make boundary-contract` (479 s),
and `make boundary-kani` (1015 s; all 13 reviewed harnesses passed, Kani
0.67.0, CBMC 6.8.0).

The hosted CI merge with `main` at `18c5d5c27` then exposed a merge-dependent
failure: the new `cuprum/unittests/test_idle_observation.py` imported
`RecordingCollector` from the deleted `_rust_pump_test_helpers` module. After
rebasing onto that target, the import now points at
`_pump_metrics_test_helpers`, and the missing docstring that the interrogate
gate reported on the nested cancellation helper was added. `make check-fmt` and
`make typecheck` pass on the rebased head.

The next review/coverage round addressed three assessment findings and four
extensionless coverage failures. Building a plan no longer probes the native
extension: `make_pump_dispatch_plan` stores only an optional backend, and
`_try_rust_pump` resolves it at the Rust capability check through
`_resolve_dispatch_backend`/`_with_pipeline_backend`, so Python-selected
dispatch never imports the extension.
`test_pump_stream_dispatch_lazy_backend.py` pins Python dispatch with a failing
loader, the public Python pipeline path, and a deferred Rust plan that resolves
exactly once. The native-hop observation tests now force the Rust dispatcher
and backend availability, and the prefix-close regression exercises the real
`_drain_reader_buffer` for both `BrokenPipeError` and `ConnectionResetError`,
checking the downstream write and drain attempt, worker-pair acquisition and
closure, skipped submission, reader pause/resume, `PREFIX_DOWNSTREAM_CLOSED`,
and the single bounded `NATIVE_HOP_SETTLE`. The public acquisition-failure
pipeline test injects an explicit `AVAILABLE` backend so it remains valid
without the extension installed.

The 400-line reconciliation is recorded in *Surprises & Discoveries*, and the
three modules this work pushed past 400 lines were split into focused modules
under the threshold. The proof documentation now states the actual boundary:
`advance_with` is the shared read/write transition policy with `TransferMode`,
`drive` is the shared test/proof driver, Kani is bounded model checking of the
pure state machine over symbolic read lengths, write byte counts, and starting
states, with saturating `u64` accounting and the draining harness's non-zero
read assumption; it does not prove unbounded iteration, eventual EOF,
descriptor cleanup, or error classification. The compile-fail doctests pin
module privacy only. The Linux splice path has its own loop, tested separately
by Rust unit tests, Unix BDD, and extension-gated regressions rather than by
Kani or by end-to-end proof claims. The final candidate's deterministic gates,
including `make boundary-kani` with its per-harness report, are recorded in the
PR evidence against the exact accepted head.

The next assessment round found three ExecPlan items and one
proof-documentation correction. Direct deferred hand-offs now resolve their
backend before pausing or acquiring descriptors, so a loader exception that is
not an `ImportError` leaves no descriptor, mode, or reader state to roll back.
`test_direct_deferred_resolution_failure_leaves_no_handoff_state` pins that
ordering, and the native-load rollback test records the acquired pair, restored
blocking modes, and balanced reader pause/resume. The profiling telemetry
documentation in the users' guide, migration guide, benchmarks README, and
developers' guide now lists all three `StreamOperation` values, including
`native_hop_settle`. The two test methods that failed the hosted CodeScene
quality gate were decomposed into shared fixtures and helpers without changing
their lifecycle assertions, and the Kani module documentation now states
symbolic `u64` saturation, the `advance_with` guard, and the visibility-only
scope of the compile-fail doctests. The exact accepted head's gates and
per-harness Kani report are recorded in the PR evidence.

The next assessment round found one remaining documentation inconsistency:
`pump_machine.rs` and `lib.rs` still implied that the transition type or module
privacy alone made a write-after-close transition impossible, and `lib.rs`
named the test-only `advance` wrapper as the transition constructor. Those
comments, together with the design and developers' guide passages they
summarize, now state that the guard in `advance_with` enforces the precondition
and constructs the transition only for a permitted iteration, and that the
compile-fail doctests pin external visibility only and do not constrain code
inside the module. No runtime behaviour changed.

The final review round addressed CodeRabbit review `6429290159` and its failed
Unit Architecture pre-merge check. `_PumpStreamDispatchDependencies` now holds
only the production raw-descriptor extractor and Python fallback pump:
`on_rust_fd_path_attempt`, `force_fd_extraction_failure`, and
`permit_closing_reader` were removed along with the production
`_permit_test_owned_descriptor_handoff` helper. Tests override dispatch through
test-owned extractors and backends, and
`tests/behaviour/_synthetic_native_pump_support.py` scopes its closing-reader
permission by wrapping `_pause_reader_transport`. A new synthetic-path
regression replaces the deleted hand-off seam module. The cancellation and
cleanup test helpers duplicate fixture descriptors before transferring them to
`_RustPumpState`, and `_pump_execution_support.py` settles the worker task in a
`finally` block while preserving the normal-path `CancelledError`. The
cancellation test executor now sets `idle_limit=0`, the concurrent-hand-off
release checks for `_RustHopResult.TRANSFERRED` directly, and the developers'
guide stopping rule includes downstream closure under `StopAtClose`. Focused
tests covering dispatch, cancellation, cleanup, hand-off concurrency, metrics,
spans, and the synthetic native path passed before the full candidate gate run.
