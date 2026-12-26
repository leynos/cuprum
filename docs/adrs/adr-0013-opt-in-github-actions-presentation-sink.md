# Architectural decision record (ADR) 013: Opt-in GitHub Actions presentation sink

## Status

Amended by
[ADR-0040 (2026-12-21)](adr-0040-default-bounded-presentation-delivery.md) to
retain worker capacity until deferred annotations settle.

Accepted on 2026-09-07. Cuprum frames a run's parent-facing output in GitHub
Actions workflow-command groups and annotates failures through an opt-in
presentation sink, `cuprum.sinks.GitHubActionsSink`. Amended on 2026-12-01 to
coordinate one stop-commands lease per runner-visible destination, so
overlapping grouped sessions share a group and remain shielded until the last
of them closes.

## Date

2026-09-07.

## Context and problem statement

Cuprum's Continuous Integration (CI) callers run inside GitHub Actions jobs. A
job that executes several Cuprum commands sees their echoed output interleaved
in the step log, with no collapsible grouping per command, and a failed command
surfaces only through the step's exit status — the runner shows no error
annotation pointing at the failing command.

Both gaps can be closed with GitHub Actions workflow commands: `::group::` and
`::endgroup::` bracket a collapsible log section, and `::error::` publishes an
annotation. Emitting those commands is presentation, not execution: capture,
success semantics, and the returned result must stay exactly as they are, and
callers outside GitHub Actions must not pay for framing they never asked for.

Two risks shape the design. First, child output is untrusted: a command that
prints a workflow command would otherwise forge annotations or close groups it
does not own. Second, the run's terminal paths — success, non-zero exit,
timeout, cancellation, and earlier failure — are numerous and partially
asynchronous, so the framing close must survive cancellation and be idempotent.

## Decision drivers

- Keep the feature opt-in per invocation, with no behaviour change by default.
- Title each group with the command's program arguments, as CI callers read
  collapsed groups by their command line.
- Prevent child output from injecting workflow commands into the log.
- Emit exactly one error annotation per failed run, carrying only bounded,
  categorical detail rather than exception text or argument values.
- Preserve capture and the returned result on every path, including timeout and
  cancellation teardown.
- Keep protocol knowledge (workflow-command syntax) inside the adapter, so the
  execution layer stays presentation-agnostic.

## Options considered

### Option A: frame output unconditionally when a `CI` environment variable is set

Detect GitHub Actions through the environment and always emit group framing.

This surprises callers whose child output is itself parsed, doubles the cost of
every echo write, and makes local reproduction of CI behaviour implicit. It
also changes behaviour for every caller the moment the environment variable
appears, with no per-invocation opt-in and no way to reproduce or suppress the
framing deliberately.

### Option B: add `group`/`annotate` flags to `RunOutputOptions`

Teach the execution layer about workflow commands directly.

This spreads Actions-specific formatting across every terminal path of the
runner and pipeline implementations, couples the core to one CI vendor's log
format, and multiplies the places a future presentation change must touch.

### Option C: a presentation-sink protocol with an Actions adapter

Define a narrow adapter protocol in `cuprum.sinks.base`: an `OutputSink` opens
one `OutputSession` per run, the run routes echoed output through the session's
`log` writer, and the execution layer closes the session exactly once per
terminal path with a bounded `SessionOutcome` (a closed outcome set, an
optional exit code, and an optional categorical detail). `GitHubActionsSink`
implements the protocol with workflow commands; the execution layer never sees
them.

This keeps the framing knowledge in one adapter, leaves no-sink runs
byte-for-byte unchanged, and lets other presentation adapters (for example, a
future JUnit reporter) reuse the same protocol.

## Decision outcome / proposed direction

Option C. `cuprum.events` defines the closed `TerminalOutcome` set (`exit_zero`,
`exit_nonzero`, `timeout`, `cancelled`, `error`), and `cuprum.sinks.base`
aliases that same type for session closure; `cuprum.sinks.github_actions`
implements the adapter; `RunOutputOptions.sink` carries the opt-in on both
`SafeCmd` and `Pipeline` entry points.

Framing order per run:

1. `::group::<title>` opens the group before the subprocess starts, titled
   with the program arguments for single commands (the adapter's `title`
   override wins; pipelines default to `pipeline`).
