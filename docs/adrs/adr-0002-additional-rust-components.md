# Architectural decision record (ADR) 002: Additional Rust components

## Status

Proposed.

## Date

2026-05-01.

## Context and problem statement

ADR-001 introduced an optional Rust extension for high-throughput stream
operations. The implementation now accelerates inter-stage pipeline pumping
when Cuprum can extract raw pipe file descriptors, and it preserves the pure
Python path as the behavioural reference implementation.

The current acceleration boundary is intentionally narrow. Pipeline pipe hops
can use `rust_pump_stream()`, including the Linux `splice()` path, but final
stdout and stderr consumption still use Python's asyncio readers. Tee
behaviour, output capture, line callbacks, custom encodings, and subprocess
lifecycle orchestration remain Python-owned. This keeps compatibility simple,
but it leaves measurable overhead in large-output commands and in workloads
that use `capture=True`, `echo=True`, or both.

Cuprum now also has profiling and benchmark tooling that can separate these
costs. The end-to-end throughput benchmark measures pipeline execution across
payload sizes, pipeline depths, callback modes, and stream backends. The tee
hot-path profiling harness measures parent-side capture and echo behaviour with
deterministic fixtures, Linux `perf`, optional `py-spy`, and per-scenario
artefacts under `dist/profiles/`.

The next Rust performance work should therefore expand the extension only where
profiling shows sustained wins, and only where Cuprum can preserve existing
runtime semantics without turning Rust into a second, divergent execution
engine.

## Decision drivers

- Preserve the public API and the `CUPRUM_STREAM_BACKEND` contract from ADR-001.
- Keep pure Python first-class for compatibility, observability, and debugging.
- Improve high-volume subprocess output handling, not only inter-stage pumping.
- Release the Global Interpreter Lock (GIL) around long-running I/O loops.
- Avoid Python per-chunk allocation, decoding, and sink flush overhead where
  Rust can safely own the hot path.
- Make performance claims from profile artefacts, not implementation intuition.
- Keep unsupported behaviours on the Python path rather than approximating
  them in Rust.

## Requirements

### Functional requirements

- Existing `SafeCmd.run`, `SafeCmd.run_sync`, `Pipeline.run`, and
  `Pipeline.run_sync` semantics must remain unchanged.
- Forced `CUPRUM_STREAM_BACKEND=rust` must still fail fast when the native
  extension is unavailable.
- `CUPRUM_STREAM_BACKEND=auto` must continue to fall back to Python when a Rust
  component is unavailable, unsupported, or cannot extract suitable file
  descriptors.
- Line callbacks and observation hooks must preserve ordering and payload text
  exactly as the Python path does today.
- Non-UTF-8 encodings and non-default error policies must stay on Python until
  Rust explicitly supports them with parity tests.
- Timeout and cancellation behaviour must continue to terminate subprocesses
  and return partial captured output where the current Python implementation
  does so.

### Technical requirements

- Native helpers should remain in the existing Rust workspace unless profiling
  identifies a stable boundary that justifies a new crate.
- Rust helpers should operate on raw file descriptors or platform handles, with
  explicit ownership rules for borrowed and consumed descriptors.
- All long I/O loops must release the GIL.
- Python dispatchers must be capability-based: select Rust only when the
  stream configuration, sink, encoding, and lifecycle requirements are known to
  be supported.
- Profile and benchmark output must record enough metadata to compare runs
  across commits and machines.

### Native pipeline descriptor hand-off

The inter-stage native pump uses an ownership-safe descriptor hand-off. Asyncio
retains ownership of each transport's original reader and writer descriptor.
Before native I/O begins, the dispatcher pauses the reader transport, completes
the transfer of bytes already buffered in `StreamReader`, and creates
worker-owned duplicates for both ends. Buffered bytes are not discarded until
their transfer outcome is known. Blocking mode is applied only to the worker
duplicates; the original asyncio descriptors remain in their transport-owned,
non-blocking state.

