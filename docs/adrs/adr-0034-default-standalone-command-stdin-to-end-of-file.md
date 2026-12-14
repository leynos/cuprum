# Architectural decision record (ADR) 034: Default standalone command stdin to end-of-file

## Status

Accepted on 2026-12-14. A standalone command that supplies neither a stdin
source nor an explicit stdin target hands its child `devnull`, and explicit
`StdioTarget.inherit()` is the only way to give a child the parent's stdin.
This is a deliberate behavioural compatibility change before 0.2.0 is
stabilized.

## Date

2026-12-14.

## Context and problem statement

Cuprum is an automation and orchestration API. From 0.2.0-beta3, a `run()`,
`run_sync()`, `run_bytes()`, `run_bytes_sync()`, `lines()`, `start()`, or
`start_bytes()` call that supplied neither a `stdin=` source nor a
`RunOutputOptions.stdin` target inherited the parent's stdin. That followed
Python's `subprocess` convention, and it was legitimate for callers that
intentionally forward a terminal, a redirected file, or a pipe.

It was also the wrong default for the API's purpose. An invocation that
supplies no input should not depend on the parent's stdin, nor compete with the
parent or a concurrent child for that input. When the parent's stdin was a
terminal, a redirected file, or an open pipe whose writer stayed alive, a child
reading to end-of-file waited until its own deadline, or for ever when it had
none. During the BeatCue adoption of 0.2.0-beta3
([leynos/beatcue#157](https://github.com/leynos/beatcue/issues/157)) this was
reported as the single largest source of debugging time for a command-runner
adapter. Command-mocking shims that read stdin to record invocations exposed
the same stall.

The package was inconsistent with itself. The first stage of a pipeline has
always read `DEVNULL`, because later stages read their predecessors, while a
standalone command inherited. `Pipeline.run_bytes()` documented the pipeline as
inheriting, which was never true.

The question is therefore not whether a child can inherit the parent's stdin —
`StdioTarget.inherit()` already expresses that — but what a caller who says
nothing should get.

## Decision drivers

- An invocation that supplies no input must be independent of the parent's
  stdin and of concurrent children.
- Explicit inheritance must remain available and unchanged, because callers
  legitimately forward redirected input.
- The default must not depend on TTY-ness, capture, echo, idle or line
  observation, or the selected spawn backend.
- The child must still be handed a readable stream. Closing descriptor 0 would
  make a child that writes to stdin fail instead of seeing end-of-file.
- No new public API should be needed, and the change must land in a prerelease
  with migration guidance rather than after 0.2.0 is stable.
- Omitted input and explicit inheritance must stay distinguishable in the
  canonical stdin planning layer, so the spawn mapping stays a translation.

## Options considered

1. **Keep inheritance and only document it.** Rejected. The default is the
   cause of the stall, and a documentation-only fix leaves every adopter to
   discover it through a hang.
2. **Close the child's descriptor 0 when no input is supplied.** Rejected. A
   closed descriptor is not an empty stream: a child that writes to stdin fails
   on an invalid descriptor rather than reading a normal end-of-file, and a
   child that reads may get an error rather than zero bytes.
3. **Default to a library-owned pipe that is immediately closed.** Workable,
   but it keeps a pipe, a writer decision, and a descriptor of cuprum's for a
   run that supplies nothing. It also removes the observable distinction
   between "no input" and an explicit `StdioTarget.pipe()`, which the public
   contract keeps separate.
4. **Default to `DEVNULL` and keep explicit inheritance and the explicit pipe
   distinct.** Chosen. A caller who says nothing gets a readable stream that
   reports end-of-file at once; `inherit()` passes the parent's descriptor
   through; `pipe()` keeps its immediately closed library pipe. The three
   remain distinct intentions in the planning layer, so the spawn mapping stays
   a translation.

## Decision outcome

The stdin plan gains a second no-writer variant. `_DefaultStdin` is reached
when no source and no target are supplied and maps the child's stdin to
`DEVNULL`; `_InheritStdin` is reached only through `StdioTarget.inherit()` and
maps it to `None`, passing the parent's descriptor through. Neither names a
pipe in `_ResolvedStdio.pipes` and neither starts a stdin writer, so no writer
task is attached to a stream cuprum does not own. `_PayloadStdin`,
`_StreamStdin`, and `_PipeStdin` keep their contracts, including the explicit
empty pipe's immediately closed pipe.

Every standalone entry point resolves its stdin through the same planning
layer, so the default applies to the asynchronous and synchronous text and byte
routes, line iteration, and both owned handles without per-entry-point
conditions. Detached launch already connects all three streams to `/dev/null`
and does not change. Pipelines keep their first-stage `DEVNULL`; the
`run_bytes()` docstring that claimed otherwise is corrected.

## Consequences

- An application that relied on inheriting the parent's stdin must pass
  `RunOutputOptions(stdin=StdioTarget.inherit())`. The migration guide carries
  a before-and-after pair, and the users' guide documents the contract.
- A command that previously succeeded with inherited input, or that hung, now
  sees end-of-file. A caller whose child reads input it did not supply may see
  a successful exit with unexpectedly empty input, which is why the migration
  guidance asks for an audit of forwarded input rather than only of interactive
  commands.
- `subprocess` conventions no longer apply to Cuprum's standalone default. The
  users' guide states the difference explicitly.
- The internal plan vocabulary has one more variant, and the writer dispatch
  and pipe-ownership set each name the two no-writer plans.
- Command-mocking frameworks that read stdin to record invocations no longer
  observe a Cuprum child's competition for the parent's stream. Whether such a
  shim should read stdin for a command that would not in production is a
  fidelity question for those frameworks, not a Cuprum contract.

## Rejected follow-up options

1. **A compatibility flag, or a deprecation window that keeps inheriting.**
   Rejected. `StdioTarget.inherit()` already expresses the old behaviour, the
   package is pre-1.0, and a second way to say one thing would outlive the
   reason it was added.
2. **A new public stdin-input or redirection feature for pipelines.** Out of
   scope. Pipelines reject explicit stdio targets today, and silently accepting
   or ignoring them would be worse than the current refusal.
3. **Changing detached launch's streams.** Out of scope. Detached launch is
   already fully disconnected, and this decision does not alter it.
