# Architectural decision record (ADR) 032: Expose bounded live byte streams through an owned handle

Renumbered from 0030 on 2026-11-28 (duplicate number), and from 0031 on
2026-12-03 after the base added ADR-0031 for default nextest scheduling.

## Status

Accepted on 2026-11-27. Cuprum adds `SafeCmd.start_bytes()`, returning a
`RunningBytesCommand` whose `stdout` and `stderr` are independent
`ByteStreamReader`s over a lossless, byte-bounded per-stream queue, while the
handle retains the existing owned lifecycle and settles to a
`BytesCommandResult`.

Amended 2026-12-16: the handle gains `drain()`, a concurrent drain of both
readers with exclusive ownership and explicit failure handling. See the
2026-12-16 amendments below.

## Date

2026-11-27.

## Context and problem statement

Cuprum exposes three ways to observe a child's output. `run()` waits for the
child and returns decoded text. `lines()` yields decoded text lines while the
child runs. `run_bytes()` waits for the child and returns its bytes untouched.
An owned `RunningCommand` keeps a child alive and lets a caller stop it, but
its output is available only after settlement.

A consumer that implements a scripted process fake needs something none of
those provides: the bytes a *running* child produces, before the child exits,
without decoding them into lines, while retaining owned control over the child,
its stdin, and its cleanup. Such a consumer must observe a byte prefix before
releasing a barrier, write stdin before closing it, observe stdout reaching
end-of-file while stderr and the child remain live, and cancel while a writer
is blocked. A child can emit invalid UTF-8, split a multibyte character, omit a
newline, or truncate a protocol record, so line observation is not equivalent.
Completed byte capture does not help either: it is not a live interface.

The question is where live byte delivery belongs. Reading the underlying
`asyncio.StreamReader` directly from the consumer would put a second reader on
a pipe the capture pump is already draining, so the two would split the stream
unpredictably and capture would stop reflecting the child's output. A new
public raw-subprocess implementation would duplicate the allowlist, argv,
environment, process-group, cancellation, and reaping rules the library already
owns.

## Decision drivers

- One owner for the process, stdin writer, the two drains, the supervisor, and
  settlement. No second reader may race the capture pump.
- Delivery is lossless while a reader is live: a producer waits for capacity
  rather than dropping a byte.
- Per-stream order is guaranteed; a total cross-stream order is not, and the
  child's write boundaries are not promised to equal the parent's read
  boundaries.
- Each stream reaches end-of-file independently of the other stream and of the
  process's exit.
- Settlement, timeout, a drain failure, and a cancellation that reaches the
  owning context settle owned readers and writers and reap the child.
  Cancelling one `wait()` caller is narrower: it cancels only that await, the
  shielded settlement continues, and the child may still be running. Closing
  one reader is narrower still: it releases only that reader and does not stop
  the child, the other stream, or capture.
- The live queue has an explicit byte bound, and any loss is reported with a
  terminal status rather than silently shortening the stream.
- Existing text capture, echo, line observation, and byte-result contracts are
  unchanged.
- The Python implementation is the reference; no new native code or
  dependency is introduced.

## Options considered

1. **Return raw `asyncio.StreamReader`s from the handle.** Rejected. Two
   readers would race the capture pump, splitting the stream and hiding bytes
   from capture. It would also expose an asyncio transport as public API, which
   is a platform and implementation detail rather than a Cuprum contract.

2. **Add an `iter_bytes()` async generator to `RunningCommand`.** Rejected as
   the primary interface. An async generator can own one stream's iteration but
   cannot express two independent streams, stdin control, settlement, or
   cancellation without becoming a handle. It also makes the text handle's
   result type conditional.

3. **Extend `RunningCommand` with optional byte readers.** Rejected. Every
   existing annotation and the `start()` return contract would widen to a
   union, and a text caller could receive a handle whose output mode depends on
   a flag rather than on the entry point it called.

4. **Add `SafeCmd.start_bytes()` returning a separately typed
   `RunningBytesCommand`.** Chosen. The entry point makes the output mode and
   the ownership transfer visible at the call site, keeps every text annotation
   unchanged, and gives the byte mode its own result and reader surface.

5. **Read the pipes through a second library-owned pump.** Rejected. It would
   be a parallel raw-subprocess implementation: a second place where capture,
   echo, line observation, and drain cancellation must agree.

## Decision outcome

`SafeCmd.start_bytes()` mirrors `SafeCmd.start()`: it enforces the allowlist,
defaults the execution context, resolves the default wait deadline, accepts a
`StdinSource`, rejects `on_line` and non-pipe output targets before a child
exists, defaults capture on, honours an explicit opt-out, and marks the run
byte-exact. It returns a `RunningBytesCommand`, which owns the same process
record, settlement task, stop lock, control operations, and `async with`
teardown as `RunningCommand`. Its `wait()` and `result` are typed to
`BytesCommandResult`.