Rust borrows the worker reader duplicate and never closes it. Rust consumes the
worker writer duplicate and closes it on every exit path so downstream readers
observe EOF. The Python hand-off owner closes the reader duplicate after the
worker settles and closes either duplicate when preparation or executor
submission fails. Cancellation waits for worker settlement before duplicate
closure, mode restoration, and reader-transport resumption. If a safe
preparation step cannot complete, dispatch falls back to the Python pump with
the original asyncio descriptors intact.

## Options considered

### Option A: Extend the existing native module incrementally

Add narrowly scoped PyO3 functions to `cuprum._rust_backend_native`, then route
eligible Python call sites to them through the existing backend dispatcher.
Each new Rust component has an explicit Python fallback.

This is the preferred shape. It reuses the current packaging, optional wheel,
availability probe, test matrix, and backend selection model.

### Option B: Add a native subprocess supervisor

Move spawning, pipe wiring, timeout handling, output capture, and pipeline
coordination into Rust as a larger native execution engine.

This may eventually produce the largest win for synchronous high-throughput
workloads, but it has the highest semantic risk. It duplicates timeout,
cancellation, hook, environment, working-directory, and result-shaping logic
that currently lives in Python.

### Option C: Use an external Rust helper process

Spawn a separate helper binary to own subprocess execution and stream copying.

This remains unattractive for the same reasons recorded in ADR-001: it adds
inter-process communication overhead, deployment complexity, and another
lifecycle boundary.

### Option D: Tune only Python buffer sizes and flushing

Increase `_READ_SIZE`, reduce flush frequency, and tune Python buffering.

This can still be a useful control experiment, but it does not remove event
loop round trips, Python object allocation, or GIL contention for large outputs.

The trade-offs are:

- Option A has low to medium compatibility risk, reuses the current wheel, has
  medium to high likely throughput upside, and needs incremental parity tests.
  It is the primary direction.
- Option B has high compatibility risk, reuses the current wheel, has high
  likely throughput upside, and needs full execution parity tests. It remains a
  later experiment.
- Option C has high compatibility risk, adds a helper binary, has medium likely
  throughput upside, and needs helper protocol tests. It remains rejected.
- Option D has low compatibility risk, no packaging impact, low to medium
  likely throughput upside, and uses existing Python tests. It is a baseline
  comparison.

## Proposed direction

Proceed with Option A and treat Option B as a later, evidence-gated experiment.
The Rust extension should grow by adding specific components that remove
measured hot-path costs while leaving unsupported behaviours on the Python path.

### Proposal 1: Add capture-only Rust stream consumption dispatch

Use the existing `rust_consume_stream()` function as the native implementation
for final stdout or stderr consumption when all of the following are true:

- `capture=True`;
- `echo=False`;
- no line callback is registered;
- the effective encoding is `utf-8`;
- the effective error policy is `replace`;
- the stream exposes a suitable raw file descriptor or platform handle.

This would accelerate large-output
`SafeCmd.run(output=RunOutputOptions(capture=True, echo=False))` and final
pipeline output capture without changing public API semantics.

The dispatcher must fall back to `_consume_stream_without_lines()` for custom
encodings, callbacks, echoing, missing descriptors, or any unsupported platform
behaviour.

### Proposal 2: Add raw sink echo and tee helpers

Introduce a Rust helper that consumes a pipe once and can independently:

- append bytes to the captured output buffer;
- write the same bytes to a raw sink file descriptor;
- decode captured bytes as UTF-8 with replacement semantics at the end.

This targets `echo=True` and `capture=True, echo=True` workloads where the sink
has a binary file descriptor, such as standard output, standard error,
`/dev/null`, or a pseudo-terminal sink. Text-only sinks, custom encodings, and
line callbacks should remain Python-owned.

