# Presentation ownership model

Run `make delivery-model` and `make delivery-model-negative` with the FizzBee
0.5.4 Linux x86 distribution. Set `FIZZ` to its executable if it is outside
`~/.cache/fizzbee/fizzbee-v0.5.4-linux_x86/`. The workflow pins the archive
SHA-256. The runner requires an explicit success verdict and fails after 300
seconds. A timeout is incomplete evidence.

## Scope and correspondence

The model uses two projections to keep the exhaustive graph tractable. The
admission projection has three independent, recyclable runs sharing two
permits. The lifecycle projection follows one representative worker with two
streams, two queued source-byte units, one active payload and saturating
per-stream counters capped at three. Each payload has unit source and retained
size. Python reducer contracts check the independent retained-size limit and
small integer balances. CrossHair 0.0.110 confirmed five production contracts
on CPython 3.15.2 with the tracer enabling the global interpreter lock. Joint
admission uses a capacity of two, counts and headroom from zero to two.
Transfer covers zero to two source bytes and one to four retained bytes.
Reclamation checks both exit flags and a repeated observation. Clock checks
cover starts zero and one, elapsed time zero to three, delay zero to two and a
grace of two. Counter checks use zero to two units of remaining headroom and
increments zero to three. These bounds exclude floating-point rounding and
wall-clock scheduling. The projections share the invariant that each live
worker has its own permit. They do not prove a refinement of the complete
Python program.

| Model action               | Production boundary                                                        |
| -------------------------- | -------------------------------------------------------------------------- |
| Reserve and Start          | `_WorkerPool.start` calls `_reserve` before construction and thread launch |
| FailedStart                | `_Launch.try_undo_registration` confirms refusal before record removal     |
| OpenReturn and Decline     | `_DeliveryStartup.run` publishes owned initialization                      |
| AuthorizeSpawn             | Timely session claim and the final pre-spawn budget check                  |
| RetireLateOpening          | Worker retires an unclaimed result without spawning                        |
| BindWrite and BindFlush    | Method lookup on the delivery worker                                       |
| OpenFailure                | Opening error propagated before child creation                             |
| Enqueue                    | `_DeliveryWorker.admit_and_enqueue` atomic queue admission                 |
| EnterWrite                 | `_DeliveryWriter._next_item` and `_admit_operation` before sink entry      |
| WriteReturn and EnterFlush | Writer return and abandonment check                                        |
| Terminal and Tick          | First settlement expiry and advancing monotonic time                       |
| Abandon                    | Caller stops waiting at expiry and discards any pending presentation       |
| EnterClose and CloseReturn | Worker-owned take-once terminal callback                                   |
| ActualExit and Reap        | `_Launch.exited` and `_retire_workers` during the next reservation         |
| Recycle                    | A new generation after confirmed worker exit                               |

Membership in the pool's locked launch set is the admission charge. FailedStart
models confirmed refusal only. An ambiguous launch stays charged like a live
owner until bootstrap and exit are known. The model abstracts interpreter
registration. The one-slot tests in `test_bounded_delivery_bootstrap.py`
interrupt construction, CPython registration and launcher return, then check
refusal or replacement.

The seven public opening-expiry cases in `test_delivery_startup.py` trap actual
spawn attempts through late session close. A separate echo-only test checks the
direct and pipeline boundaries with positive controls. NoLateSpawn rejects
authorization after a terminal decision. Execution time itself is outside this
projection. The injected-clock test in `test_pipeline_deadline_clock.py` checks
that collection receives only the remainder.

Lifecycle phase also records the outstanding sink operation. Opening failure
abstracts both a failed initializer with no returned session and partial
routing setup whose session is retired before error publication. Declined
opening has no session to close. Production tests cover the actual distinction,
initialization errors, routing-property failure and session ownership transfer.

