# Architectural decision record (ADR) 039: Isolate structured idle observation

Renumbered from 0038 on 2026-12-17 (duplicate number)

## Status

Proposed for adoption with pull request #877.[^1] The implementation isolates
failures from prompt synchronous observers and adapters. It preserves the
existing heartbeat policy for process-level control flow.

## Date

2026-12-17.

## Context and problem statement

Cuprum's idle heartbeat reports parent-side absence of observed child-stream
output. `RunOutputOptions.idle_after` enables the watchdog. Its built-in
diagnostic writes to the parent-facing stderr sink, while
`RunOutputOptions.on_idle` lets a caller replace that renderer with a
synchronous callback receiving total and idle elapsed seconds.

Some callers need structured events for metrics or tracing. `ExecPhase` and
`MetricsHook` form a closed, fail-propagating execution contract. Adding idle
events to those hooks could make a metrics integration error fail a command.
The heartbeat's observation must leave the child result, process lifetime,
timeout, and cancellation behaviour unchanged.

Issue #424[^2] follows pull request #398.[^3] The review discussion[^4] called
for isolating failures in adapters for issue #359.[^5]

## Decision drivers

- Structured observers must be opt-in and separate from `ExecPhase` and
  `MetricsHook`.
- Observer and adapter failures must not alter command execution.
- Events must describe only observations made by the parent while reading
  monitored streams.
- Metrics labels and event fields must have bounded cardinality and avoid
  process arguments or other unbounded values.
- Cancellation and timeout cleanup must continue to use the existing
  watchdog lifecycle.

## Options considered

- **Add idle events to `ExecPhase` or `MetricsHook`.** Rejected because
  failures in these hooks can propagate to the command caller.
- **Use only `RunOutputOptions.on_idle`.** This remains suitable for a local
  callback, but it does not provide scoped registration or a shared event
  contract for reusable metrics and tracing adapters.
- **Add a dedicated idle-observation channel.** Proposed. It keeps heartbeat
  observation independent and gives adapters one bounded event contract.

## Proposed direction

### Event contract

Each immutable `IdleEvent` describes a single due tick.

| Field           | Meaning                                                             | Bound                                         |
| --------------- | ------------------------------------------------------------------- | --------------------------------------------- |
| `scope`         | `command` or aggregate `pipeline` observation                       | Two fixed values                              |
| `elapsed_total` | Monotonic seconds since this watchdog started                       | Finite non-negative number                    |
| `elapsed_idle`  | Monotonic seconds since the latest non-empty monitored read         | Finite non-negative number                    |
| `exec_id`       | Existing command execution ID when one command owns the observation | Optional UUID, absent for aggregate pipelines |

The event contains no PID, executable, arguments, stream payload, sink name,
exception text, or caller-defined labels. A pipeline observes streams across
multiple child processes, so assigning one stage's execution ID to its
aggregate heartbeat would imply a correlation the observation does not have.

### Registration and delivery

`cuprum.idle_observation` owns `IdleEvent`, the hook type, and
`observe_idle(hook)`. Its token-backed registration is context-local and
detaches in last-in-first-out order. A watchdog snapshots registrations at
launch, then emits one event per due tick before the existing diagnostic or
`on_idle` notification. The event is frozen. One schedule owns both observation
and notification. Observers count the current tick even if notification fails.
An ordinary exception from a synchronous diagnostic write or `on_idle`, or a
non-`None` return from `on_idle`, stops that schedule for the run. There are no
later structured events because no further heartbeats fall due. This keeps the
count aligned with attempted notifications. A bounded delivery worker reports
sink errors separately through `DELIVERY_ERROR`.

Register `cuprum.adapters.idle.IdleMetricsHook` and `IdleTracingHook` through
`observe_idle`. The metrics hook increments `cuprum_idle_heartbeats_total` once
per event, with `scope` as its sole label. The tracing hook adds a
`cuprum.idle` event to a caller-owned span. It records `cuprum.scope`,
`cuprum.elapsed_total`, `cuprum.elapsed_idle`, and `cuprum.exec_id` when the ID
is present. Neither adapter modifies execution metrics or creates a new span.

An `Exception`, an explicitly raised `asyncio.CancelledError`, or a non-`None`
return disables that hook for the rest of the run and causes one sanitized
warning through `cuprum.idle`. A returned native coroutine is closed. Other
registrations and the command continue, even if logging the warning itself
fails. `SystemExit` and `KeyboardInterrupt` retain their normal process-level
behaviour. The channel creates no observer tasks, so normal completion,
timeout, and cancellation use the watchdog's existing cleanup. This design does
not extend `ExecPhase` or `MetricsHook`.

The `idle_observer_disabled` warning carries `cuprum_action`, `cuprum_scope`,
`cuprum_error_type`, and the optional command `cuprum_exec_id`. The error
category uses a fixed set of standard exception names or `InvalidReturn`.
Logging avoids reporting adapter failures back through a failing collector, so
there is no disablement counter.

## Goals and non-goals

A collector or span that rejects an event must leave the child result, other
observers, and diagnostic delivery unchanged. The callback contract requires
prompt completion. Running blocking exporters, supervising arbitrary user code,
and intercepting a request to interrupt or exit the parent process are outside
this contract.

## Known risks and limitations

Observers execute synchronously on the run's event loop. Exception isolation
cannot prevent a slow or blocking observer from delaying stream reads, timeout
handling, or cancellation. Consumers should keep hooks prompt. As with other
context-local registrations, a handle must be detached in the context that
created it and in last-in-first-out order.

## Outstanding decisions

The decision for review is whether to adopt the synchronous observer contract
with the implementation in pull request #877.[^1]

## Architectural rationale

The watchdog samples both durations once and invokes hooks without awaiting
them. This preserves tick order and avoids adding queues, tasks or shutdown
deadlines. An explicit `CancelledError` raised inside a synchronous hook can be
isolated because the hook contains no suspension point for delivery of task
cancellation. Cancellation at the watchdog's own awaits still propagates.
Swallowing `KeyboardInterrupt` or `SystemExit` would prevent the parent from
honouring process-level control flow, contrary to the existing heartbeat
contract.

[^1]: [Pull request #877](https://github.com/leynos/cuprum/pull/877).
[^2]: [Issue #424](https://github.com/leynos/cuprum/issues/424).
[^3]: [Pull request #398](https://github.com/leynos/cuprum/pull/398).
[^4]: [Originating review discussion][discussion].
[^5]: [Issue #359](https://github.com/leynos/cuprum/issues/359).

[discussion]: https://github.com/leynos/cuprum/pull/398#issuecomment-5701644370
