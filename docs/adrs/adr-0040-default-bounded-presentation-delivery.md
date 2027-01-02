# Architectural decision record (ADR) 040: Default bounded presentation delivery

## Status

Accepted on 2026-12-21. Supersedes
[ADR-0025](adr-0025-bounded-output-delivery.md) for the delivery default and
whole sink lifecycle. Its historical rationale for bounded queueing remains
useful. This decision also amends
[ADR-0013](adr-0013-opt-in-github-actions-presentation-sink.md) to retain the
worker permit until deferred annotations settle.

## Date

2026-12-21.

## Context and problem statement

An echoed sink can block inside session opening, framing, write, flush or
close. Calling any of these operations on the run loop prevents that loop from
reading child pipes or observing cancellation and deadlines. A local queue
alone does not bound workers stranded across runs or retain enough ownership to
finalize a late opening safely.

The release change affects observable loss, exception timing and callback
threading. Capture remains a separate contract and must continue even when
presentation is dropped.

## Decision drivers

- Keep arbitrary sink calls off the run loop for bounded delivery, including
  session opening, framing and eventual close.
- Bound retained queue work and interpreter-wide worker count across runs.
- Use one execution deadline through opening and child startup and one
  settlement deadline across drain and close.
- Keep explicit inline delivery available with its immediate errors and caller
  thread affinity.
- Preserve the Python installation and optional Rust backend without a Rust
  runtime dependency.

## Decision outcome

Omitting `RunOutputOptions.delivery` selects
`BoundedDelivery(max_queued_bytes=262144, drain_grace_s=0.05)`. The default
queue value is 256 KiB. Its 50 ms settlement allowance covers drain and session
close together. An explicitly constructed `BoundedDelivery(capacity)` retains
its constructor allowance of 0.25 seconds. Explicit `delivery=None` selects the
existing inline path.

A shared FIFO preserves the run loop's stdout/stderr admission order. Queued
source bytes have a hard byte limit and the waiting data item count cannot
exceed the queue capacity. Each drain with a dynamic binary descriptor can also
queue one zero-byte EOF record to finalize a text fallback. Retained decoded
payloads are checked separately at up to four bytes per text code point, with
room for one generated truncation marker. One in-flight payload is accounted
separately. Python object overhead, thread-stack reservation and caller adapter
retention are outside those byte counts. A thread-safe interpreter-wide pool
permits at most 16 delivery workers. The permit remains charged until actual
thread exit, including after public abandonment. Capacity exhaustion before
required setup raises before a child starts. Optional presentation refused at
admission is reported as `CAPACITY_EXHAUSTED`. There is no inline fallback.

The admitted worker owns session opening, routes and metadata, queued writes,
flushes, and take-once eventual session close. Opening finishes before child
creation and consumes the run's execution clock. An expired or cancelled late
opening cannot attach to another run or cause a child to spawn. Terminal
settlement fixes one absolute expiry shared by drain and close. When it
expires, queued output is discarded and reported. An already entered sink call
may return later; Python does not forcibly cancel it. The original worker
retains ownership and capacity until it can finish the single finalization
path. Callers must keep destinations usable until that operation settles. A
permanently blocked sink may retain a slot indefinitely.

Presentation loss never changes captured output or the child's exit status.
Queue refusal is `DROPPED`, bytes outstanding at abandonment are `UNDELIVERED`,
and a worker write or flush error is `DELIVERY_ERROR`. An opening failure
prevents spawn. A close failure observed within the remaining grace reaches the
owning cleanup path. Late failures cannot amend a returned result. Result
records coalesce by stream and category, while echo observers receive
categorical, payload-free events. Bounded adapter callbacks can run on the
worker thread. Callers with functional echo callbacks for data collection
should use explicit `delivery=None` until they have an appropriate capture
contract. Lading's capped-prefix facade already selects that route.

## Reuse and dependency decision

Reuse the existing queue, relay, sink bracket and daemon worker, extending
their ownership. Use a set of launch records guarded by `threading.Lock` for
shared thread admission and futures for hand-off. A separate
`threading.BoundedSemaphore` duplicated the charge and left an interruption
window between reservation and registration. Set membership now performs both
in one operation. These primitives support atomic refusal and cross-thread
charge ownership without a new framework. Keep reducer logic pure and
synchronization in the worker and pool adapters.

Rejected a byte-budget crate because the existing Python queue owns payload
retention and no native retained-byte kernel changes. Rejected a managed
resource-pool crate because the Python thread lifetime needs a standard-library
cross-thread permit. No hierarchical reservation or Rust deadline kernel is
introduced. Loom and Kani remain unchanged because native ownership boundaries
are not affected. FizzBee and CrossHair check lifecycle and reducer properties,
with real thread tests for correspondence.

## Evidence and consequences

The checked-in delivery benchmark sweeps queue capacity, read chunk, drain
allowance, blocked phase and worker count. On the recorded Linux x86-64 CPython
3.15.2 free-threaded host, five public 1 MiB command trials delivered all bytes
at 256 KiB and 1 MiB. The 64 KiB setting lost bytes in three trials. The 256
KiB queue was the smallest tested capacity with zero observed loss in all five
trials. Full command time for that capacity was at most 31 ms in the sample, so
50 ms is the smallest tested default allowance above that observed successful
completion. It is not a bound on arbitrary sink calls. Sixteen live workers
added about 5.1 MB resident memory, 1.98 GB virtual address space and 2.8 MB
traced Python allocation in this run. Thirty-two workers exceeded the recorded
envelope. These host measurements select finite defaults; they do not predict
every workload or operating system.

A second sweep used `make delivery-bench DELIVERY_BENCH_ARGS='--trials 5'` with
the command trials extended to every grace. At 256 KiB the sink received all
bytes in all 15 trials. At 64 KiB one trial dropped 8 KiB. At 256 KiB the
longest blocked drain measured with 50 ms grace took 50.49 ms rounded up. The
allowance bounds waiting, subject to scheduling and bookkeeping.

Lading at `03efff6` passed the local saturated-prefix check recorded in the
[execution plan][plan]. Retest the packaged prerelease before final release.

The original design is amended because session opening and finalization must
share the same worker owner as writes. The default changes migration behaviour.
Callers that need every echo callback on the initiating thread and immediate
sink exceptions must set `delivery=None`. `#836` receives the final timeout,
cancellation, loss, worker-thread and destination-lifetime guidance after
coordination with `#821`, `#825` and this issue.

[plan]: ../execplans/issue-826-make-presentation-delivery-bounded-by-default-and-harden-its-full-lifecycle-before-v0-2-0.md