The live surface is two `ByteStreamReader` objects, `handle.stdout` and
`handle.stderr`. A reader is an async iterator of `ByteChunk`, which carries
the stream name, the bytes, and a per-stream sequence number. A reader also
exposes `wait_eof()`, an `at_eof` predicate, a `closure` property, a
`capacity_waiting` predicate, and `aclose()`. `capacity_waiting` is diagnostic:
it is true only while a `put` is parked with no space, which is stronger than
observing a full queue because a read may end exactly at the bound. It clears
when space is freed, not when the notified `put` resumes. `StreamClosure` has
four members:

- `EOF`: the drain observed the stream's end, finalized its capture
  successfully, and every byte reached the queue or was queued before the
  reader was released.
- `READER_CLOSED`: the consumer closed the reader; queued items are discarded
  and later live bytes are dropped from the reader while capture continues.
- `TRUNCATED_BY_SETTLEMENT`: settlement began before the reader reached a
  clean end, so later live bytes may exist only in the capture.
- `FAILED`: the drain or the supervisor failed; iteration and `wait_eof()` raise
  a chained `LiveStreamError`. A failure outranks pending items and is
  published by the drain task's own completion so a reader is never left
  waiting for settlement to notice it. A live failure also requests an
  immediate serialized stop, so a held handle does not leave its child blocked
  on a pipe nobody drains.

Normal terminal statuses drain queued items before iteration ends. `FAILED`
takes precedence over pending items: a consumer must see the failure rather
than a silently shortened stream. The first terminal state published is final:
a failure that arrives after another state was published is retained for the
run's settlement without rewriting the reader's closure or releasing bytes it
is still owed.

Early closure is platform-limited. Windows' asyncio named-pipe transport did
not report, in the probe, a pipe closed by a still-running child as
end-of-stream, so the early-close scenario is POSIX-only. The stream ends when
the last process holding the pipe exits, and a descendant that retains it can
delay that past the direct child's exit. The probe saw a live child closing its
own stdout without an end-of-stream but did not separately establish that no
other handle remained open, so the statement is scoped to the observed case.
The restriction is documented in the users' guide rather than hidden.

Delivery is a per-stream queue with a byte bound. The queue accounts for actual
byte lengths, splits an oversized chunk into ordered pieces, and blocks a `put`
until capacity is available. The drain feeds it from the existing single
`on_chunk` slot, after capture and echo and before the line feeder, so capture,
echo, live bytes, and line observation see every chunk in one order. The read
size used by a byte run is capped at
`min(configured_read_size, max_buffered_bytes)` so a normal read fits the
queue's reservation without splitting.

EOF is signalled out of band by a new synchronous `on_eof` hook on the drain,
called only when the drain observes the empty read and before its own
finalization. It is not called for cancellation, failure, or a preserving
line-stream finalization. The hook only notes the end: the reader's terminal
state is published when the drain task completes successfully, so a
finalization failure publishes `FAILED` rather than leaving a reader with an
EOF it observed before the failure.

At settlement the byte owner releases both queues *before* it waits for the
child: blocked `put`s wake and stop waiting, a chunk that still fits is
enqueued, and only the remainder is discarded rather than blocking teardown,
while capture continues under the configured policy. A public stop —
`terminate()`, `kill()`, or the context exit — performs the same release before
it signals the child, so a shutdown trailer written from a signal handler is
not blocked behind a full queue. Capture retains that trailer only when it is
enabled and its policy keeps it — a full capture keeps every byte, a bounded
policy keeps only its tail — and the live reader may truncate. Releasing first
is what keeps a stalled consumer from holding the child open and making the
wait itself deadlock. A reader whose clean EOF arrives during the
reconciliation window publishes `EOF` only if nothing was discarded; a reader
that never reaches EOF publishes `TRUNCATED_BY_SETTLEMENT`. This keeps a normal
child exit honest while ensuring a stalled consumer can never hold settlement
open.

The settlement task is the supervisor. It races the child's exit against the
stdin writer and both stream consumers using the existing rendezvous precedence
(a settled exit, then the writer, then stdout, then stderr). An early consumer
failure stops the child through the existing exit-wait cancellation, is
published as `LiveStreamError` on that reader, and is propagated through
settlement. A producer failure remains a `StdinSourceError`. While the handle
is merely held, a failing drain or producer also requests an immediate
serialized stop; settlement raises the recorded cause even when that stop makes
the child exit before the rendezvous can report it. A child-side stdin close
remains a non-fatal observation. A cancelled `wait()` caller cancels only its
own await: the shielded settlement keeps running, and a later wait, control
operation, or context exit settles the handle. Output transports are released
after byte reconciliation, inside the same shield, so a cancelled teardown
cannot leak a descriptor.

