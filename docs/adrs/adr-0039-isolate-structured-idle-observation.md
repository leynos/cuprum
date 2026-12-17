# Architectural decision record (ADR) 039: Isolate structured idle observation

## Status

Proposed. Add an opt-in structured event channel for idle heartbeats, with
observer and adapter failures isolated from command execution.

## Date

2026-12-16.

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

Issue [#424](https://github.com/leynos/cuprum/issues/424) requests a dedicated
channel, adapter behaviour, valid execution correlation, bounded event fields,
and coverage for commands, pipelines, failures, cancellation, and timeout
cleanup. The originating heartbeat is documented in
[PR #398](https://github.com/leynos/cuprum/pull/398), which implements issue
[#359](https://github.com/leynos/cuprum/issues/359).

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

1. **Add idle events to `ExecPhase` or `MetricsHook`.** Rejected because
   failures in these hooks can propagate to the command caller.
2. **Use only `RunOutputOptions.on_idle`.** This remains suitable for a local
   callback, but it does not provide scoped registration or a shared event
   contract for reusable metrics and tracing adapters.
3. **Add a dedicated idle-observation channel.** Proposed. It keeps heartbeat
   observation independent and gives adapters one bounded event contract.

## Proposed event contract

`IdleEvent` is immutable and contains:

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

## Proposed direction

`cuprum.idle_observation` owns `IdleEvent`, the hook type, and
`observe_idle(hook)`. Its token-backed registration is context-local and
detaches in last-in-first-out order. A watchdog snapshots registrations at
launch, then emits one event per due tick before the existing diagnostic or
`on_idle` notification. The event is frozen. The existing diagnostic and
`on_idle` behaviour continues under the heartbeat's current notification policy.

Provide `cuprum.adapters.idle.IdleMetricsHook` and `IdleTracingHook`. The
metrics hook increments `cuprum_idle_heartbeats_total` once per event, with
`scope` as its sole label. The tracing hook adds a `cuprum.idle` event to a
caller-owned span. It records `cuprum.scope`, `cuprum.elapsed_total`,
`cuprum.elapsed_idle`, and `cuprum.exec_id` when the ID is present. Neither
adapter modifies execution metrics or creates a new span.

An `Exception`, an explicitly raised `asyncio.CancelledError`, or a non-`None`
return disables that hook for the rest of the run and causes one sanitized
warning through `cuprum.idle`. A returned native coroutine is closed. Other
registrations and the command continue, even if logging the warning itself
fails. `SystemExit` and `KeyboardInterrupt` retain their normal process-level
behaviour. The channel creates no observer tasks, so normal completion,
timeout, and cancellation use the watchdog's existing cleanup. This design does
not extend `ExecPhase` or `MetricsHook`.

Tests should cover registration and event fields, single commands and
pipelines, observer and adapter failures, metrics and tracing output,
cancellation, and timeout cleanup. The user guide should explain how
`observe_idle` relates to `idle_after` and `on_idle`.

## Known risks and limitations

Observers execute synchronously on the run's event loop. Exception isolation
cannot prevent a slow or blocking observer from delaying stream reads, timeout
handling, or cancellation. Consumers should keep hooks prompt. As with other
context-local registrations, a handle must be detached in the context that
created it and in last-in-first-out order.

## Outstanding decisions

- Accept or revise the event contract and failure policy before treating the
  design as approved.

## References

- [Issue #424](https://github.com/leynos/cuprum/issues/424)
- [Originating PR #398](https://github.com/leynos/cuprum/pull/398)
- [Originating review discussion](https://github.com/leynos/cuprum/pull/398#issuecomment-5701644370)
