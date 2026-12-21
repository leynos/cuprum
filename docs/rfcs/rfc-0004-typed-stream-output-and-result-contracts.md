# RFC 0004: Typed stream, output and result contracts

## Preamble

- **RFC number:** 0004
- **Status:** Proposed
- **Created:** 2026-12-16
- **Target:** v0.3.0, [#835][issue]
- **Related work:** [design §6.1.5b][design], [roadmap §18][plan] and
  [RFC 0003][flow] ([#818][composition], [design §8.2.2][mixed]).

## 1. Problem

An audio extractor needs every byte of a successful decode. Its error message
may need only the last few lines of stderr, even after timeout. A present tail
cannot certify a complete recording. A pipeline forwarding the same audio must
also finish writing it before its owner declares success.

The [BeatCue adapter][adapter] defaults missing binary output to empty. Its
[consumer][consumer] passes stdout through and decodes diagnostics with
replacement. Give callers separate operations for these different decisions.

### Current state

At Cuprum revision `fd24f4730`, [#820][views] supplies
[inline views](../../cuprum/sh/output_views.py). Presence checks preserve empty
values. [ADR-024][typed] and [ADR-026][narrow] reserve narrowed text results
for complete capture. [Capture policy][policy] and [decoding][decode] explain
three traps.

- Bounded text can skip a cut character. Bytes keep the exact suffix.
- After spill, text loses its inline value and normally its file. Bytes
  incur a whole-file readback. A recorded path can outlive the file.
- A kept file's `read_text()` can translate CRLF. Inline decoding preserves
  it. A new generic parameter cannot undo any of these differences.

[ADR-032][live] also lets settlement truncate live delivery to unblock drains.
That is unsafe for a mandatory downstream consumer.

### Goals and non-goals

Deliver the opt-in command scope, uniform retention, explicit conversion,
nominal host records, typed reductions and joint settlement in v0.3.0. Keep
ordinary commands simple. Exclude graphs, remote execution, implicit shells or
serialization and new containment. Publishing this proposal completes design
work only. Every runtime task remains open.

## 2. Shared type model

Use concrete invariant recipes in `cuprum.flow`. [RFC 0003][flow] owns legal
ordering and scheduling. This table defines what crosses each port.

| Recipe or value   | Meaning                                                   |
| ----------------- | --------------------------------------------------------- |
| `Source[E]`       | Produces elements E on demand without input.              |
| `Filter[I, O]`    | Consumes I and yields zero or more O in order.            |
| `Sink[I]`         | Accepts each I asynchronously and closes to `Flow[None]`. |
| `Collector[I, R]` | Consumes one iterator to EOF and closes to `Flow[R]`.     |
| `Output[A]`       | Borrows a retained aggregate with an optional inline A.   |
| `Settlement[R]`   | Reports all stages and a tagged terminal result.          |

Use `Filter[T, T]` for identity of types. A one-argument spelling would need a
second convention for omitted output types and buys no new joins.
`source(out, open_stream)` creates a fresh async iterator per run.
`transform(inp, out, apply)` maps async iterators. Joining either filter or
command to a source retains a source of the new element type.
`sink(inp, accept)` awaits each callback. `collect(inp, reduce)` takes an async
function from `AsyncIterator[I]` to R. Only closed flows run. A count is
neither a retained collection nor an exit status. Accumulators belong inside
the per-run function.

Check exact concrete class tokens at joins before effects and check each yield
before forwarding, raising `TypeError` on mismatch (a stage failure during
execution). Reject unions, parameterized containers, implicit iterables, a
second source or a stage after a sink. Check the awaitable and plain sink's
None result. R derives from the callback annotation, with no runtime schema
inference. Callers validate record fields and untyped return values. Accept
immutable nominal records by reference. A record collector may assemble a tuple
under caller-owned limits or serialize to a file. There is no automatic object
capture.

## 3. Representation and framing

A process port carries bytes. A read may split or coalesce writes. Use distinct
nominal `TextChunk(text: str)` for arbitrary decoded pieces and `str` for line
payloads. No implicit join turns chunks into lines. Use
`flow.decode(encoding=..., errors=...)` from bytes to TextChunk and
`flow.encode(...)` in reverse. Preserve every newline. Use explicit `transform`
parsers and serializers for records. For example, parse one validated line per
record, serialize its fields to one validated line, then encode. Reject excess
fields, embedded delimiters and oversize records before emission. Never call
`str(record)` implicitly.

### Conversion invariant

- Default to UTF-8 strict in new projections. Permit explicit replacement
  for diagnostics. Validate options before effects. Use one
  [incremental codec][codec] per live conversion, direction and run. Give each
  retained text projection and replay cursor its own decoder, even when reading
  the same stream concurrently. Carry pending bytes and shift state across
  chunks. At true end of file (EOF), call with empty input and `final=True`
  exactly once. Deliver any trailer before closing. A split character waits. An
  incomplete final character fails strict decoding or emits replacement. On
  abandonment record pending input as incomplete and never manufacture a normal
  trailer.
- Support UTF-8 (a leading mark is data), UTF-8-SIG (consume or emit
  one initial mark), UTF-16 and UTF-32 (require a mark for non-empty input,
  write a little-endian mark), and explicit LE/BE variants (no automatic mark
  removal or insertion). Buffer up to four initial bytes across reads to
  resolve a byte-order mark (BOM). Record the chosen order, mark length and
  absolute retained interval per stream. Empty bytes decode to empty text.
  Defer other stateful codecs on new APIs until shift-state checkpoints and
  their space bounds are proven. Reject them explicitly. Existing command
  codecs remain available.
- For identical complete bytes, codec, error and mark policy, new direct
  text capture, byte projection, concatenated live decode and binary file
  projection must give identical characters or the same first failing absolute
  byte offset. Apply the same rule to legacy inline text only where its
  settings and retained interval coincide. No parity promise covers legacy
  universal newlines, unobserved bytes or reframed lines.
- Keep the first (head) or last (tail) N raw bytes, even inside a code point. A
  projection of partial bytes requires explicit `partial=True`. Decode that
  interval independently using resolved order and original offsets, consuming a
  mark only at origin. Fail strict projection on a broken boundary. Replacement
  may produce extra characters. Reject unavailable order or misaligned
  fixed-width starts instead of guessing. Preserve raw data and policy drops
  separately from projection errors, offsets and replacement counts. Count
  actual error-handler invocations, never literal replacement characters. No
  saved prefix beyond mark metadata, no recovery claim and no promise of legacy
  boundary trimming.

### Lines and budgets

Both line factories accept only strict UTF-8 without BOM handling and LF.
Reject every other profile at construction, before opening a source. Test that
UTF-16LE and UTF-32 fail preflight even for ASCII input. A byte scan would
split U+010A in UTF-16LE. The wider codec set applies only to chunk conversion
and retained text reads.

`decode_lines(encoding="utf-8", errors="strict", newline="lf", max_bytes=N)`
scans across chunks before decoding. Strip one LF, preserve CR and empty lines,
emit a non-empty unterminated tail once at EOF. Reject before buffering payload
byte N+1. The inverse `encode_lines` rejects embedded LF, bounds encoded
payload incrementally and adds one LF even to a former tail. These are the only
line settings in core. Exact consumers stay on bytes. Bound record wire size by
the frame limit, with a separate schema limit on field count. Item credit
bounds references only. Require a caller weight function and finite weight
credit for a claimed application budget, reject non-positive or oversize
weights and label estimates as such. No promise bounds arbitrary Python heap
use or callback allocations.

## 4. Output and storage

`cuprum.output.open_run(cmd, *, stdout, stderr, timeout=None, context=None)`
returns an async context manager. Entering establishes ownership without
spawning. Await the scope's single `run()` inside it. Each stream selects
`full()`, `head(max_bytes=N)`, `tail(max_bytes=N)`,
`spill(threshold=N, max_bytes=M)` or `discard()`. Require explicit policies on
this advanced route. Retain raw bytes once. Text is an explicit projection. Use
the same `Output[bytes]` for process captures in scoped mixed runs. The
ordinary flow defaults to no retained output. Use `open_run(flow, ...)` to opt
in, applying stdout policy to the last process and stderr policy to each
process. Reject process policies for host-only flows.

Expose immutable `inline: A | None`, optional capture facts, stream closure and
a borrowed reader. Record policy, observed byte count, retained range, drops,
EOF, retention status, conversion metadata and any storage error. Report
current access separately. Preserve unknown facts on legacy input.

| Event                    | Inline bytes                  | Access and evidence                          |
| ------------------------ | ----------------------------- | -------------------------------------------- |
| Uncaptured or redirected | None                          | No capture record or read.                   |
| Captured empty at EOF    | Empty bytes                   | Successful record, zero length.              |
| Full or below threshold  | Bytes                         | Replay from memory. Full is unbounded.       |
| Head                     | Exact prefix                  | Drain to EOF and count the discarded suffix. |
| Tail                     | Exact suffix                  | Count dropped prefix even with a value.      |
| Above threshold          | None                          | Replay from owned file only.                 |
| Explicit discard         | None                          | Count observed bytes, mark discarded.        |
| Storage failure          | Verified memory prefix if any | Record failure and last readable extent.     |
| Released or deleted      | No new borrowed access        | Facts survive, access fails.                 |

Require requested retention, observed EOF, zero policy loss, successful
retention and coverage of the entire observed range for complete raw capture.
Stage settlement and exit success are separate. A failed child can have
complete diagnostics. A zero-drop timeout can have partial data. A projection
reports its own loss even when raw capture is complete.

### Reading and releasing

- `read_bytes(max_bytes=B)` and
  `read_text(max_bytes=B, max_chars=C, encoding=..., errors=...)` are blocking.
  Prefix with `a` for asynchronous equivalents. Default to complete capture
  only. Raise `IncompleteOutput` unless partial access was requested,
  `OutputUnavailable` for no storage and `OutputClosed` for expired loans.
  Propagate codec and filesystem exceptions. Text reads return a projection with
  `.text`, replacement count and source range. Read binary even for text.
  Inline bytes can be shared. Whole file reads and text conversion allocate up
  to the requested result plus bounded scratch and assembly copies.
- `iter_bytes(chunk_bytes=B)` and
  `iter_text(chunk_bytes=B, chunk_chars=C, ...)` bound each yield, not total
  consumption. Text yields projection fragments with cumulative loss counters.
  The async forms `aiter_bytes` and `aiter_text` use the same limits. All
  readers accept the same partial option. Require positive chunk sizes and
  non-negative whole limits. Count input bytes and Unicode code points
  independently. Reject known oversize whole reads before allocation, otherwise
  stop at first excess with `OutputLimitExceeded`, never silently return a
  prefix. Bound decoder scratch separately, splitting decoded output before
  yielding.
- Each iteration starts at zero of the retained extent, uses an independent
  non-seekable cursor and consumes no other reader's data. Permit concurrent
  replay, charging each cursor its own buffers and descriptor. Async file
  operations use bounded worker admission, one outstanding operation per
  cursor. Cancellation stops scheduling, joins in-flight work and closes the
  cursor before propagating. Blocking filesystem calls can delay exit.
- On crossing the threshold, keep the inline prefix until the file copy
  succeeds. Cap total file bytes at M (M at least N). On quota, create,
  unrecoverable write or flush failure stop retaining, keep the verified inline
  prefix or last successfully flushed extent, and record any uncertain suffix
  as unavailable. Loop on progressing short writes, fail on zero progress.
  Never grow an unbounded fallback. A read error preserves earlier yields and
  fails that cursor. No implicit retry of effects.
- Scope exit joins cursors, closes handles and deletes owned files by
  default on every path. `await output.detach()` transfers a file once to a
  caller-owned path only after successful flush and with no open cursors.
  Reject busy, inline or failed transfers. On transfer failure retain
  ownership. The caller deletes a transferred file. Invalidate loans on
  transfer or close, keep close idempotent and preserve already returned
  immutable values. Check file identity and recorded extent on reopen. Surface
  deletion, replacement or short reads as errors. No snapshot guarantee covers
  in-place external edits. Cleanup failures raise on otherwise normal scope
  exit and accompany an existing failure as secondary diagnostics.

## 5. Delivery and settlement

### Who drives completion?

One run owner checks join types, routing, codec options and backend eligibility
before invoking application callbacks. Expand command segments and enforce
every active allowlist before resolving any executable. Resolve all commands
before emitting plan events and running before-hooks in stage order, as in
[command preflight](../../cuprum/_pipeline_observation.py). A rejection starts
no child, source, filter or terminal consumer. Resolver and hook effects can
survive rejection. Host code runs with ambient privileges. Register
acquisitions before suspension, adopt in-flight spawns, start downstream first,
attach both drains and only then pull. Reuse
[spawn rollback](../../cuprum/_pipeline_spawn.py), stdin pumps, capture drains
and supervision. One reader owns each pipe. Preserve order within each stream
only.

| Branch                       | Credit and loss                                                                         | Completion                                                                          |
| ---------------------------- | --------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| Mandatory filter or terminal | Reserve before pull, one outstanding item and finite byte credit per edge. No eviction. | Release after acceptance or writer drain. Await EOF and final acknowledgement.      |
| Capture tap                  | Charge its own policy and bounded write buffer. Backpressure for writes.                | On storage error disable the tap and drain on. Fail requested retention separately. |
| Echo or presentation         | Finite queue per sink, drop newest on overflow and count drops.                         | Bound flush, report errors, never cancel the data reader.                           |
| Metrics or callback          | Bounded best effort, coalesce counters and count missed notices.                        | Isolate errors. Authoritative terminal facts live in the report.                    |

Cap reads to available credit and reject oversize producer items. Include
in-flight data, transport watermarks, separate stderr buffers, decoder scratch,
file workers and kernel pipes in resource measurements. A sink that retains
data after acknowledgement owns its cost.

Child exit starts no reader release. Driven by terminal demand, normal
completion drains both pipes independently, closes stdin after final writes,
propagates EOF through codec flush and waits for every mandatory
acknowledgement, process reap and task join. Never invoke a public
`RunningBytesCommand.wait()` or signalling path that releases live queues as a
bridge to mandatory delivery. Use the existing pump upstream of that queue.
Optional observation may truncate while capture continues. Keep direct command
segments and eligible native pumps where the same ownership and failure
semantics are proven. Fall back before spawn for automatic selection and reject
unsupported forced backends.

A returning filter or reducer that did not consume EOF, or a confirmed early
stdin close, wakes blocked writers, abandons the upstream prefix and drains the
downstream suffix under deadline. Record undelivered data even at exit zero. An
unexplained write fault fails the writing stage. On partial start or source,
filter or sink fault, stop acquisition and pulls, mark untouched stages
skipped, wake credit waiters and unwind acquired resources. Never retry a
callback or roll back external effects.

Use one monotonic execution deadline from entry through normal joins. On abort
close inputs, cancel cooperative work and signal owned processes. Keep draining
shutdown trailers to capture or discard without claiming delivery. Escalate,
reap and join under one finite teardown allowance including grace and inherited
descriptors. Repeated cancellation rejoins one shielded cleanup task without
resetting the budget. Record overdue cleanup and retain ownership until joined.
Blocking or cancellation-hostile Python and unreapable processes prevent a hard
return bound. Reject known blocking callbacks and use supervised processes for
interruptible work.

### Outcome algebra

Expose `flow.Settlement[R]` with ordered `stages`, `final` (last planned
position), `failure_index`, secondary errors, `ok` and
`terminal: Value[R] | Unavailable`. Standalone scoped commands return
`Settlement[None]` with one process. Index each flattened stage from zero.

- `ProcessOutcome` carries real command identity, optional PID, actual
  reap status when known, per-stream outputs and a disposition including
  `Exited(code)`. `HostOutcome` carries role and disposition including
  `Completed`. Never manufacture process fields or measurements for host work.
  Both admit `Failed(cause)`, `TimedOut`, `Cancelled`, `EarlyClosed`,
  `Abandoned` and `Skipped`. Preserve the original exception, edge reason and
  eventual exit independently.
- Extend [completion selection](../../cuprum/_pipeline_wait_state.py).
  Latch the first independent failure in observed completion order, including
  non-zero exit or unexpected self-cancellation. Break a ready batch by lowest
  index. Attribute pump errors to the writer. Keep later teardown signals
  secondary. Early closure alone means incomplete delivery. Retention faults do
  not abort delivery. If no execution failure wins, report the first failed
  requested capture by stage then stdout before stderr. A run-wide deadline may
  have no failing index.
- Require successful stages, all mandatory delivery, successful requested
  retention within policy and completed cleanup for `ok`. Policy tails and
  observation loss are allowed. Publish `Value(None)` for a successful sink or
  standalone command, `Value(result)` for a successful collector, and
  `Unavailable(reason)` otherwise, even after an early computed value. File
  loans remain valid until scope exit, whose disposal errors are separate from
  execution cleanup.
- Preflight errors raise directly. After preflight ordinary failures return
  reports. Expiry raises `RunTimeout` (a `TimeoutError`) with `.report`
  available inside the scope. Caller cancellation takes precedence and re-raises
  `CancelledError` after cleanup. Preserve the initiating cause. Emit actual
  process exit on reap, one settled event per started child after stream
  disposition and one terminal record per planned position after preflight,
  including skipped stages. Preserve spawn errors and process hooks. Label
  metrics by role and disposition only.

## 6. Compatibility and migration

| Existing surface                                                        | v0.3.0 route                                                                                                                      |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `SafeCmd`, `Pipeline`, command pipe operator                            | Keep direct execution. Opt into `flow.start` or `flow.command` explicitly.                                                        |
| `run()`, `run_sync()`, `run_bytes()`, `run_bytes_sync()`                | Preserve overloads, exceptions and defaults. Use async scoped execution for new retention.                                        |
| `CommandResult`, `CapturedResult`, `BytesCommandResult`                 | Keep class identity, fields, constructor signatures, equality, pattern matching, reflection and narrowing.                        |
| `PipelineResult`, `BytesPipelineResult`                                 | Keep stages, failure selection and final command access. Mixed final may be a host sink.                                          |
| `StreamOutput`, `OutputStreams`, `.streams`, `stream_outputs`           | Keep cheap inline loans and explicit defaults. Adapt through `output.from_view(view)` with unknown completion and no path access. |
| `TimeoutExpired`, `project_partial_outputs`, `TextDecoding`             | Preserve mixed partial fields and re-raise. Use scoped timeout reports for new runs.                                              |
| `FullCapture`, `BoundedCapture`, `FileBackedCapture`                    | Keep legacy trimming, deletion, keep-file and byte readback costs. Select full, tail or spill explicitly in the new scope.        |
| `HeadBoundedCapture`                                                    | Keep legacy prefix capture and text boundary trimming. Use `head(max_bytes=N)` for the raw prefix, never tail.                    |
| `start()`, `RunningCommand`, `lines()`                                  | Keep owned text control and line observation. Use explicit framing for mandatory data.                                            |
| `start_bytes()`, `RunningBytesCommand`, `ByteStreamReader`, `ByteChunk` | Keep single-consumer non-replayable observation and handle ownership. Adapt chunks only through the owning drain.                 |
| `StdinStream`, `StdioTarget`, echo sinks                                | Keep descriptor routing, streaming input and presentation. Reject conflicts with mandatory ports before spawn.                    |

Preserve all [ADR-032][live] closures. `EOF` ends one stream, `READER_CLOSED`
releases just that reader, `TRUNCATED_BY_SETTLEMENT` records live loss and
`FAILED` retains the fault. Cancelling one wait await leaves shielded
settlement running. Stopping or cancelling the owner drives cleanup. No closure
by itself proves process exit.

Keep automatic byte readback confined to legacy entry points. A new
compatibility switch would duplicate their behaviour and hide a potentially
unbounded allocation. Publish migration examples with each increment. No
deprecation in v0.3.0. Require adoption evidence, a separate decision record,
release notice and a documented transition window before removal.

## 7. Public contract examples

### Current commands

Run these blocks in order with the interpreter permitted. This fixed output
allows strict parsing through the byte view without depending on locale. A
timeout retains its identity even when diagnostics use a fallback.

```python
import sys
from typing import assert_type
from cuprum import Program, ProgramCatalogue, TimeoutExpired, sh
from cuprum.sh.partial_output_views import project_partial_outputs

catalogue = ProgramCatalogue.from_programs(sys.executable, name="demo")
python = sh.make(Program(sys.executable), catalogue=catalogue)
emit = python("-c", "print(42)")
copy = python("-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())")
pair = (emit | copy).run_sync()
assert pair.ok and pair.final.stdout == "42\n"
raw = emit.run_bytes_sync()
assert raw.ok
number = raw.streams.stdout.as_text(errors="strict").require_value()
assert int(assert_type(number, str)) == 42
```

The binary consumer takes exact stdout and projects only stderr.

```python
binary = python("-c", "import sys; sys.stdout.buffer.write(bytes([255]))")
try:
    result = binary.run_bytes_sync(timeout=5)
except TimeoutExpired as exc:
    partial = project_partial_outputs(stdout=exc.stdout, stderr=exc.stderr)
    print(partial.stderr.value_or("no diagnostic"), file=sys.stderr)
    raise
diagnostic = result.streams.stderr.as_text(errors="replace").value_or("")
if not result.ok:
    raise RuntimeError(diagnostic)
payload = result.streams.stdout.require_value()
assert assert_type(payload, bytes) == b"\xff"
```

### Proposed scopes and joins

The remaining blocks extend the same module. Type-check against proposed
signatures until the implementation issues replace them with public imports.
The small threshold forces this fixture to spill.

```python
from cuprum import output


async def retained() -> None:
    async with output.open_run(
        emit,
        stdout=output.spill(threshold=1, max_bytes=1024),
        stderr=output.tail(max_bytes=256),
    ) as run:
        report = await run.run()
        stage = report.final
        assert isinstance(stage, output.ProcessOutcome)
        if not report.ok:
            tail = await stage.stderr.aread_text(
                max_bytes=256, max_chars=256, errors="replace", partial=True
            )
            raise RuntimeError(tail.text)
        data = await stage.stdout.aread_bytes(max_bytes=1024)
        parts = [p async for p in stage.stdout.aiter_bytes(chunk_bytes=2)]
        assert b"".join(parts) == data == b"42\n"
```

The same line parser feeds a typed reduction after a process, between processes
and without a child. The serializer explicitly selects one field.

```python
from collections.abc import AsyncIterator
from typing import NamedTuple
from cuprum import flow


class Record(NamedTuple):
    number: int


class Summary(NamedTuple):
    total: int


async def chunks() -> AsyncIterator[bytes]:
    yield b"42\n"


async def parse(items: AsyncIterator[str]) -> AsyncIterator[Record]:
    async for line in items:
        yield Record(int(line))


async def serialize(items: AsyncIterator[Record]) -> AsyncIterator[str]:
    async for record in items:
        yield format(record.number, "d")


async def summarize(items: AsyncIterator[Record]) -> Summary:
    total = 0
    async for record in items:
        total += record.number
    return Summary(total)


async def examples() -> None:
    source = flow.source(bytes, chunks)
    lines = flow.decode_lines(
        encoding="utf-8", errors="strict", newline="lf", max_bytes=64
    )
    encode = flow.encode_lines(
        encoding="utf-8", errors="strict", newline="lf", max_bytes=64
    )
    records = flow.transform(str, Record, parse)
    fields = flow.transform(Record, str, serialize)
    end = flow.collect(Record, summarize)
    via = source | flow.command(copy) | lines | records | end
    middle = flow.start(emit) | lines | records | fields | encode
    again = middle | flow.command(copy) | lines | records | end
    local = source | lines | records | end
    for job in (via, again, local):
        settled = await job.run()
        assert_type(settled, flow.Settlement[Summary])
        assert settled.ok and settled.terminal == flow.Value(Summary(42))
```

Check these negative fixtures separately inside `examples`. Require a
diagnostic at each marked operation and equivalent rejection through untyped
calls before any child or callback starts.

```python
source | records  # bytes into a line parser
source | lines | records | flow.command(copy)  # missing serializer
local | lines  # terminal already attached
(source | lines).run()  # missing terminal
```

## 8. Responsibilities and verification

| Owner                                | Decision or delivery                                                | Dependency                                                                |
| ------------------------------------ | ------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| [#820][views]                        | Inline loans and partial projection                                 | Already independent of mixed execution.                                   |
| [#857][slice]                        | Command slice and shared facts                                      | Joint review of byte credit, tags and closure before §17.1.1.             |
| [#858][files] and [#859][conversion] | Storage and conversion respectively                                 | After the slice, proceed independently. Agree framing before §17.1.3.     |
| [#818][composition]                  | [§17][other-plan] owns joins, process scheduling and line factories | Byte slice then settlement then typed joins.                              |
| [#860][records]                      | Record adapters and typed reduction                                 | After §17.1.3.                                                            |
| [#861][joint]                        | Joint acceptance and tap integration                                | After conversion and reduction. Feed §17.1.4 independently of file tests. |

Consult [#809](https://github.com/leynos/cuprum/issues/809) only for a
synchronous pollable owner and
[#810](https://github.com/leynos/cuprum/issues/810) only for new containment.
Neither is required here.

The [byte slice][byte-slice] needs agreement with #857. The
[mixed owner][owner] needs that slice and the outcome types from #857.
[Typed joins][joins] then consume the conversion kernel from #859.
[Release qualification][qualify] reuses the joint delivery fixtures.

### Joint acceptance scenarios

1. Turn §7 and RFC 0003's plain sink into public tests. Run positive and
   isolated negative ty fixtures. Generate invalid joins and wrong yields. Make
   a resolver or hook record an effect and then fail. Verify the effect
   survives but no child or stage starts. Check zero-count and None success,
   failed reduction, premature return and a late non-zero exit invalidating an
   already computed summary.
2. With real children under an external watchdog, gate the final sink
   acknowledgement, saturate credit and start completion. Observe pulls stop,
   stderr progress and no success after child exit until release. Compare
   delivered bytes exactly, including trailers, with a shorter capture and
   dropped echo. Force the legacy queue release as a negative control. Repeat
   with stdout EOF before exit and stderr EOF first.
3. Inject partial spawn, broken writer, failed tap, failing filter,
   timeout and repeated cancellation at barriers. Assert precedence, distinct
   closures and terminal event counts. Compare surviving tasks, descriptors,
   children, files and worker ownership to the fixture baseline.
4. Distinguish head and tail with different first and last bytes, including
   cuts inside characters. Parameterize storage transitions, external deletion,
   overflow, replay, transfer and concurrent cancellation. Generate every split
   of short BOM, CRLF, surrogate, malformed and incomplete fixtures, then
   randomize longer chunkings and truncation offsets. Compare with independent
   whole-buffer decode. Test N and N+1 limits and literal replacement
   characters. Repeat eligible paths with Python and native backends.
5. Freeze legacy signatures, overload assignments, dataclass fields,
   equality, type selection, timeouts and spill behaviour. Move runnable
   examples into the [documentation harness][examples] with each increment.

### Measurement and release gate

Before changing execution, record paired baselines on a fixed host with pinned
interpreter, backend, child, input and warm-up. Compare unchanged command calls
and direct command pairs against the previous release. For mixed work compare a
hand-wired equivalent pump and the private byte slice. Alternate run order over
repeated cold and warm trials. Include tiny commands, large audio with
diagnostic bursts, spill crossings and a gated slow sink. Verify equal data
first. Separate startup, first item, steady bytes or records per second, final
acknowledgement and teardown. Report median and tail latency, dispersion, peak
resident memory, traced allocations, instrumented copied bytes, queue
high-water marks and file I/O. Measure instrumentation overhead separately. Set
tolerances from baseline variability and adopter budgets before candidate
comparison. Block promotion on unexplained regression, exceeded credit or
parity loss.

## 9. Alternatives and open decisions

A generic result superclass would couple constructors, reflection and ownership
across existing families. A structural read protocol alone cannot validate
ports or establish file lifetime. Prefer concrete recipes and additive borrowed
views, sharing only the read contract. Tagged outcomes avoid sentinel exits and
distinguish a successful None from absence. Defer arbitrary object storage and
general tee until sizing, replay and slow-branch ownership have evidence. Defer
synchronous mixed execution until safe interruption is demonstrated.

Review the names, supported nominal class set, measured default credits, worker
limits and teardown allowance at the gates in [§18][plan]. Record accepted
substantive decisions in new architectural decision records (ADRs), explicitly
superseding any altered guarantee. Preserve historical ADRs. Recheck
implementation evidence before each slice.

## 10. Recommendation

Adopt the command slice first. Require the stalled-sink experiment and the
shared conversion fixtures before promoting the integrated API.

[issue]: https://github.com/leynos/cuprum/issues/835
[design]: ../cuprum-design.md#615b-typed-output-and-settlement-proposed
[plan]: ../roadmap.md#18-typed-output-and-settlement
[flow]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/rfcs/rfc-0003-heterogeneous-typed-pipelines.md
[composition]: https://github.com/leynos/cuprum/issues/818
[mixed]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/cuprum-design.md#822-heterogeneous-typed-pipelines-proposed
[other-plan]: https://github.com/leynos/cuprum/blob/419fa8050b59d9b49bfbf3f858effb3b1612cb63/docs/roadmap.md#17-heterogeneous-typed-pipelines
[adapter]: https://github.com/leynos/beatcue/blob/06ceb6ceb40ae2fbf6121c24a4b03efb19977084/beatcue/adapters/outbound/commands_cuprum.py
[consumer]: https://github.com/leynos/beatcue/blob/06ceb6ceb40ae2fbf6121c24a4b03efb19977084/beatcue/adapters/outbound/media_ffmpeg_audio.py
[views]: https://github.com/leynos/cuprum/issues/820
[typed]: ../adrs/adr-0024-captured-command-output-types.md
[narrow]: ../adrs/adr-0026-narrowed-results-only-for-complete-text-capture.md
[policy]: ../../cuprum/capture_policy.py
[decode]: ../../cuprum/_capture_decode.py
[live]: ../adrs/adr-0032-owned-live-byte-streams.md
[codec]: https://docs.python.org/3.12/library/codecs.html#incrementaldecoder-objects
[slice]: https://github.com/leynos/cuprum/issues/857
[files]: https://github.com/leynos/cuprum/issues/858
[conversion]: https://github.com/leynos/cuprum/issues/859
[records]: https://github.com/leynos/cuprum/issues/860
[joint]: https://github.com/leynos/cuprum/issues/861
[examples]: ../../tests/behaviour/test_documentation_examples_behaviour.py
[byte-slice]: https://github.com/leynos/cuprum/issues/862
[owner]: https://github.com/leynos/cuprum/issues/863
[joins]: https://github.com/leynos/cuprum/issues/864
[qualify]: https://github.com/leynos/cuprum/issues/865