On Linux, this helper can later use `splice()` and `tee()` experiments for
pipe-to-FD echo cases, but the first version should prefer a safe read/write
loop with reusable buffers. That gives the profiling harness a simple candidate
before adding more platform-specific branches.

### Proposal 3: Add Rust-side pump telemetry and buffer tuning

Add optional internal counters for Rust pump and consume operations:

- bytes read and bytes written;
- chunk count and configured buffer size;
- `splice()` attempts, hits, fallbacks, and non-fatal broken-pipe drains;
- elapsed native I/O time.

Expose these counters only to tests, debug logging, or profiling artefacts.
They should not become part of the public runtime API until the stability and
cardinality of the data are proven.

The same work should allow controlled buffer-size experiments without changing
public APIs. The default 64 KiB Rust buffer from ADR-001 should remain the
default until profile data justifies a change.

### Proposal 4: Prototype a synchronous Rust subprocess fast path

For `run_sync()` only, prototype a native subprocess helper for the simplest
safe case:

- no line callbacks or observe hooks;
- `capture` and `echo` modes supported only where Proposals 1 and 2 apply;
- supported UTF-8 replacement semantics only;
- no custom asynchronous cancellation integration beyond existing timeout and
  process termination requirements.

The Rust helper would spawn the process, consume stdout and stderr outside the
GIL, wait for exit, and return pid, exit code, captured output, and timing
metadata to Python. Python would still emit the existing plan, start, and exit
events and shape the public result objects.

This must remain a prototype until it proves that duplicated lifecycle logic
does not create behavioural drift.

### Proposal 5: Defer full native pipeline orchestration

Do not move complete pipeline spawning and coordination into Rust yet. The
current Rust pump already accelerates the dominant inter-stage pipe-copying
path. A full native pipeline runner should wait until profiling shows that
Python spawn coordination, task creation, or final stream collection dominates
after Proposals 1 to 4.

## Profiling and benchmark plan

The existing Cuprum profiling mechanism should be the evidence source for all
five proposals.

### Baseline protocol

Before implementing a component, capture baseline artefacts on the target
branch:

```bash
export RUSTFLAGS="-C force-frame-pointers=yes"
export PYTHONPERFSUPPORT=1
maturin develop --release
uv run python benchmarks/profile_tee_hotpath.py --profiler perf run
make benchmark-e2e
```

Use `--profiler none` for quick smoke comparisons and `--profiler perf` for
call-stack evidence. Use the deterministic fixture generator when the default
fixtures are absent.

### Scenario mapping

- Capture-only consume: profile `tee-devnull-nocb-s1` minus echo-only cost,
  add a capture-only scenario, and benchmark `*-single-nocb` plus
  `*-multi-nocb` with capture enabled.
- Raw sink echo and tee: profile `echo-devnull-nocb-s1`,
  `echo-pty-nocb-s1`, and `tee-devnull-nocb-s1`. Add pipeline benchmark rows
  with `echo=True` when the benchmark matrix grows to cover echo modes.
- Pump telemetry and buffer tuning: profile `echo-devnull-nocb-s4-python` and
  `echo-devnull-nocb-s4-rust`, then compare existing multi-stage
  Python-versus-Rust benchmark rows.
- Synchronous subprocess fast path: profile single-stage echo, capture, and
  tee worker scenarios, then add single-command throughput benchmark rows.
- Native pipeline orchestration: profile multi-stage Python-versus-Rust tee
  scenarios and compare the existing large multi-stage benchmark rows.

### Metrics to add before accepting performance claims

The profiling worker should continue to emit `worker-result.json`, but it
should add the following fields before any proposal is accepted:

- per-repeat wall-time samples, not only aggregate wall time;
- bytes per second and lines per second, derived from existing count fields;
- phase timings for spawn, pump, final consume, sink writes, callbacks, and
  result finalization where the code can measure them cleanly;
- backend component labels, for example `python-consume`, `rust-consume`,
  `rust-pump-splice`, or `rust-tee-readwrite`;