2. A fresh stop-commands bracket — `::stop-commands::<token>` with a
   cryptographically random per-session token — opens immediately after the
   group command, so the runner processes the group command itself and then
   stops interpreting child output as workflow commands for the rest of the run.
3. The run's echoed stdout and stderr flow through the session's `log`
   destination, inside the framing.
4. At teardown the session releases the lease before writing `::endgroup::`,
   so the runner processes the endgroup command itself.
5. A failed outcome emits exactly one `::error::` annotation after the lease
   release. The title is the bounded run label; the message is the categorical
   detail (`timeout`) or the outcome value. Exception text and argv never reach
   it.

The execution layer opens the session before the subprocess starts and
finalizes the run's `_SinkBracket` on every terminal path — success, non-zero
exit, timeout, cancellation, and spawn failure. The bracket is take-once, so
the first close wins and a later guard cannot overwrite an early, precise
outcome. The close runs before the shielded drain of observe-hook tasks: the
drain can aggregate a failing after-hook or observe task into a
`BaseExceptionGroup`, so closing afterwards would record that aggregate instead
of the precise timeout/cancellation outcome, and a drain that raised would skip
the close entirely. The adapter's own `close` idempotency remains a protocol
requirement (`OutputSession.close` in `cuprum.sinks.base`), now the backstop
rather than the primary mechanism. Pipelines map their first failing stage's
exit code onto the outcome; the annotation reports the pipeline, not one stage.

Echoed output reaches the adapter only when a run echoes (`echo=True` or a
pipeline's stage streams); capture is unaffected in every configuration.

### Activation: environment-gated, adapter-local

Per issue #360, `GitHubActionsSink` is inactive by default outside GitHub
Actions. `open_session` reads `GITHUB_ACTIONS` from the parent process
environment on every run — never cached at import or construction time — and
declines activation unless it holds the runner's exact value `true`; any other
value, including `1` or `TRUE`, keeps the sink inactive. An inactive sink
writes nothing: no `::group::`, no stop-commands bracket, no `::endgroup::`,
and no `::error` annotation, so the run keeps its plain destinations and
parent-facing output byte-for-byte.

This gate is adapter-local behaviour, not global auto-configuration: the
execution layer never inspects the environment, and other adapters (or a custom
`OutputSink`) keep whatever activation policy they define. Passing a sink does
not by itself guarantee workflow-command output outside GitHub Actions.
`GitHubActionsSink(force=True)` overrides the check deliberately, for local
reproduction of CI framing and non-standard runners; it is an explicit opt-in,
not an environment-triggered default.

## Goals and non-goals

### Goals

- One opt-in line opts a command or pipeline into Actions framing.
- A sink without an explicit `force` request stays inactive outside GitHub
  Actions, so runs keep their plain parent-facing output there.
- Child output cannot forge workflow commands while a group is open.
- Every terminal path closes the session exactly once, cancellation-safely.
- Failure annotations carry bounded, categorical information only.

### Non-goals

- Changing capture, exit codes, or the returned result types.
- Auto-enabling framing for callers who pass no sink, or adding global
  configuration; the `GITHUB_ACTIONS` gate lives inside the adapter and applies
  only to runs that opt in.
- Supporting other CI vendors' log formats through the same adapter (new
  adapters implement the protocol instead).
- Making annotations available for commands that do not run (plan-only paths).

## Known risks and limitations

- The stop-commands lease suppresses *all* workflow-command interpretation
  inside the group, including output a trusted child intentionally emitted;
  callers who need child-emitted annotations should run without the sink.
- Workflow commands assume the runner parses the destination stream; a caller
  redirecting `destination` to a non-Actions stream gets literal command text.
- Concurrent runs sharing one presentation destination are **not** protected by
  the lease. The runner holds one stop-commands state per stream, so it tracks
  only the most recent lease: a second session opened while the first is still
  active writes its `::stop-commands::` line into a destination the first lease
  is already suppressing, and that line is therefore never acted on. When the
  first session releases its lease, interpretation resumes for the shared
  destination while the second session is still open, so child output the
  second session mirrors after that point *is* interpreted as workflow
  commands. Framing is additionally misassociated, because the runner closes
  the group that is open when the first session's release lands rather than the
  one that session opened. Attach the sink to concurrent runs only when each
  writes to its own destination. This is a known, unfixed limitation:
  serializing sessions over one destination, or declining to open an
  overlapping one, changes the session lifecycle and is tracked separately.