`BoundedDelivery`, the Rust consume path, pipelines, and a public queue type
are out of scope. The queue is an implementation detail, and echo keeps its
existing `BoundedDelivery` policy: the live queue bounds observation, not
presentation.

## Consequences

### Positive

- A caller can consume a running child's bytes incrementally, with owned
  lifecycle control, without touching raw subprocesses or private descriptors.
- Capture, echo, line observation, and live delivery share one drain, so they
  cannot disagree about what the child wrote.
- Losslessness has a clear boundary: no loss while live, explicit
  `TRUNCATED_BY_SETTLEMENT` after settlement.
- Existing text and byte-result contracts are untouched.

### Negative

- A consumer that stops reading applies backpressure to the child. This is the
  price of losslessness while live, and is documented.
- Settlement can discard live-only bytes that did not fit the queue. They
  remain in capture only when it is enabled and its retention policy keeps
  them; the reader status reports the truncation either way.
- A byte run holds up to two queue bounds plus the capture policy's retention,
  so a caller must choose a bound deliberately.

### Limitations

- Per-stream order only. No total cross-stream order is promised, and read
  boundaries are not child write boundaries.
- POSIX process-group containment is bounded: a descendant that leaves the
  group is outside the guarantee, exactly as it is for `OWN_GROUP` elsewhere.
- On Windows, a timed-out supervised test can kill the direct child but cannot
  clean up a descendant that inherited a pipe.
- `aclose()` is cooperative. A producer blocked on a full queue is woken by the
  release, but caller code awaiting the drain is not forcibly stopped.

### Amendment (2026-12-06): observability signals for the live-byte path

The accepted decision left four failure boundaries without an explicit record.
Each is now recorded on an existing structured logging channel, with bounded
fields only and no payload, raw error text, or unbounded label:

- A failed-start reclaim reports through `cuprum.reclaim`
  (`subprocess_reclaim_failed`) with `cuprum_exec_id`, `cuprum_pid`,
  `cuprum_operation` (the failed stage, `terminate` or `transport_close`),
  `cuprum_start_operation` (`start` or `start_bytes`), and `cuprum_error_type`,
  in addition to the note attached to the startup error. Both channels are fed
  from `_ReclaimFailure`, which carries the process, run, stage, error, and the
  optional start operation. The shared `_release_output_transports()` helper
  can also report a `transport_close` failure when another abandoning caller
  releases pipes, including when `_reclaim_failed_start` calls it during handle
  reclaim; that record may carry `cuprum_start_operation=None` and does not add
  a note to the startup error. Filtering the reclaim log for `start_bytes`
  therefore covers the handle's own two steps but can miss a transport-close
  failure reported by that shared helper.
- A live consumer failure that stops a held child reports through
  `cuprum.stream` (`live_consumer_failed_child_stopped`) with `cuprum_exec_id`,
  `cuprum_stream`, and `cuprum_error_type`.
- Settlement that discarded live bytes reports through `cuprum.stream`
  (`live_stream_truncated_by_settlement`) once per affected stream, with
  `cuprum_exec_id`, `cuprum_stream`, and `cuprum_discarded_bytes`.
- A shielded cleanup that failed after its caller was cancelled is recorded
  through the process-lifecycle module logger (`shielded_cleanup_failed`) with
  `cuprum_error_type`, because the caller's cancellation outranks the failure
  and the failure would otherwise vanish with the task's unread exception.

No metric counter was added for truncation or stop-on-failure. Truncation is
already part of the caller-visible contract as
`StreamClosure.TRUNCATED_BY_SETTLEMENT`, and a consumer failure is raised as
`LiveStreamError`; a counter would duplicate those signals and would need a new
metric event whose labels (stream and outcome) the records already carry. The
decision is revisited if an operator needs aggregate rates rather than per-run
records.

### Amendment (2026-12-16): `READER_CLOSED` does not drain queued items

The `StreamClosure` section above, and the member list before it, described
every "normal terminal status" as draining queued items before iteration ends.
That holds for `EOF` and `TRUNCATED_BY_SETTLEMENT` but not for `READER_CLOSED`.
`ByteStreamReader.aclose()` calls `_ByteQueue.close_reader()`, which clears the
queue's items and byte count before it publishes the closure, and it clears
them even when a terminal state was already published — so a reader closed after
`EOF` keeps `EOF` and yields nothing further. The `READER_CLOSED` member
description, "queued items are discarded", was the accurate statement; the
summary sentence was not.