- Rust counters from Proposal 3 when the native path is used;
- reproducibility metadata: git commit, Python version, Rust profile,
  operating system, CPU model, and fixture hash.

The `perf` path should continue to produce `perf.data`, `perf.report.txt`,
`stacks.folded`, and `summary.json`. New Rust components should be accepted
only when those artefacts show the expected hot frames moving out of Python
chunk handling and into native I/O or kernel wait time.

### Acceptance thresholds

A component should not graduate from prototype to default `auto` dispatch
unless benchmark and profile data show all of the following:

- at least 20% lower median wall time for the targeted heavy scenario;
- no more than 5% regression for small-output and fallback scenarios;
- no increase in captured-output memory beyond the expected captured payload;
- no behavioural parity failures across existing unit, behavioural, and
  property-based stream tests;
- no regression beyond the existing 30% Rust ratchet threshold in Continuous
  Integration (CI).

## Migration plan

### Phase 1: Measurement schema

Extend the tee profiling worker result schema, scenario metadata, and summary
documentation with the metrics listed above. Keep existing fields stable so
current artefact consumers continue to work.

### Phase 2: Capture-only consume dispatch

Route eligible capture-only streams through `rust_consume_stream()`. Add unit,
behavioural, and property tests that prove parity for stdout, stderr, empty
streams, invalid UTF-8, large payloads, and forced Python fallback.