**Superseded (2026-12-01).** The concurrent-destination limitation recorded
above is superseded by the
[destination-scoped lease amendment](#amendment-2026-12-01-one-stop-commands-lease-per-destination).
Overlapping grouped sessions that share a destination object now share one
lease and one group; the limits that remain are recorded in that amendment.

## Consequences

### Positive

- CI callers get collapsible per-command groups and error annotations without
  changing how they build or run commands.
- The adapter protocol gives future presentation integrations a typed seam the
  execution layer already honours.
- Injection safety and annotation hygiene are enforced once, inside the
  adapter, rather than at every call site.

### Negative

- Every terminal path of the runner and pipeline now owes the session a close,
  which maintainers must preserve when adding exit paths.
- The protocol is an additional public surface to keep stable.
- The stop-commands lease hides genuine workflow commands a child emits while
  framed, which may surprise callers migrating scripts that relied on them.

## Amendments

### Amendment (2026-09-22): `group` and `annotate_failure` as a spelling of Option C

Issue #375 asked for two convenience flags on `RunOutputOptions`, which is
Option B's surface. The decision stands, and the flags ship: the question this
amendment answers is why they are not the Option B this ADR rejected.

Option B was rejected because it *teaches the execution layer about workflow
commands* — it "spreads Actions-specific formatting across every terminal path
of the runner and pipeline implementations." The flags as implemented do not do
that. They are a constructor for the Option C adapter: `__post_init__` builds a
`GitHubActionsSink` with the matching toggles and stores it in the existing
`sink` field, so every run path continues to see an opaque `OutputSink` and
`::group::` appears nowhere outside `cuprum/sinks/github_actions.py`. An
explicit `sink=` wins and makes the flags no-ops, so the flags can never
displace a caller's own adapter.

That is the distinction worth recording. Option B was a *placement* objection —
where the vendor's log format lives — not an interface objection to two
booleans existing. The flags add no workflow-command code to the runner or
pipeline, no branch to a terminal path, and no second place a presentation
change must touch. They inherit the session lifecycle and annotation hygiene
that the adapter already enforces. Group mode also inherits its stop-commands
shield. Annotation-only mode deliberately emits no group or stop-commands
lease, as required by the flag contract, and keeps echoed stdout and stderr on
their usual destinations; child output in that mode can therefore still emit
workflow commands. Had the flags been implemented by writing workflow commands
from the run paths directly, the Option B rejection would have applied
unchanged.

One consequence the option text did not anticipate is settled here rather than
left to be rediscovered. The two flags are independent, so
`annotate_failure=True` alone yields an annotation with no group. That is a
supported configuration rather than a degenerate one — a run summary entry
without collapsible logs — and the stop-commands lease is suppressed with the
group, because a lease with no group would silence workflow-command
interpretation for the rest of the step and display nothing for it.

### Amendment (2026-09-28): definitive execution settlement events

Issue #441 adds `settled` to the closed `ExecPhase` literal. Each execution
whose `plan` event begins observation receives exactly one `settled` event,
correlated by the same `exec_id`, for success, non-zero exit, timeout,
cancellation, or error. It carries one of the shared `TerminalOutcome`
categories and no exception payload. A real `exit_code` is present only when a
child actually exited; spawn failure and cancellation do not invent a child
status. The existing `exit` phase continues to describe an actual child exit,
including the `exit` event emitted after `timeout`.

Validation is a separate boundary: `UnknownProgramError` from catalogue lookup
and allowlist rejection happen before `exec_id` is minted, so they emit neither
`plan` nor `settled`. Adding `settled` is breaking for existing observe hooks
that reject unknown phases. Built-in adapters handle the category without
exception details; tracing closes spans on `settled`, and metrics records one
terminal category for each observed execution.

### Amendment (2026-09-24): Flag validation and replacement semantics

Issue #375 requires `RunOutputOptions` to reject non-`bool` flag values with
`ValueError`. Direct `GitHubActionsSink` construction retains `TypeError` for
invalid adapter toggles. A narrowly scoped lint exception preserves the
requested options contract.

`RunOutputOptions` keeps the identity of its synthesized adapter in private
per-instance metadata, allowing `dataclasses.replace` to rebuild the adapter
when either flag changes. A sink passed to a new options object remains
explicit even if it came from another object's flag-generated adapter; its
concrete type does not determine precedence. The default adapter does not
serialize concurrent sessions, so grouped commands that write to the same
parent stderr must run sequentially to keep their workflow frames intact.

### Amendment (2026-10-19): bounded group titles by default

Security finding `csf_0258c8ba4380b545fdf90ac9`, tracked in
[issue #535](https://github.com/leynos/cuprum/issues/535), showed that
argv-derived group titles could put secret-bearing arguments in a job log
before the child started. The group header is written while opening the
session, regardless of echo or capture settings. Keep `SessionStart` and the
lifecycle bracket unchanged; the adapter now uses the bounded run label unless
the caller sets `argv_title=True` or supplies `title`. A supplied title takes
precedence over the argv opt-in. The annotation title remains
`title or start.label`, and a pipeline's default label remains `pipeline`.

This amendment supersedes the single-command argv-title default described in
the accepted decision driver and framing order item 1. The remaining accepted
framing decisions are unchanged.

`argv_title=True` deliberately publishes the complete program and argument
vector joined with plain spaces, without shell quoting. Caller-supplied titles,
project names and program names also enter workflow logs. Workflow-command
escaping protects the command syntax; it does not redact values. Callers that
put sensitive values in any of these fields must configure a redaction policy
or choose safe labels.

### Amendment (2026-11-04): line-stream session lifecycle

Issue #547 showed that a lazy line stream could let child output reach the job
log as live workflow commands. The stream's finalizer closed the framing, but
the session itself was opened only on the eager path, so `SafeCmd.lines()`
never held a `::stop-commands::` lease while it mirrored a child's output.

This amendment extends the accepted decision to lazy iteration. A line stream
now opens its session at the first pull, immediately after the allowlist check
in its opener, and not when the stream is constructed: a stream that is built
and never iterated writes no workflow commands at all, and a refused program
writes none either. `run()` and pipelines keep their eager opening, because a
command run and a multi-stage pipeline have no equivalent cancellation boundary
between preparation and start.

One bracket spans preparation and iteration. It opens its session at most once,
and its take-once close is idempotent, so repeated teardown cannot duplicate
the release or the group close. Settlement closes the run's delivery worker
first, so mirrored lines land inside the framing, and closes the session last
and shielded, after the child is reconciled and the observe hooks are drained.

The close outcome keeps the accepted closed set. A genuine iteration failure
supplies the category. Otherwise the run's own result supplies it, including a
non-zero exit code, unless a teardown failure accompanied a clean exit, in
which case the teardown failure supplies `error` so a run the caller saw fail
is not annotated as successful. A close with neither a result nor a teardown
failure reports `cancelled`. Closing the generator after the terminal yield
arrives as `GeneratorExit` and is not treated as a failure.

The group, lease, annotation, escaping, and redaction decisions in the accepted
record are unchanged.

### Amendment (2026-12-01): one stop-commands lease per destination

Issue #536 (security finding `csf_2bdebe222b4cfe2b8f42bfd1`) showed that two
grouped sessions writing to one destination kept independent stop-commands
tokens. The runner holds one stop-commands state for the whole step, shared by
its stdout and stderr, so the second `::stop-commands::` was ignored while the
first lease was active. When the first session closed, its resume token
re-enabled interpretation while the second session was still mirroring child
output, so output the second child controlled could forge supported workflow
commands such as annotations.

The adapter now coordinates one lease per destination object. A registry in
`cuprum/sinks/_github_actions_lease.py` keys entries by `id(destination)`,
verifies identity with `is`, and holds a strong reference to the destination so
a live entry's key cannot be reused. Each entry records the active token, a
holder count, the deferred annotation blocks, and its own lock. A short
registry lock covers lookup and insertion only; the destination lock covers
state transitions and frame publication. A synchronous open acquires that lock
with a bounded wait and raises `TimeoutError` rather than blocking the event
loop indefinitely. An annotation-only close uses the same bound but preserves
its annotation: if the wait expires, the annotation stays queued and the active
grouped close or the next idle drain publishes it in close order. A grouped
close instead waits for the publication in flight: it must not abandon its
holder share, because the remaining holders would then never observe the final
close and the destination's lease would stay open. Bounded delivery already
runs that wait off the event loop. A bounded-delivery finalizer can outlive its
caller's grace; if the interpreter exits before it drains the queue, queued
annotations are lost, matching the existing bounded-delivery daemon policy. A
destination whose synchronous write requires the event loop to progress would
already block on its opening frame, so the bound does not replace that
pre-existing contract. This is the amendment's reading of the plan's
"non-blocking joins": thread joins are bounded, while a grouped close must
still wait for the frame it is ordering against. The first grouped session opens
`::group::` and `::stop-commands::<token>` and records the token; later
sessions on the same destination join the lease, write nothing, and report the
active token through `GitHubActionsSession.stop_token`. Only the final close
writes the resume token and `::endgroup::` and removes the entry, so the lease
is released exactly once.

A joining session's group title is not written: the merged group keeps the
first session's title. A failed session that is not the final holder defers its
`::error::` annotation, because the runner ignores workflow commands inside the
lease; the final close publishes every deferred annotation in close order,
followed by its own, after the release. An annotation-only session uses the
same registry: it defers behind an active lease and writes immediately when the
destination is not shielded. Capture, success semantics, and independent
destinations are unchanged.

A grouped session that never closes leaves its entry and lease in place. That
is deliberate fail-closed behaviour: the coordinator cannot know whether the
session may still write, and resuming interpretation on its behalf would
re-enable exactly the injection this amendment closes. A failed opening block,
a failed final release, or a failed deferred annotation retires and removes the
entry, drops any remaining deferred annotations, and propagates the failure;
the session still closes exactly once, so later closes write nothing. If the
failed block may already have delivered its stop command, the runner can remain
paused on that lost token: later sessions on the destination still write their
frames, but the runner ignores them until a valid resume arrives. The adapter
never publishes a resume token it cannot verify, so the stream stays shielded
at the cost of suppressed later annotations; the failure itself is reported on
the session that caused it.

Two alternatives were rejected. Serializing sessions that share a destination
would change the session lifecycle: the execution layer would have to block a
run's opening or closing on another run's progress, and a long-running session
would stall unrelated commands on the same job log. Encoding echoed child
output so it can no longer parse as a workflow command would alter the bytes
the caller asked to mirror, break capture fidelity between echoed and captured
text, and still need to distinguish trusted framing from child output on one
stream. A reference-counted lease needs neither compromise.

The coordination is by destination object identity, and that limit is
deliberate. Distinct wrappers over one underlying stream, duplicated
descriptors, and a stdout/stderr pair placed on different destination objects
are not recognized as one destination, even though the runner shares one
stop-commands state across the step's streams; callers must hand every
overlapping run the same destination object. Ungrouped runs and other writers
that share the stream without going through the adapter are not coordinated
either, so their output can still interleave with a framing block. The
coordinator serializes frame publication between cooperating sessions; it is
not a lock over the stream.

One pre-existing limit remains out of scope. The runner parses complete lines,
so a resume marker appended to a partial child line is not recognized as a
command: `tail::<token>::` is one complete line that starts with neither `::`
nor `##[`, and the runner rejects it. That marker is lost, not delayed; the
stream stays stopped until a separate valid resume command arrives, which the
adapter cannot produce after it has closed the session. This amendment neither
introduces nor addresses that behaviour.

### Amendment on 2026-12-21

Bounded delivery retains the original worker's ownership after a session
transfers its failure annotation to the shared lease. The private
`_close_owned_session` adapter waits for the lease's settlement notification
after releasing the grouped holder share and every coordinator lock. The final
holder remains able to release the stop-commands lease and publish all
annotations in close order. Successful retirement signals settlement after
publication. Failed retirement clears retained blocks and signals settlement
before reporting the existing categorical failure.

This notification belongs to the lease generation, so a later session on the
same destination cannot adopt an earlier session's pending ownership. An
original worker may remain charged indefinitely when another holder never
closes or a sink never returns. The shared worker bound therefore covers
deferred annotations from bounded runs even after public completion. The inline
`close()` route keeps its existing synchronous publication and deferred return
semantics. Its callers retain responsibility for their own concurrency. This
amendment adds no annotation dropping policy or independent finalizer.