The FIFO stores stream identities, preserving shared stdout/stderr order.
Enqueue remains possible during a blocked write or flush. The instrumentation
records whether entering either operation observed abandonment. In-flight
operations may return later. In Python the final check under the condition
admits one bound operation. Method lookup is itself arbitrary code, so the
worker checks again after it. The descriptor tests pause both write and flush
lookup, abandon the run, then verify neither method is invoked. Scheduling can
intervene between admission and the callback's first Python instruction. The
model does not assert wall-clock ordering of side effects. Closing can begin
only after the entered operation settles and the queue drains or is discarded.
Permits remain charged through opening, data operations and closing.

## Progress and assumptions

Only actions marked `fair` use role-local weak fairness. Neither `Reserve` nor
`Recycle` is fair, so admission and reuse are not guaranteed. The Tick action
is weakly fair and consumes a two-tick allowance once. The sink return actions
have no fairness assumption. A sink can remain in opening, writing, flushing or
closing forever. SettlementProgress requires eventual abandonment of the public
wait or worker exit for every terminal run.

The model's `abandoned` flag records the caller's decision to stop waiting. For
a drained writer with a stalled finalizer, Abandon represents expiry of
`_DeliverySettlement.await_close` or `wait_close`. The queue is empty, the
worker remains charged and no loss follows from that expiry. Production sets
`usage.abandoned` only for outstanding opening or delivery work. A drained
finalizer therefore remains reserved without incrementing the abandoned worker
gauge. That gauge and eventual return of a stalled finalizer are outside the
SettlementProgress claim.

The implementation trace `test_claim_before_startup_returns` holds the worker
after the caller claims an accepted or declined session. Zero-grace settlement
must retain the permit without reporting abandonment. The Open trace in
`test_abandonment_trace` checks the converse while opening is still blocked.
These tests cover the callback handover that the model abstracts.

FinalizationProgress requires leaving opened, written and closed phases, where
only Cuprum actions remain. This is the conditional progress claim after an
arbitrary call returns. It does not require sink recovery.

Recycle requires exit and resets per-generation state. Generation parity
distinguishes successive uses, while old outstanding work prevents recycling.
The admission model separately checks that actual termination precedes credit
release. Three independent progress assertions check that fair reaping
eventually observes each terminated worker. Other runs can still hold credits
throughout. Failed admission is a disabled atomic action, so it leaves other
work unchanged.

Both specifications set the action bound to 200. Cycles include repeated
independent admissions and abandonment. These are bounded state checks, with no
scheduler latency guarantee. Python thread, event-loop, subprocess and
destination implementations remain outside FizzBee. The implementation
correspondence tests complement these assumptions using controlled sinks and
real worker ownership. Native pump ownership and Rust accounting kernels are
unchanged, so Loom and Kani harness changes do not apply to this Python
lifecycle work.

## Observed evidence

On 2026-12-21, the cached FizzBee 0.5.4 distribution completed both Make
targets. Admission explored 387 nodes and 387 unique states. Lifecycle explored
26,168 nodes and 21,240 unique states after adding explicit spawn authorization
and method lookup. The liveness checks passed. The runner retains full logs,
graph data and fault traces under `.cache/delivery-model/`. CI uploads the
checker logs even on failure.

The negative target changes exactly one named fault parameter per model.
Premature permit release violates Conservation. Duplicate session close
violates SingleFinalization. The target requires the relevant invariant failure
text and rejects timeout. FizzBee 0.5.4 can return zero on invariant failure,
so the semantic verdict is checked explicitly.

The retained counterexamples below show the shortest observed failing prefixes.
Generated checker output is excluded from Git.

### Premature credit release

1. Run 0 reserves a permit.
2. Run 0 starts its worker.
3. Run 0 abandons presentation while its worker remains live.
4. The injected fault clears its charge.
5. Conservation fails because live work is uncharged.

### Duplicate finalization

1. Run 0 reserves and starts.
2. Opening returns an owned session and the run authorizes spawn.
3. Terminal settlement begins with an empty queue.
4. The worker enters closing.
5. The injected fault increments finalization twice.
6. SingleFinalization fails.