**Status (issue #127):** implemented but not yet integrated. The Phase 1 tee
hot-path profiling baseline provides hotspot evidence for capture-only consume
dispatch: capture double-touch accounts for about 51% of parent CPU in the
measured tee scenario. This evidence justifies the Phase 2 dispatcher
experiment, but it does not satisfy the wall-time acceptance gate by itself;
that gate still requires a Rust-versus-Python dispatcher benchmark showing at
least 20% lower median wall time for the targeted heavy scenario, plus the
regression checks listed above. The first dispatcher must remain narrower than
the public helper: fd-backed, UTF-8/replace, capture-only streams with no echo
sink and no line callbacks.

`rust_consume_stream()` ships in the wheel and is exercised by tests, but
production code does not route stream consumption through it yet. The symbol is
annotated as "implemented but not yet integrated" in `cuprum/_streams_rs.py`
and the users' guide so it is not mistaken for a wired bridge. A guard test
(`cuprum/unittests/test_rust_consume_integration_guard.py`) fails if production
code starts referencing the symbol without revisiting this decision. Phase 2
integration should remove that marker only alongside the dispatcher, fallback
path, and the Python/Rust parity property tests tracked by issue #90.

The same profiling baseline records adjacent work that should not be folded
into the initial `rust_consume_stream()` dispatcher:

- increasing `_READ_SIZE` to 16-64 KiB is a cheap Python-path improvement that
  stacks with Rust consume dispatch;
- line-callback workloads are dominated by Python observe-hook event
  construction and should be optimized separately;
- pseudo-terminal echo cost is mostly kernel-side, so raw-sink Rust helpers
  should not be expected to remove that cost.

### Phase 3: Raw sink echo and tee helper

Add the Rust raw sink helper behind capability checks. Extend the profiling
matrix with explicit capture-only and tee scenarios, including a
pseudo-terminal sink, and keep text-only sinks on the Python path.

### Phase 4: Native subprocess prototype

Prototype the synchronous fast path under an internal feature gate or testing
hook. Compare it against the Python path with the profiling harness before
allowing `auto` dispatch to select it.

### Phase 5: Pipeline orchestration decision

Revisit full native pipeline orchestration only after earlier phases have
profile evidence. Record a new ADR if the project chooses to move process
spawn, pipe wiring, and lifecycle coordination into Rust.

## Known risks and limitations

- Rust capture and tee helpers can drift from Python's exact decoding,
  flushing, and callback semantics if dispatch predicates are too broad.
- Raw file descriptor ownership remains subtle. A Rust helper must not close a
  descriptor still owned by an asyncio transport unless the Python side has
  explicitly transferred that responsibility. The borrow half of this contract
  is now centralized in the `with_borrowed_reader` RAII helper, which wraps the
  reconstructed handle in `ManuallyDrop` so a caller-owned reader FD is never
  closed on any exit path, including panic-unwind (issue `#125`); the writer FD
  is still deliberately consumed so it closes to signal EOF. See the
  developers' guide, "Rust FD-borrow ownership contract".
- A native subprocess fast path duplicates timeout and termination behaviour,
  which is correctness-sensitive and platform-dependent.
- Pseudo-terminal and terminal sinks can block differently from `/dev/null` or
  regular files, so raw echo support needs sink-specific profiling.
- More native branches increase wheel test coverage requirements across Linux,
  macOS, and Windows.
- Additional profile metrics can become noisy or expensive if collected during
  normal execution rather than only in benchmark or debug contexts.

## Outstanding decisions

- Should component-level Rust selection use only `CUPRUM_STREAM_BACKEND`, or
  should tests and profiling gain a private component override?
- Which raw sink types should qualify for Rust echo and tee dispatch in the
  first implementation?
- Should Rust learn additional encodings, or should non-UTF-8 output remain a
  permanent Python-only feature?
- Should CI ratchets add dedicated tee hot-path thresholds, or should they
  remain advisory until the scenario matrix stabilizes?

## Architectural rationale

Incremental native components match Cuprum's current architecture better than a
second execution engine. The existing Python code owns command construction,
allowlist enforcement, context propagation, hooks, result objects, and fallback
policy. Rust should own only the hot loops where it can reduce allocation,
copying, GIL contention, or syscall overhead without changing those contracts.

This keeps ADR-001 intact: the Rust extension remains optional, the Python path
remains the behavioural reference, and users keep the same public API.

## References

- ADR-001: `docs/adrs/adr-0001-rust-extension.md`
- Design specification: `docs/cuprum-design.md` Section 13
- Roadmap: `docs/roadmap.md` Phase 4
- Profiling guide: `benchmarks/README.md`
- Developer profiling notes: `docs/developers-guide.md`
- Current stream implementation: `cuprum/_streams.py`
- Current pipeline stream dispatch: `cuprum/_pipeline_streams.py`
- Current subprocess execution: `cuprum/_subprocess_execution.py`

## Addendum: Python-side pump descriptor lifetime (2026-08-24)

The Python pipeline now makes the native pump's descriptor boundary explicit.
`_run_rust_pump` retains the descriptor owned by the asyncio writer transport
and passes `rust_pump_stream` a duplicate, because the native pump consumes and
closes the descriptor it receives. Python closes that duplicate only if
blocking-mode setup or executor submission fails. Once submission succeeds, the
`_streams_rs` shim owns the hand-off: it closes the duplicate on native-load or
platform-preparation failure, or transfers it to Rust, which closes the
received resource. On Windows the shim converts the duplicate to an
independently owned Win32 handle and closes the duplicate CRT descriptor before
invoking Rust. The completion callback never closes the writer resource.
Descriptor-mode restoration and reader transport resumption still occur at
worker settlement, which prevents cancellation cleanup from racing with native
I/O while leaving the original asyncio transport descriptor under Python
ownership.

The regression coverage in
`cuprum/unittests/test_pump_stream_dispatch_rust_failures.py` exercises native
load failure and cancellation before worker settlement; the FD-blocking and
settlement tests retain the duplicate-versus-transport ownership checks.

## Addendum: releasing the paused reader at cleanup-grace expiry (2026-09-19)

Cancellation cleanup now waits for worker settlement only up to a caller
configuration ceiling, `ExecutionContext.native_pump_cleanup_grace`. Past that
ceiling the caller stops waiting and the completion callback takes over:
worker-owned duplicates stay quarantined until the worker settles, and the
completion callback closes its reader duplicate and restores callback-owned
state then, as the `2026-08-24` addendum describes.

Worker settlement is the ordinary point for reader transport resumption, but it
is not a point the caller can wait for once the grace expires: the completion
callback that would resume the reader runs on a loop the caller has already
closed. An expired hop therefore releases the paused reader transport at expiry
instead, closing it while the caller's loop can still run the close that frees
the descriptor. The later resumption at settlement becomes a no-op.

This narrows, rather than replaces, the ownership rule above. What must not
race native I/O is the worker's duplicated descriptors; the release closes only
the asyncio-owned original, once the worker — reading its own duplicate — can
no longer need the loop's reader. Descriptor-mode restoration and the
completion-callback contract are unchanged. See
[ADR-008](adr-0008-rust-pump-observation-channel.md)'s `2026-09-19` addendum
for the emitted phases and counters.

## Addendum: adapter validation and the pre-adoption gap (2026-11-19)

Both Python adapters now validate the buffer size and the raw reader descriptor
before any platform work. The transfer of the pump's writer still happens after
that validation and after the reader's platform conversion, so the interval
between a successful Python check and native adoption is not an ownership lock:
another thread can close and reuse a descriptor number in that interval. The
wrapper does not recheck an argument after transfer.

The ownership rule is unchanged, but it treats borrowing and adoption
differently. A caller must keep the reader bound to the intended resource until
the native call returns: both entry points borrow it for the duration of that
call, and neither takes ownership of it. A caller must keep the writer bound
only until the native entry adopts it. A failure before transfer leaves the
writer under Python ownership, and the adapter closes it; once transferred, the
writer belongs to the native side, which closes it on every exit path.

On Windows consume the adapter duplicates the validated CRT descriptor, sets
only that duplicate to binary mode, and closes it after the synchronous native
call. The caller keeps ownership and its original translation mode. The native
entry takes a further duplicate for its detached read, so neither duplicate
substitutes for the other. Negative and oversized values are rejected before
the CRT sees them, so they cannot surface as `OSError` from `get_osfhandle` or
`os.dup`. The check does not establish that an in-range descriptor is open:
`_read` can still terminate the process for a value whose invalid-parameter
handler rejects it, which is why the caller must keep the descriptor valid.

## Addendum: native pipeline hops stop at a downstream close (2026-12-18)

The native pump's drain-to-end-of-input contract is preserved for standalone
callers and for `rust_pump_stream`, which keeps its integer return. Pipeline
hops now have a separate contract: the private `rust_pump_pipeline_stream`
entry point selects the stopping transfer mode, ends the write phase at the
first non-fatal downstream close, and reports
`(bytes_written, downstream_closed)` to the coordinator. Both the Linux splice
path and the read/write fallback share that transfer mode, and an installed
extension without the private entry point is declined per hop so the Python
pump carries the hop instead.

The transfer stops before the reader is released because the worker's
duplicated descriptor still makes the pipe readable while the worker runs. The
completion callback closes every duplicate and resumes the reader at
settlement; only then does the coordinator run the shared bounded post-close
drain. If that window expires, it closes the asyncio reader transport, so a
still-writing producer meets a broken pipe under the Rust and Python backends
alike. A close already detected while draining the buffered prefix releases the
unactivated descriptor pair and enters the same window without submitting a
worker. The release remains best-effort and a pipeline deadline remains the
bound of last resort for a producer that ignores the broken pipe.

This narrows the earlier ownership rule without relaxing it: no descriptor used
by native I/O is closed by another thread, and the release still occurs only
after the worker's duplicates are gone. The lifecycle decision, proof
obligations, and acceptance evidence are recorded in the
[issue 822 ExecPlan](../execplans/issue-822-pipeline-producer-release-does-not-apply-to-the-rust-stream-backend.md)
and design section 13.6.
