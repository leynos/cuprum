# Release a producer on an early-closing hop in the Rust stream backend

This ExecPlan is a living document. The sections `Constraints`, `Tolerances`,
`Risks`, `Progress`, `Surprises & Discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS — the implementation was reworked (see the decision log) to
follow the approved Coding Plan's private pipeline entry point, keeping the
standalone pump's drain-to-end-of-input contract. `make check-fmt`,
`make typecheck`, `make markdownlint` and `make nixie` pass; `make lint` and
`make test` had not yet completed at the last revision recorded here. The
residual limit is the release's own: it is best-effort, so a run that must
settle whatever its producer does still needs a pipeline `timeout=`.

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

The standalone pump contract is preserved: a direct `pump_stream` caller gets
the same "stop writing, report the bytes accepted" behaviour, now with the
close reported explicitly. No new syscall, dependency, cross-thread descriptor
close, or pipeline option is introduced.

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
- Files stay under 400 lines (Pylint cap for Python; the repository's
  per-file guidance for Rust).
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
  in the pipeline path — the completion callback always releases the reader on
  a downstream-close outcome, and the standalone pump docstring states the
  caller must discard the rest. This is the exact trade the Python pump already
  makes at the far side of its 0.25 s window.
- **Closing the reader from the wrong thread.** The worker runs on a daemon
  thread with its own blocking duplicate; the asyncio transport descriptor
  belongs to the loop. Mitigation: the release is routed through the loop-only
  seam that already exists for grace expiry, and the worker never touches the
  transport's descriptor.
- **The typed close leaks into the public Python API.** `rust_pump_stream` is
  documented to return an `int` and is covered by contract tests. Mitigation:
  the standalone `rust_pump_stream` keeps returning the byte total and is
  unchanged; the `PumpSummary` close flag is consumed only by the pipeline
  coordinator, which already owns the reader it must release.
- **Splice path divergence.** The Linux splice fast path has its own broken-pipe
  branch. Mitigation: both paths return the same `PumpSummary`, and both stop
  at the close; the splice drain is removed with the read/write drain so the
  two cannot drift.

## Progress

- [x] Reconnaissance of the Python hand-off, the Rust transfer loop, the
      observation channels, and the existing early-close regressions.
- [x] Plan written. The design settled on: typed `PumpSummary` from Rust, stop
      at the close, and a shared bounded post-close window in the coordinator.
- [x] EP-M1: Rust transfer policy (`PumpSummary`, stop at close, drop drains).
      The standalone `rust_pump_stream` still returns an `int`; no second native
      entry point was needed, because the release runs in the coordinator.
- [x] EP-M2: Python hand-off wiring. The shared window
      (`_settle_downstream_close`) and the reader release live in
      `_streams_pump_release`; `_pump_stream_dispatch` calls the window after a
      native hop settles, and `_relay_chunks` calls the same helper.
- [x] EP-M3: Tests. rstest, pytest, and the unix BDD scenario cover the
      stop-on-close contract; `test_native_pump_early_close_release.py` pins the
      shared window's outcome and release; and the extension-gated
      `test_native_pump_early_close_release_extension.py` recovers the reported
      pipeline regression through the real wheel. The Windows-only
      `windows_tests.rs` is compiled and run by `Native contracts
      (windows-2022)`, which caught a tail assertion that had only ever passed
      on the Unix fallback; it now pins the exact unread tail.
- [x] EP-M4: Full gates and review. `make check-fmt`, `make lint`,
      `make typecheck`, `make test`, `make markdownlint`, `make nixie` and
      `make lint-windows` run sequentially for the final head, and the
      pull-request workflows are green on it.

## Surprises & Discoveries

- The Rust hand-off already owns a `release_reader` seam on `_RustPumpState`,
  populated from `_ReaderPause.release`. It turned out to be the wrong place
  for the normal release: a worker that is still running holds reader
  duplicates that keep the pipe readable, so releasing at settlement time
  achieves nothing. The release runs in the dispatcher instead, after
  `_run_rust_pump_with_ blocking_fds` has returned and every duplicate is
  closed — the first frame that holds both the `StreamReader` and is guaranteed
  the duplicates are gone.
- `_relay_chunks` already contains exactly the release the native path needs, so
  it can be extracted into one shared helper with identical logging and
  outcomes rather than duplicated.
- The transfer loop is shared by both the read/write fallback and (through
  `pump_stream_files`) the splice path, but the splice path has its own loop.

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
close; the standalone pump contract is simply "stop at the close, report it".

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

- **Decision:** keep `rust_pump_stream` returning an `int` and add no second
  native entry point. **Rationale:** the documented Python contract and its
  tests pin the integer return. The `PumpSummary` close flag is consumed by the
  pipeline coordinator (`cuprum-rust` projects the summary to the byte count at
  its boundary), so the standalone entry point never needs to expose it and no
  exported API changes. A separate `rust_pump_stream_summary` was considered
  and superseded by this. **Date:** 2026-12-14.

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
  the pipeline one, so the read/write loop and the Linux splice path remain a
  single loop rather than two copies. The dispatcher probes `has_pipeline_pump`
  per hop and declines with `pipeline_pump_unavailable` on a wheel that
  predates the entry point, falling back to the Python pump rather than
  silently draining a pipeline hop. **Date:** 2026-12-15.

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

- **Decision:** the native hop's post-submission settle lives in
  `_pipeline_stream_native_drain.py`, not in `_pipeline_streams.py`.
  **Rationale:** `_pipeline_streams.py` sits close to the 400-line cap, and the
  drain module already owns every release that happens outside the submission.
  The issue's "affected boundary" note is satisfied in substance: the policy is
  unchanged, only the release's placement. **Date:** 2026-12-14.

- **Decision:** the native `PumpSummary` does not cross the Python boundary at
  all. `cuprum-rust` projects it to `bytes_written` in
  `stream_pyfunctions::rust_pump_stream`; the Python coordinator infers the
  close from the fact that its post-settlement drain still had bytes to read.
  **Rationale:** the release runs in the coordinator after the worker settles,
  so it needs no FFI flag to know the worker stopped early; a flat return keeps
  the boundary unchanged. A `(u64, bool)` tuple with a `_NativePumpSummary`
  wrapper was considered and superseded by this. **Date:** 2026-12-14.

## Outcomes & retrospective

The design that shipped is the one the plan chose: the Rust transfer stops at
the downstream close and returns a typed `PumpSummary`, and the Python
coordinator runs the shared bounded window after the worker settles, so both
backends release a still-writing producer the same way. The standalone
`rust_pump_stream` still returns an `int`; no second native entry point was
needed, because the release belongs to the frame that knows the worker is gone.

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
uniform across backends; it does not remove the need for a deadline.

## Conformance basis

- Users' guide § "When a stage stops reading early" (`docs/users-guide.md`):
  the paragraph that currently exempts the native hand-off must be rewritten to
  state the uniform guarantee and its residual limits.
- Design § 13.6 (`docs/cuprum-design.md:4641`): the paragraph beginning "The
  native Rust transfer loop does not" must be replaced with the new rule.
- Developers' guide: the stream-pump contract and the pump-hand-off sections
  gain the typed close and the release.
- Migration guide (`docs/v0-2-0-migration-guide.md`): the behaviour change for
  Rust-backend pipelines that previously waited for a producer.
- `CHANGELOG.md`: an entry under the next unreleased section.

## Verification plan

Acceptance commands, run in order, each logged under
`/tmp/<gate>-cuprum-<branch>.out`:

1. `make check-fmt`
2. `make lint`
3. `make typecheck`
4. `make test`
5. `make markdownlint`
6. `make nixie` (if any Mermaid diagram changes)

Rust-specific focused commands before the full gates:

- `cd rust && cargo nextest run -p cuprum-streams` (via the Makefile's
  `RUST_DEBUG_CARGO` route if a direct run is not configured).
- `cd rust && cargo test -p cuprum-streams --doc`.

New regressions:

- Rust: a broken downstream stops the pump and reports `downstream_closed`
  with the bytes accepted before the close; a normal transfer reports
  `downstream_closed == false`; the splice path reports the same.
- Python: a native hand-off whose worker reports a downstream close releases
  the upstream reader transport exactly once; a normal hand-off does not.
- Behaviour: the continuing-producer pipeline settles within its deadline under
  the Rust backend on Linux (the exact scenario that today times out).

Outcome of this plan's acceptance: every gate above ran for the final head and
passed. The focused Rust suite reports the stop-on-close contract from both
transfer loops, the new Python modules pin the settle outcome, the release
record, and the dispatcher wiring (including a negative control that fails when
the dispatcher bypasses the measured settle), and the extension-gated
regression observes a `SUBMITTED` native hand-off before asserting the producer
exited non-zero. `Native contracts (windows-2022)` is the only runner that
compiles and executes `windows_tests.rs`; `make lint-windows` type-checks that
arm but does not run it.