Nothing in the decision changes: `READER_CLOSED` remains a normal terminal
state, `EOF` and `TRUNCATED_BY_SETTLEMENT` still deliver what they had queued,
and `FAILED` still outranks pending items. The correction is to the public
description, so the `ByteStreamReader` and `StreamClosure` docstrings, the
users' guide, and the design document now name the draining states and the
discarding close separately.
`test_close_after_eof_keeps_the_clean_terminal_state` pins the discarding close
by reaching `EOF` with a queued chunk and asserting the queue is empty
afterwards ([#834](https://github.com/leynos/cuprum/issues/834)).

### Amendment (2026-12-16): a handle-level concurrent drain

The accepted decision left the *choreography* of reading both streams to the
caller, and the users' guide showed a sequential example followed by a warning
to read concurrently. That warning was not enough: an adopter who copied the
example against a child that filled stderr first got a silent hang, which
leynos reported from Ishiban's use of `cuprum==0.2.0b3`. A corrected
`asyncio.gather()` example alone would still leave every adopter to reproduce
the same ownership and failure handling.

`RunningBytesCommand.drain(stdout=..., stderr=...)` is now the supported
spelling. It consumes the two existing readers concurrently and returns a
`StreamClosures` pair carrying each reader's actual terminal closure. Both
consumers are optional asynchronous callables over `ByteChunk`; an omitted one
consumes and discards that stream. The helper reuses the readers, queues,
pumps, capture, and settlement machinery unchanged and adds no dependency.
Per-stream order and the existing byte bound hold; each consumer is awaited
before the next chunk on its stream, so a slow consumer applies its own
backpressure.

Three properties are at least as important as the concurrency itself.

The helper does **not** settle. It does not call `wait()`, close stdin, signal
the child, or release the live queues. Settlement's queue release — the part of
this ADR that makes a stalled consumer unable to hold teardown open — would
otherwise truncate a drain that raced it. The child's exit and the two stream
ends remain three distinct events, and the caller still obtains the
`BytesCommandResult` from `wait()` afterwards.

Ownership is exclusive. A reader carries a claim that is `FREE` between reads,
`MANUAL` while a manual `__anext__` awaits the queue, and `DRAIN` for a whole
helper call. Acquiring both readers is all-or-nothing: every reader is checked
before any is mutated, so a refusal on the second leaves the first free. A
conflict raises the new `StreamClaimedError`, because two consumers on one
reader would each receive a plausible-looking half of the child's output. The
claim covers genuine overlap only, so every pre-existing sequential pattern
still works and a manual loop may be followed by a drain. An *idle* manual
iterator cannot be identified as an owner, which the guide states as a
limitation rather than pretending the reader can see it.

Failure handling is explicit rather than delegated to `asyncio.TaskGroup`.
Measured on CPython 3.15.2, a `TaskGroup` whose child raises
`asyncio.CancelledError` does not cancel its siblings and never exits, and
`asyncio.wait(return_when=FIRST_EXCEPTION)` ignores cancelled futures. Either
would leave a sibling parked on a queue. The implementation therefore creates
one task per stream, attaches a done callback that cancels the sibling on an
exception *or* a cancellation, joins both under a shield, and only then
releases the claims. A consumer's own exception propagates unchanged; a
`FAILED` reader propagates as `LiveStreamError`; and a consumer that ends
cancelled while the caller was not cancelled is reported as
`ConsumerCancelledError` naming its stream with the original cancellation
chained, so an enclosing `asyncio.timeout()` cannot mistake it for its own
expiry. The caller's own cancellation still propagates as `CancelledError`.

No timeout parameter was added. `wait(timeout=...)` is wait-relative by
contract, so passing the same relative value to a drain and then to a wait
would not be one total budget. The supported recipe is an outer
`asyncio.timeout()` around the owned context, which the guide publishes; it
requires cooperative consumers. With cooperative consumers, expiry cancels the
whole interaction and the context exit stops and settles the child. A consumer
that suppresses cancellation and keeps waiting leaves the shielded worker join
without a deadline, so the drain cannot return to the context exit and expiry
need not stop or settle the child. This keeps `drain()` clear of the deadline
redesign tracked separately.

The independent readers remain available and first-class, as this ADR required,
with one ownership rule added: overlapping reads of one reader now raise
`StreamClaimedError` instead of splitting the stream. They express interactions
`drain()` cannot: observing a stdout prefix, coordinating a barrier, writing or
closing stdin, and closing an unused reader while the child continues. The
guide explains those cases and shows both a correct `asyncio.gather()` shape
and an interactive example.
