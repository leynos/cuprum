# Cuprum 0.2.0 migration guide

This guide helps an application that already uses Cuprum 0.1 move to Cuprum
0.2.0. It also has sections for anyone who tested the 0.2.0-beta1 or
0.2.0-beta2 prerelease. Readers who are new to Cuprum need none of this: start
with the [users' guide](users-guide.md) instead.

Most of 0.2.0 is new, opt-in capability, but some changes need an edit before
an existing application works again. The guide puts those first, then
introduces the new features, so an upgrade can stop as soon as the application
works and come back for the rest later. Every `tested-example` fence here is
executed by the project's test suite, so it runs as printed; a fence marked
`illustrative-example` is published for reading and is not executed, and the
surrounding prose says why.

## Before you upgrade

Cuprum 0.2.0 is currently published as a beta, and installers skip prereleases
unless asked. Request it explicitly, and pin the exact beta in the
application's requirements so that moving to a later prerelease, which may
bring further breaking changes, is a deliberate choice:

<!-- shell-example: migration-install -->

```shell
python -m pip install "cuprum==0.2.0b3"
```

Then start from the release the application uses today:

- **Cuprum 0.1:** work through Table 1 below. Each row names a change, the
  code it affects, and where to find the fix. A row that does not match the
  application can be skipped. The two beta sections can be ignored.
- **0.2.0-beta1:** read [Upgrading from 0.2.0-beta1](#upgrading-from-020-beta1),
  then continue with the beta2 section.
- **0.2.0-beta2:** read [Upgrading from 0.2.0-beta2](#upgrading-from-020-beta2).

Whichever release the application uses, a launcher that replaced
`subprocess.run()` should also read
[Migrate a caller](users-guide.md#migrate-a-caller) in the users' guide. The
defaults it compares did not change in 0.2.0, so they are not upgrade steps,
but they are what a migration silently relies on.

Both checklists class each row by obligation. _Required if called_ means that
code matching the row must be edited, because it now fails or does the wrong
thing. _Review if enabled_ means that such code still runs but may behave
differently, so check it against the linked section. Nothing in either table is
optional; the opt-in features are listed separately.

| Obligation         | Change                                                                                            | Affects code that…                                                                                                  |
| ------------------ | ------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| Required if called | [`run(capture=, echo=)` moved to `RunOutputOptions`](#capture-and-echo-moved-to-runoutputoptions) | passes `capture=` or `echo=` to `run()` or `run_sync()`                                                             |
| Required if called | [Scopes take a `ScopeConfig`](#scopes-take-a-scopeconfig)                                         | passes retired keywords such as `allowlist=` or `before_hooks=` to `scoped()`, or calls `CuprumContext.narrow(...)` |
| Required if called | [Execution options are not child flags](#execution-options-are-no-longer-child-flags)             | passes `cwd=`, `env=`, `timeout=`, and similar to a builder                                                         |
| Required if called | [Builder arguments are typed](#builder-arguments-are-a-typed-contract)                            | passes `bytes`, lists, or other objects to a builder                                                                |
| Required if called | [Construct `ExecutionContext` by keyword](#construct-executioncontext-by-keyword)                 | passes four or more positional arguments to `ExecutionContext`                                                      |
| Required if called | [`ExecHook` moved](#import-exechook-from-cuprum)                                                  | imports `ExecHook` from `cuprum.context`                                                                            |
| Review if enabled  | [Captured single-command streams are non-optional](#captured-single-command-results)              | coalesces result streams with `or ""`, or checks the exact result type                                              |
| Review if enabled  | [Disjoint nested scopes deny](#disjoint-nested-scopes-now-deny-everything)                        | nests scopes whose allowlists share no program                                                                      |
| Review if enabled  | [Scope managers derive policy on entry](#scope-managers-derive-policy-on-entry)                   | constructs a manager before entering under a restriction                                                            |
| Review if enabled  | [`sh.make` uses the scoped catalogue](#shmake-resolves-the-scoped-catalogue)                      | calls `sh.make()` inside `scoped(catalogue=...)`                                                                    |
| Review if enabled  | [New execution event phases](#observe-hooks-see-new-event-phases)                                 | has an observe hook that rejects unknown `ExecEvent.phase` values                                                   |
| Review if enabled  | [Metrics move to the settled event](#metrics-count-failures-from-the-settled-event)               | builds dashboards on `cuprum_failures_total` or durations                                                           |
| Review if enabled  | [Echo is bounded and fails soft](#echo-is-bounded-and-no-longer-fails-on-encoding)                | echoes very long lines, or relied on `UnicodeEncodeError`                                                           |
| Review if enabled  | [Smaller changes](#smaller-changes)                                                               | uses `visible_settings()`, `IOOptions`, or internal module paths                                                    |

_Table 1: Upgrade checklist for applications using Cuprum 0.1._

## Upgrading from 0.2.0-beta1

Beta1 testers already have most of 0.2.0. Two releases have followed it, so the
upgrade has two parts: the changes that arrived in beta2, listed here, and then
everything under [Upgrading from 0.2.0-beta2](#upgrading-from-020-beta2).

These beta2 changes can need an edit:

- [Execution options are no longer child flags](#execution-options-are-no-longer-child-flags).
  The reserved builder keywords include `env_mode` and `process_group`, which
  are `ExecutionContext` fields that beta2 added.
- [Builder arguments are a typed contract](#builder-arguments-are-a-typed-contract):
  `bytes` and other non-`ArgValue` values are rejected.
- [`sh.make` resolves the scoped catalogue](#shmake-resolves-the-scoped-catalogue).
- [Observe hooks see new event phases](#observe-hooks-see-new-event-phases):
  `settled`, `group_teardown`, and `stdio_error` are new since beta1.
- [Metrics count failures from the settled event](#metrics-count-failures-from-the-settled-event).
- [Smaller changes](#smaller-changes): `CommandResult` and `Pipeline` moved to
  their own modules, although both remain importable from `cuprum`.

The rest of beta2 is additive:

- [environment policies](#environment-policies);
- [executable bindings](#executable-bindings);
- [byte-exact capture](#byte-exact-capture);
- [the owned running-command handle](#owned-running-command-handle);
- [process-group ownership](#opt-in-process-group-ownership);
- [the broken-pipe policy](#opt-in-broken-pipe-policy-for-echoed-output);
- [control observation](#control-observation);
- [the Windows raw-handle outcome](#windows-raw-handle-hand-off-outcome);
- [streaming stdin and standard-stream redirection](#streaming-stdin-and-standard-stream-redirection);
- [redaction for telemetry](#opt-in-redaction-for-telemetry-projections); and
- the `py.typed` marker.

## Upgrading from 0.2.0-beta2

0.2.0-beta3 is a larger step than its name suggests: it changes several
behaviours that beta2 shipped, as well as adding features. Work through Table 2
first. As in Table 1, each row names a change and the code it affects, and a
row that does not match the application can be skipped.

| Obligation         | Change                                                                                                          | Affects code that…                                                                                                |
| ------------------ | --------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Required if called | [`rsync_sync()` takes local operands only](#rsync_sync-takes-local-operands-only)                               | passes a remote `host:path` or `rsync://` operand to `rsync_sync()`                                               |
| Required if called | [The native extension needs Rust 1.88](#building-the-native-extension-requires-rust-188)                        | builds the optional Rust extension from source                                                                    |
| Required if called | [`git_checkout()` refuses a path-only operand](#builders-separate-operands-from-options)                        | passes a name that matches only a tracked path to `git_checkout()` in a switch mode                               |
| Review if enabled  | [Captured results are `CapturedResult`](#captured-single-command-results)                                       | reads a result's payload, checks its exact type, or compares results for equality                                 |
| Review if enabled  | [Scope managers derive policy on entry](#scope-managers-derive-policy-on-entry)                                 | constructs a `scoped()` manager before entering it under a restriction                                            |
| Review if enabled  | [Configured timeouts include post-exit work](#configured-timeouts-include-post-exit-work)                       | relied on a `lines()` or pipeline `timeout=` bounding only the wait for the children to exit                      |
| Review if enabled  | [A failing line callback ends the run](#a-failing-or-cancelled-line-callback-ends-the-run)                      | passes an `on_line` callback that can raise, or runs under `errors="strict"`                                      |
| Review if enabled  | [Long lines arrive as fragments](#line-level-output-observation)                                                | assumes one line event per line for lines longer than 64 Ki characters                                            |
| Review if enabled  | [A prepared line stream is authorized when pulled](#a-prepared-line-stream-is-authorized-when-it-is-pulled)     | builds a `lines()` stream in one scope and iterates it in another                                                 |
| Review if enabled  | [Awaitable observe hooks are bounded](#awaitable-observe-hooks-are-bounded)                                     | registers an observe hook that returns an awaitable                                                               |
| Review if enabled  | [`tar_create()` and `rsync_sync()` separate operands from options](#builders-separate-operands-from-options)    | passes an operand starting with `-` to `tar_create()` or `rsync_sync()`                                           |
| Review if enabled  | [An early-closing pipeline stage releases its producer](#an-early-closing-pipeline-stage-releases-its-producer) | runs a pipeline whose later stage exits before an earlier one stops writing                                       |
| Review if enabled  | [Group titles no longer include arguments](#github-actions-group-titles-no-longer-include-arguments)            | reads or matches the titles of GitHub Actions log groups                                                          |
| Review if enabled  | [`lines()` output is framed on GitHub Actions](#lines-output-is-framed-on-github-actions)                       | passes `group=True`, `annotate_failure=True`, or a sink to `lines()`                                              |
| Review if enabled  | [Overlapping grouped sessions share one lease](#overlapping-grouped-actions-sessions-share-one-lease)           | runs grouped commands concurrently on GitHub Actions                                                              |
| Review if enabled  | [Teardown-error metrics gain an `operation` label](#startup-reclaim-diagnostics)                                | builds dashboards or alerts on `cuprum_teardown_errors_total`, or expected a child to survive a failed start hook |
| Review if enabled  | [New pump hand-off outcomes](#pump-hand-off-hold-events-and-settlement-outcomes)                                | matches exhaustively on `PumpPhase` or `RustPumpHandoffOutcome`                                                   |
| Review if enabled  | [Consume validates the buffer first](#consume-now-validates-the-buffer-before-the-reader)                       | calls `rust_consume_stream` and branches on which argument was rejected                                           |

_Table 2: Upgrade checklist for applications using 0.2.0-beta2._

One change needs no edit but is worth knowing. Calling `run_sync()` or
`run_bytes_sync()`, on a command or a pipeline, from inside a coroutine now
raises `RunningEventLoopError`, whose message names the asynchronous method to
await instead. It subclasses `RuntimeError`, which is what the call raised
before, so an existing `except RuntimeError` keeps working.

The rest of beta3 is additive, and absent from beta2:

- [per-stream capture policies](#per-stream-capture-policies), with
  `BoundedCapture`, `FileBackedCapture`, and the `captures` records;
- bounded delivery of echoed output off the run's loop, with `BoundedDelivery`;
  see [Idle heartbeat for quiet children](#idle-heartbeat-for-quiet-children);
- `RunOutputOptions.max_line_chars`; see
  [Line-level output observation](#line-level-output-observation);
- live byte streams from a running child, with `SafeCmd.start_bytes()` and the
  `RunningBytesCommand`, `ByteStreamReader`, `ByteChunk`, `StreamClosure`, and
  `LiveStreamError` types; see
  [Consume output from a running child as bytes](users-guide.md#consume-output-from-a-running-child-as-bytes);
- detached launch, with `launch_detached()` and `launch_detached_sync()`; see
  [Launch a detached command](users-guide.md#launch-a-detached-command);
- the shutdown guard `cuprum.install_exit_status_guard()`; see
  [Preserve the exit status through a closed pipe](users-guide.md#preserve-the-exit-status-through-a-closed-pipe);
- capture observation, with `observe_capture()` and `CaptureEvent`; see
  [Other observation channels](users-guide.md#other-observation-channels); and
- the `handoff_hold` pump events and the held-pairs gauge; see
  [Pump hand-off hold events and settlement outcomes](#pump-hand-off-hold-events-and-settlement-outcomes).

The subsections below cover the beta3 changes that have no section of their own
elsewhere in this guide.

### A failing or cancelled line callback ends the run

In beta2, a single command's `run()` or `lines()` noticed a failed output
consumer only after the child had exited. A child that kept writing to the pipe
nobody was draining filled it and never exited, so a run without a `timeout=`
could wait for ever.

A stdout or stderr consumer that fails now ends that run at once. This covers an
`on_line` callback that raises, and the decoder rejecting a byte under
`ExecutionContext(errors="strict")`. Cuprum terminates and reaps the child, and
its owned process group when one was requested, and then re-raises the
consumer's own error unchanged. A callback that previously raised late, after
the child had finished its work, now stops that work part-way: make a callback
that must not interrupt the command catch its own exceptions.

A consumer that ends _cancelled_ is treated the same way, and is reported as
the new `ConsumerCancelledError`, which names the stream in its `stream`
attribute. It is deliberately not an `asyncio.CancelledError`, so code that
cancels the run itself still receives `CancelledError`, and neither
`except asyncio.CancelledError` nor `asyncio.timeout` mistakes the consumer's
ending for its own.

Pipelines and running-command handles are unchanged: they settle their readers
after every process has exited, so a consumer failure there is still reported
at the end, and `timeout=` remains the bound. See
[When a line callback fails](users-guide.md#when-a-line-callback-fails) for the
full contract, including which error wins when the stdin source failed too.

### A prepared line stream is authorized when it is pulled

`SafeCmd.lines()` builds its stream eagerly and starts the child lazily, when
the first event is requested. In beta2 the allowlist was checked, and the
timeout resolved, only when the stream was built. A stream built in a
permissive scope could therefore run a program that the scope iterating it
forbade, or outlive that scope's deadline.

Both are now decided again in the task that pulls the first event. A program
the consuming scope forbids raises `ForbiddenProgramError` at that point, with
no child started. An inherited timeout comes from the consuming scope; an
explicit `lines(timeout=...)` still wins. The executable binding, the
environment policy, and the registered hooks are likewise the consuming
scope's. Code that builds and iterates a stream in the same scope sees no
change. See
[Stream lines as they arrive](users-guide.md#stream-lines-as-they-arrive).

### `rsync_sync()` takes local operands only

`rsync_sync()` rejects rsync's remote operand syntax for both the source and
the destination. A colon before the first `/` makes an operand remote, so
`host:path`, `host:/path`, `user@host:path`, `host::module/path`, and
`[::1]:path` are all refused, as is any `rsync://` prefix in either letter
case. The check runs in addition to `safe_path()`, and it applies whether or not
`allow_relative=True` is set: that option widens which _local_ spellings are
accepted, such as `dir/file` or a Windows MSYS mount like `/cygdrive/c/data`,
and never admits a remote endpoint.

A call that previously reached the network this way now raises `ValueError`
before any command is constructed. The message identifies whether the source or
the destination was rejected, but does not repeat the operand value; an operand
that fails the generic check first is rejected without that role-specific
wording. Remote transfers are an explicit extension point: build the command
yourself with `sh.make(RSYNC)` under a scope that allows `RSYNC`. A
destination-only remote operand is rejected for the same reason as a source
one, so a push and a pull both need that custom builder.

A local path that contains a colon still works when a directory separator
precedes it, as in `dir/name:part`, because rsync reads a colon before the first
`/` as the remote marker. On Windows, spell operands the way the rsync port
expects — `/cygdrive/c/...` with `allow_relative=True` — rather than `C:/...`,
which rsync itself reads as a remote endpoint. The
[users' guide](users-guide.md#wrap-commands-in-project-builders) describes the
accepted forms in full.

### Builders separate operands from options

Three builders in `cuprum.builders` now emit a `--` separator, so that an
operand can no longer be read as an option or as a different kind of operand:

- `git_checkout()` emits a trailing `--` in its switch modes: the default,
  `force=True`, and `detach=True`. Git must then resolve the operand as a
  branch, tag, remote-tracking ref, or commit. In beta2, a name that matched
  only a tracked path made Git restore that path, discarding uncommitted edits;
  that call is now refused and leaves the worktree unchanged.
  `create_branch=True` is unchanged.
- `tar_create()` emits `--` after the archive value, and `rsync_sync()` after
  its generated flags, so a source or destination that begins with `-` is
  archived or copied as a file rather than parsed as an option.

`tar_extract()` is unchanged. Code that relied on passing an option through an
operand position must build the command with `sh.make()` instead. `safe_path()`
also decides absoluteness with the running host's rules now, so a Windows drive
spelling such as `C:/file` is a relative path on POSIX and is rejected unless
`allow_relative=True` is passed. The
[users' guide](users-guide.md#wrap-commands-in-project-builders) describes the
argument vectors each builder produces.

### An early-closing pipeline stage releases its producer

When a later pipeline stage exits before an earlier stage has finished writing,
Cuprum keeps draining the earlier stage's output for a bounded window. In
beta2, once that window expired the output was left unread, and a producer that
kept writing blocked on a full pipe until the pipeline's timeout, or for ever
without one.

Cuprum now attempts to close its end of that pipe when the window expires. A
producer that is still writing then receives a broken pipe and normally exits
non-zero, so the pipeline settles promptly. The consequence to check for is
that such a pipeline can now report `ok == False`, with the producer as its
`failure_index`, where beta2 would have kept waiting. The release is
best-effort, so a pipeline that must end whatever its producer does still needs
a `timeout=`. See
[When a stage stops reading early](users-guide.md#when-a-stage-stops-reading-early).

The release now applies under the Rust stream backend as well as the
pure-Python one. In beta3 the window was a property of the Python pump only, so
a producer whose consumer exited early on a Rust-backend hop kept that hop busy
until the pipeline's own `timeout=` — or for ever without one. Such a pipeline
now settles on both backends, and the same `ok == False` consequence applies.
Code that relied on the Rust backend's earlier behaviour to leave a producer
running has none to rely on now. The release is best-effort, so a pipeline
whose completion must remain bounded even when the producer ignores the broken
pipe still needs its own `timeout=`.

### GitHub Actions group titles no longer include arguments

In beta2, a single command's log group was titled with its program and every
argument. The group header is written before the child starts, whatever the
echo and capture settings, so a secret passed as an argument reached the
workflow log. The default title is now the bounded run label,
`"<project>: <program>"`; pipelines still use `pipeline`.

Pass `GitHubActionsSink(argv_title=True)` to restore the argument-bearing title
deliberately, or `title=` to choose one. See
[Opt-in presentation sink](#opt-in-presentation-sink).

### `lines()` output is framed on GitHub Actions

In beta2, `SafeCmd.lines()` never opened the presentation sink its options
named, so `RunOutputOptions(group=True)` framed nothing there and child output
reached the job log as live workflow commands. The sink now opens when
iteration begins and closes on exhaustion, early close, and cancellation, so a
`lines()` run is grouped, shielded by the stop-commands lease, and annotated on
failure exactly as a `run()` is. A workflow that scraped the unframed output of
a `lines()` run will see the group markers appear.

### Overlapping grouped Actions sessions share one lease

Overlapping grouped `GitHubActionsSink` sessions, or runs using
`RunOutputOptions(group=True)`, that write to the same destination object now
share one stop-commands lease. The first session opens the group and stop
command; later sessions join without writing; the final close writes the resume
token and `::endgroup::`. Failure annotations are deferred until that release
and published in close order, and the session's `stop_token` reports the shared
lease's active token.

Hand every overlapping run the same destination object, such as the parent's
stderr, and the same `leases` registry (the process-wide default when none is
injected). Separate wrappers over one stream, or two registries over the same
stream, do not share a lease, so child output can be interpreted as workflow
commands while another session is still open. The earlier advice to run
overlapping grouped commands sequentially no longer applies.
`GitHubActionsSink` and `GitHubActionsSession` also accept an internal `leases`
registry, and lease records use the `cuprum.sinks.github_actions` logger; see
the [users' guide](users-guide.md#diagnose-a-shielded-destination).

### Awaitable observe hooks are bounded

An observe hook may return an awaitable, which Cuprum schedules as a task and
drains when the run settles. That list is now capped at 256 unfinished tasks
per run, shared by every stage of a pipeline. When a line event would exceed
the cap, line observation waits for a slot before dispatching, which holds the
read loop and, through it, the child's pipe. A slow observer therefore slows
the child instead of growing parent memory without limit.

The precise bound is `256 + hooks_per_event - 1` unfinished tasks, plus at most
one retained settled failure in the raw list. Capacity is admitted once per
line event rather than once per task, so one event with several awaitable hooks
may overshoot by the hooks it carries. Non-line events — `plan`, `start`,
`exit`, `settled`, and the other lifecycle phases — are not admitted, so they
may still add their tasks.

Two consequences need attention:

- A hook that never completes now stalls the run. The final drain is shielded
  and runs outside the configured `timeout=`, so a hook that never settles
  holds completion indefinitely even when the run has a deadline. Make
  awaitable hooks finish promptly, or bound them inside the hook with
  `asyncio.timeout`.
- A hook that is merely slow now applies backpressure to the child. That is the
  intended trade, but a run that previously completed quickly with a slow
  observer may now take longer because the child waits for the observer.

Retention is observable without new public API. Entering backpressure logs
`observe_task_capacity_wait` at `INFO`; admissions, prunes, and each wait's
exit log at `DEBUG`. Every record carries the same `cuprum_*` fields — the
execution's correlation token, the phase, the ceiling, and the counters — and
no command text or decoded line. The adapters expose the same decisions:
`MetricsHook` projects them as the `cuprum_observe_hook_*` metrics, and
`TracingHook` records capacity waits and effective prunes as
`cuprum.observe_task_capacity_wait` and `cuprum.observe_task_retention` span
events. The [users' guide](users-guide.md#metrics-adapter) lists every metric
and the span events' attributes.

### Consume now validates the buffer before the reader

`rust_consume_stream` validates `buffer_size` in Python before it inspects the
reader descriptor, on every platform. A call that supplies both an invalid
`buffer_size` and an invalid reader descriptor therefore reports the buffer
failure where the previous path could report the descriptor failure first.
`rust_pump_stream` already worked this way, so the two entry points now agree.

The failure class is the same one each buffer value produced before this
change. An index-like integer outside the accepted limits, meaning zero or
negative, above 1 GiB, or outside PyO3's `i64` range, raises the corresponding
`ValueError` or `OverflowError`; a value that is not index-like raises
`TypeError`. What moved is only the precedence: whichever of those the buffer
produces now wins over a reader failure.

Callers that branch on the descriptor failure should validate or check
`buffer_size` first. No successful call changes behaviour, and the buffer
bounds themselves are unchanged.

### Building the native extension requires Rust 1.88

The optional Rust extension now creates its anonymous pipes with
`std::io::pipe`, which stabilized in Rust 1.87, and decodes UTF-8 with
`encoding_rs`, whose manifest requires Rust 1.88. The crates therefore declare
`rust-version = "1.88.0"`, where beta2 declared `1.85.0`. A source build of the
extension needs Rust 1.88 or later.

This affects only builds that compile the extension. Pure Python installations
and the pre-built wheels are unaffected: they contain no Rust compilation step,
so they keep working on the same Python versions as before. See
[build prerequisites for native extensions](users-guide.md#build-prerequisites-for-native-extensions)
for the full toolchain requirements.

## Upgrading from 0.2.0-beta3

The next prerelease changes one default, corrects two defects beta3 shipped,
and adds one opt-in field whose name becomes a reserved builder keyword. All
four are deliberate: a standalone command given no input used to inherit the
parent's stdin and now reads end-of-file; an explicit relative executable path
no longer falls back to `PATH`; a live byte handle's teardown can be bounded;
and the live-byte guide no longer shows a read order that hangs. Audit the
application against all four rows in Table 3 before upgrading.

| Obligation         | Change                                                                                                      | Affects code that…                                                                                                             |
| ------------------ | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Required if called | [The live-byte example now drains both streams](#the-live-byte-example-now-drains-both-streams)             | copied the old `start_bytes()` recipe, reading one stream to end-of-stream before the other, or read one reader from two tasks |
| Required if called | [An explicit relative path never falls back to `PATH`](#an-explicit-relative-path-never-falls-back-to-path) | binds `"./name"` (or another relative path) and relied on it being looked up on `PATH` when no `cwd` is set                    |
| Required if called | [A live byte handle's teardown can be bounded](#a-live-byte-handles-teardown-can-be-bounded)                | passes `teardown_timeout=` to a builder as a child flag                                                                        |
| Review if enabled  | [A command with no input reads end-of-file](#a-command-with-no-input-reads-end-of-file)                     | runs a command that reads its own stdin and relied on inheriting the parent's stream                                           |

_Table 3: Upgrade checklist for applications using 0.2.0-beta3._

### The live-byte example now drains both streams

The `start_bytes()` recipe in the users' guide used to read `handle.stdout` to
end-of-stream and only then read `handle.stderr`. That order never completes
for a child that writes more than the unread slack to stderr before it writes
anything to stdout: the child blocks on a full pipe, so stdout never reaches
end-of-stream, and `wait()` is never reached. The failure is a silent hang, not
an error. `RunningBytesCommand.drain()` is new and is now the example.

The change is additive for existing signatures: every `start_bytes()` signature
and `wait()` is unchanged, and a sequential read is still correct only when the
first stream read is the one that can produce output; reading a silent stream
to end-of-stream first can block even when only the other stream produces
output. Use `drain()` otherwise. One reader rule is new: overlapping reads of
the same `ByteStreamReader` from two tasks used to split the chunks between
them and now raise `StreamClaimedError`. Callers that read one reader from two
tasks must serialize those reads, or hand whole-stream consumption to
`drain()`, and handle `StreamClaimedError`. For a protocol that uses both
streams, replace the two loops with `drain()`. The old shape, which must not be
copied:

- `migration-live-byte-sequential`:
  the pre-change read order is shown to be replaced, so executing it would hang
  the gate on the very defect it illustrates; the tested example below it is
  the replacement.
- `migration-live-byte-drain-pattern`:
  a signature-only fragment shown so the Before and After pair share a shape,
  which cannot run without the consumers and child the tested example below
  supplies.

<!-- illustrative-example: migration-live-byte-sequential -->

```python
async with await python("-c", CHILD).start_bytes() as handle:
    async for _chunk in handle.stdout:  # blocks until the child writes stdout
        ...
    async for _chunk in handle.stderr:  # never reached
        ...
    await handle.wait()
```

The replacement pattern, shown here as the same fragment shape:

<!-- illustrative-example: migration-live-byte-drain-pattern -->

```python
async with await python("-c", CHILD).start_bytes() as handle:
    closures = await handle.drain(stdout=take_stdout, stderr=take_stderr)
    result = await handle.wait()
```

The complete, executed form the pattern stands for:

<!-- tested-example: migration-live-byte-drain -->

```python
import asyncio
import sys

from cuprum import Program, ProgramCatalogue, StreamClosure, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="migrate-drain")
python = sh.make(Program(sys.executable), catalogue=catalogue)
CHILD = (
    "import sys\n"
    "sys.stderr.write('e' * 200_000)\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)


async def drain_both() -> tuple[bytes, int]:
    async with asyncio.timeout(10):
        async with await python("-c", CHILD).start_bytes(
            max_buffered_bytes=1024
        ) as handle:
            out, err = bytearray(), bytearray()

            async def take_stdout(chunk):
                out.extend(chunk.data)

            async def take_stderr(chunk):
                err.extend(chunk.data)

            closures = await handle.drain(stdout=take_stdout, stderr=take_stderr)
            assert closures.stdout is StreamClosure.EOF
            assert closures.stderr is StreamClosure.EOF
            result = await handle.wait()
            assert result.stdout == bytes(out)
            return bytes(out), len(err)


assert asyncio.run(drain_both()) == (b"done", 200_000)
```

`drain()` does not settle the run; pass the byte result through `wait()` as
before. Two new errors name misuse rather than outcomes, with these exact
messages:

- `StreamClaimedError`:
  `live stdout stream is already being consumed by another consumer`, where the
  stream and the holder vary. A drain-versus-drain conflict says
  `the drain helper` instead of `another consumer`.
- `ConsumerCancelledError`:
  `stdout consumer ended cancelled before end of stream`, naming the stream
  whose consumer stopped.

A resolved `StreamClaimedError` is a caller error: stop the manual loop and let
its in-flight read finish before draining, call `aclose()` only if discarding
queued and later live bytes is intended, do not overlap two drains, and do not
start a second manual read while one is awaiting the queue. A
`ConsumerCancelledError` from a callback that raised `CancelledError` means
that callback stopped the drain; the other stream's consumer is cancelled, and
the child is left for the handle owner, exactly as for any other `drain()`
failure. See
[Consume both streams with `drain()`](users-guide.md#consume-both-streams-with-drain)
for the full contract. The bounded-capture section also gains a fail-closed
example for applications that must reject a truncated capture.

### A command with no input reads end-of-file

In beta3, a `run()`, `run_sync()`, `run_bytes()`, `run_bytes_sync()`, `lines()`,
`start()`, or `start_bytes()` call that supplied neither a `stdin=` source nor
a `RunOutputOptions.stdin` target inherited the parent's stdin. That matched
Python's `subprocess` convention, but it made an invocation with no input
depend on whatever the parent's stdin was. When that was a terminal, a
redirected file, or an open pipe whose writer stayed alive, a child reading to
end-of-file could wait until its own deadline, or for ever when it had none.
During the BeatCue adoption of beta3 this was the single largest source of
debugging time for a command-runner adapter, and command-mocking shims that
read stdin to record invocations hit the same stall.

The default now hands the child `devnull`. It reads zero bytes and sees
end-of-file at once, whatever the parent's stdin is, and concurrent runs never
compete for the same parent stream. The child is not given an invalid
descriptor: `/dev/null` reads as an ordinary, immediately finished stream.

A command that intentionally reads the parent's input, such as a wrapper
passing a redirected file or a pipe through, must now say so. Inheritance is
still available and is the only way to select it. The example builds a child
that reports what it read, runs it once with the new default and once with
inheritance, and shows that only the second is asked for explicitly:

<!-- tested-example: migration-stdin-inherit -->

```python
import os
import sys
import tempfile
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, StdioTarget, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="stdin-inherit")
python = sh.make(Program(sys.executable), catalogue=catalogue)
reader = python("-c", "import sys; sys.stdout.write(repr(sys.stdin.read()))")

default = reader.run_sync(timeout=5)
assert default.stdout == "''", "the default reads end-of-file, not the parent's stdin"

# Inheritance reads the parent's own descriptor 0. Redirect this process's
# stdin from a file so the example terminates anywhere, then run the inherited
# child and restore the descriptor afterwards.
payload = Path(tempfile.mkdtemp()) / "parent-stdin.txt"
payload.write_text("redirected parent input", encoding="utf-8")
saved = os.dup(0)
with payload.open(encoding="utf-8") as handle:
    os.dup2(handle.fileno(), 0)
    try:
        inherited = reader.run_sync(
            output=RunOutputOptions(stdin=StdioTarget.inherit()),
            timeout=5,
        )
    finally:
        os.dup2(saved, 0)
        os.close(saved)
assert inherited.stdout == repr("redirected parent input")
```

Before the change, the first call read the parent's stdin; after it, only the
second call, which asks for inheritance, would. Audit for commands that forward
terminal, file, or piped input rather than only for obviously interactive ones.
A command that succeeds with unexpectedly empty input, rather than failing, is
the symptom to look for: the child read end-of-file where it used to wait.

Nothing else about stdin changes. A `StdinInput` payload and a `StdinStream`
producer deliver their bytes as before, an explicit `StdioTarget.pipe()` with
no source still gives an immediately closed library pipe, naming `inherit()`
beside a source is still refused before the child starts, and pipelines are
untouched: the first stage has always read `/dev/null`. See
[A command with no input reads end-of-file](users-guide.md#a-command-with-no-input-reads-end-of-file)
for the full contract.

### A live byte handle's teardown can be bounded

`SafeCmd.start_bytes()` bounds the grace between `SIGTERM` and `SIGKILL` on
POSIX (Windows ends the child with `TerminateProcess` instead), but the reap
that follows had no ceiling: a child the kernel holds in uninterruptible sleep
keeps its reaper waiting, and the `async with` block waits with it. A caller
that owns one generation of a child at a time could not start the next until
that wait ended.

`ExecutionContext` gains a trailing `teardown_timeout` field that bounds the
_caller's_ wait. When it expires, the stop, reap, and settlement continue under
a task Cuprum retains, the overrun is reported on the `teardown_error` observe
event with `operation="reap"`, and the block returns:

<!-- tested-example: migration-bounded-teardown -->

```python
import asyncio
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="bounded-teardown")
python = sh.make(Program(sys.executable), catalogue=catalogue)
CHILD = "import time; time.sleep(30)"


async def reap_under(context: ExecutionContext) -> int:
    """Leave the block and report what the settled run produced."""
    async with await python("-c", CHILD).start_bytes(context=context) as handle:
        assert handle.result is None, "nothing settles while the block runs"
    return (await handle.wait()).exit_code


default = asyncio.run(reap_under(ExecutionContext(cancel_grace=0.2)))
bounded = asyncio.run(
    reap_under(ExecutionContext(cancel_grace=0.2, teardown_timeout=5.0))
)
# Both forms reap the child; the bounded one only adds a ceiling on the wait.
expected = {1} if sys.platform == "win32" else {-15, -9}
assert default in expected, default
assert bounded in expected, bounded
```

A run that never sets the field keeps the wait-through-cleanup contract: `None`
is the default, `RunningCommand` (`start()`) ignores the field entirely, and
the escalation to `SIGKILL` still happens if the child is unsettled when
`cancel_grace` expires, however small the bound is. One compatibility change
does apply even to a caller that never sets it, and it is listed in Table 3:
because the field is an `ExecutionContext` field, it joins the builder's
reserved keywords, so a call that passes `teardown_timeout=` to a builder as a
child flag now raises `TypeError` instead of rendering
`--teardown-timeout=...`. Pass the flag positionally instead. The one behaviour
to know before opting in is the trade: a teardown failure discovered after the
handoff is reported on the `teardown_error` event and the `cuprum.lifecycle`
log record rather than being raised from the block. See
[Bound the teardown's wait for a live byte handle](users-guide.md#bound-the-teardowns-wait-for-a-live-byte-handle)
for the full contract.

The keyword is refused with the documented `TypeError`; see
[Execution options are no longer child flags](#execution-options-are-no-longer-child-flags)
for the migration.

## Breaking changes

### Capture and echo moved to `RunOutputOptions`

In 0.1, `SafeCmd.run()` and `run_sync()` took `capture=` and `echo=` keywords.
Those keywords are gone, and passing them raises `TypeError`. Output settings
now travel together in one `RunOutputOptions` object, passed as `output=`:

<!-- tested-example: migration-run-output-options -->

```python
import io
import sys

from cuprum import ExecutionContext, Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="output-options")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('hi')")

# 0.1: command.run_sync(capture=False, echo=True)
terminal = io.StringIO()
result = command.run_sync(
    output=RunOutputOptions(capture=False, echo=True),
    context=ExecutionContext(stdout_sink=terminal),
)
assert result.stdout is None and terminal.getvalue() == "hi\n"

try:
    command.run_sync(capture=False)
except TypeError:
    pass
else:
    raise AssertionError("the 0.1 keyword should be rejected")
```

`Pipeline.run()` and `run_sync()` still accept the old keywords for now, but
emit a `DeprecationWarning`; move them to `output=` as well. `IOOptions`, an
earlier 0.2.0 name for these options, is a deprecated subclass of
`RunOutputOptions` that warns when it is constructed.

### Captured single-command results

Default `SafeCmd.run()` and `run_sync()` calls, including explicit
`output=None`, now return `CapturedResult`, whose decoded streams are always
strings. An empty stream is `""`. A type checker still sees `CommandResult` for
a call with explicit `RunOutputOptions`, because those options can disable
capture. At runtime such a call also returns a `CapturedResult` whenever both
text streams are present as decoded text, which includes a bounded capture
whose tail is still text; presence is not a promise that the output is complete.

`result.stdout or ""` was the old idiom for "the text, or nothing". It is not
wrong for every call, but it silently turns a forgotten capture request, a
spilled stream, and a genuinely empty stream into the same empty string. Choose
a policy instead of coalescing blindly:

- **Strict.** Use `result.require_captured().stdout` and `.stderr` when the
  text must be present. This returns the narrowed `CapturedResult` class and
  raises `ValueError` naming any unavailable stream, such as one whose capture
  was disabled, one an interior pipeline stage forwarded rather than captured,
  or one a `FileBackedCapture` spilled to a file. It is the right check for a
  caller that requires the text itself.
- **Deliberately lossy.** From 0.2.0, use `result.streams.stdout.value_or("")`
  when an empty string is genuinely acceptable. It substitutes only for an
  absent payload, so a real empty stream stays `""`, and it is lossy on
  purpose: a text stream spilled to a file has no inline payload and takes the
  default even though the child wrote a whole stream. A defaulted string is not
  evidence the child produced no output; read the `captures` record when that
  distinction matters. On `0.2.0b3`, which lacks `streams`, the equivalent is a
  local `result.stdout if result.stdout is not None else ""`.

Both policies narrow to text payloads and neither proves the output is
complete. A bounded capture is present and short, and its record reports the
shortfall. Neither `require_captured()` nor `require_value()` promises an
untruncated or fully retained stream.

Output access now has one interface for both families: a `CommandResult`, a
`CapturedResult`, and a `BytesCommandResult` each expose `streams`, whose
`stdout` and `stderr` offer `require_value()`, `value_or(default)`, and
`as_text(encoding=..., errors=...)`, and whose pair offers `require_values()`
and `as_text(...)`. A byte result's views carry `bytes`; project them to text
only where a diagnostic needs it, rather than turning a binary success payload
into text. See
[Read any result through one typed output interface](users-guide.md#read-any-result-through-one-typed-output-interface).

> [!NOTE]
> The `streams` interface is new in the upcoming 0.2.0 release and is **not**
> present in `0.2.0b3`. An application still pinned to `0.2.0b3` keeps the
> `require_captured()` guidance and gains `streams` when it upgrades to 0.2.0.
> The strict-versus-lossy choice holds either way; only `streams` itself is new.

`CapturedResult` is a distinct dataclass, and a `CapturedResult` never compares
equal to a `CommandResult` with the same fields. Exact type checks and equality
checks against a hand-built `CommandResult` may therefore need updating, for
explicit `RunOutputOptions` callers too; use
`isinstance(result, CommandResult)` for base-result checks. The shared
`streams` interface removes the need to branch on the concrete class just to
read a payload; keep the class checks only where the class itself is what the
caller depends on.

The example below uses `streams`, which is not in `0.2.0b3`. Install the 0.2.0
build that carries it before running the example; from a checkout of this
repository at the 0.2.0 release, `python -m pip install .` provides it. On
`0.2.0b3` the same projection is the beta3 form
`result.stdout if result.stdout is not None else ""` for a text run and a
`bytes.decode` for a byte run.

<!-- tested-example: migration-common-output-interface -->

```python
import sys

from cuprum import BytesCommandResult, CommandResult, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="output-interface")
python = sh.make(Program(sys.executable), catalogue=catalogue)


def outcome(result: CommandResult | BytesCommandResult) -> dict[str, object]:
    """Project either result family through one typed interface."""
    text = result.streams.as_text(encoding="utf-8", errors="replace")
    return {
        "exit_code": result.exit_code,
        "stdout": text.stdout.value_or(""),
        "stderr": text.stderr.value_or(""),
    }


text_run = python("-c", "print('ok')").run_sync()
byte_run = python("-c", "print('ok')").run_bytes_sync()
assert outcome(text_run) == outcome(byte_run)
assert outcome(byte_run)["stdout"] == "ok\n"

# A strict consumer that needs the text itself uses checked narrowing.
strict = python("-c", "print('strict')").run_sync().require_captured()
assert strict.stdout == "strict\n"
```

### Scopes take a `ScopeConfig`

In 0.1, `scoped()` and `CuprumContext.narrow()` took keyword arguments such as
`allowlist=` and `before_hooks=`. Both now take a single `ScopeConfig`, which
gathers the allowlist, hooks, a default timeout, environment settings, a
catalogue, and executable bindings in one value. The old keywords raise
`TypeError`.

<!-- tested-example: migration-scope-config -->

```python
import sys

from cuprum import Program, ScopeConfig, current_context, scoped

PYTHON = Program(sys.executable)
started = []

# 0.1 form: scoped() took allowlist=frozenset([PYTHON]) and before_hooks=(hook,):
with scoped(ScopeConfig(allowlist=frozenset([PYTHON]), before_hooks=(started.append,))):
    assert current_context().is_allowed(PYTHON)
    assert not current_context().is_allowed(Program("rm"))
```

When the scope only needs the programs of a catalogue, `scoped(catalogue=...)`
is shorter; see
[`sh.make` resolves the scoped catalogue](#shmake-resolves-the-scoped-catalogue).

### Disjoint nested scopes now deny everything

In 0.1, an empty allowlist meant "allow everything", including the empty
intersection produced when a nested scope allowed only programs its parent did
not. A nested scope could therefore widen its parent by accident. A nested
scope now always narrows: when the intersection is empty, nothing may run.

<!-- tested-example: migration-disjoint-scopes -->

```python
from cuprum import ForbiddenProgramError, Program, ScopeConfig, current_context, scoped

GIT, TAR = Program("git"), Program("tar")
refused = []
with scoped(ScopeConfig(allowlist=frozenset([GIT]))):
    with scoped(ScopeConfig(allowlist=frozenset([TAR]))):
        # 0.1 would have run either program here; 0.2.0 refuses both.
        for program in (GIT, TAR):
            try:
                current_context().check_allowed(program)
            except ForbiddenProgramError:
                refused.append(program)
assert refused == [GIT, TAR]
```

The default context, outside any scope, still permits every program. Code that
genuinely needs to widen a scope must say so with `allow()`, which the
[users' guide](users-guide.md#apply-a-policy) describes.

### Scope managers derive policy on entry

`scoped()` validates and stores its configuration when constructed. Each entry
derives a fresh policy from the context active at that moment, so a manager
prepared before a restriction still intersects with that restriction. This also
applies when one manager is reused sequentially, nested, or across async tasks.
Each entry must exit in last-in, first-out (LIFO) order in the context where it
was entered. An out-of-order or foreign-context exit raises `RuntimeError`
without changing the active context. Use `allow()` when code needs to widen an
active allowlist explicitly.

### Execution options are no longer child flags

Every builder keyword used to become a child `--name=value` argument, so
`python("-c", script, cwd=repo_dir)` built `--cwd=<path>` rather than changing
the child's working directory. A subprocess user's first four guesses — `cwd`,
`env`, `timeout`, and `stdin` — were all accepted and forwarded, and a tool
that ignores unknown flags ran in the wrong place with no error at all.

The builder now rejects every `ExecutionContext` field name and every
`run_sync` parameter with a `TypeError` that names the right call:

<!-- tested-example: migration-reserved-execution-options -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="reserved")
python = sh.make(Program(sys.executable), catalogue=catalogue)
try:
    python("-c", "print('unused')", cwd="/tmp")
except TypeError as exc:
    assert str(exc) == (
        "cwd is an execution option; pass ExecutionContext(cwd=...) to run_sync"
    )
else:
    raise AssertionError("cwd should not become a child flag")
```

Move the value to `run_sync`, passing `context=ExecutionContext(cwd=...)`,
`timeout=...`, or `stdin=...`. A command line that genuinely takes such a flag
still gets it positionally: `python("--cwd=<dir>")`. The rejection is narrower
than it sounds — only the exact names are reserved, so `working_dir=...` and
`stdin_file=...` continue to render as flags. See
[Execution options are not child flags](users-guide.md#execution-options-are-not-child-flags)
for the full list of reserved names.

### Builder arguments are a typed contract

`sh.make()` builders and the `build_argv` helper now accept exactly
`str | int | float | bool | pathlib.Path | os.PathLike[str]`, published as the
`ArgValue` alias. `sh.make` returns a `SafeCmdBuilder` whose signature states
that domain, so a call passing anything else is rejected by a static checker as
well as at run time.

Previously the builder stringified any object with `str()`. A list, a dict, or
an arbitrary object therefore reached the command line as its `repr` — a
silently wrong argument rather than an error. `bytes` fared worst: `b"release"`
was passed to the child as the literal text `b'release'`. Values outside
`ArgValue` now raise `TypeError` naming the offending type or value; `None`
keeps its own message.

Migrate a call that was relying on that stringification by passing text (or a
path) yourself:

<!-- tested-example: migration-typed-arguments -->

```python
from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs("echo", name="typed-arguments")
builder = sh.make(Program("echo"), catalogue=catalogue)

# A list used to become "['a', 'b']"; join it into the text you meant.
tags = ["a", "b"]
command = builder("--tags", ",".join(tags))
assert command.argv == ("--tags", "a,b")
```

Decode caller-held filesystem bytes with `os.fsdecode()` before building the
command:

<!-- tested-example: migration-bytes-arguments -->

```python
import os
import sys

from cuprum import Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="bytes-arguments")
python = sh.make(Program(sys.executable), catalogue=catalogue)
argument = os.fsdecode(b"v\xc3\xbf")
command = python("-c", "print('two words')", argument)
assert command.argv == ("-c", "print('two words')", argument)
```

`os.fsdecode()` uses the configured filesystem encoding and error handler; see
[Exactly which values are accepted](users-guide.md#exactly-which-values-are-accepted)
in the users' guide for the platform differences. Custom path-like objects are
accepted: a class defining `__fspath__` that returns text is converted with
`os.fspath()`, so it behaves exactly as a `pathlib.Path` does. Only a
`__fspath__` returning `bytes` is rejected.

### `sh.make` resolves the scoped catalogue

`scoped(catalogue=catalogue)` derives the scope's allowlist from the
catalogue's programs, and also activates the catalogue for `sh.make()`, so call
sites inside the block may drop the repeated `catalogue=` argument. Keep using
`scoped(ScopeConfig(...))` when the scope also needs hook or policy
configuration.

Review call sites that build inside a catalogue scope for a different
catalogue, or that rely on `DEFAULT_CATALOGUE` while a catalogue scope is
active: `sh.make()` now resolves the scoped catalogue and raises
`UnknownProgramError` at construction when it does not list the program. The
ready-made builders in `cuprum.builders`, such as `git_rev_parse()`, resolve
the same way, so inside a catalogue scope that catalogue must list the tool.
Pass an explicit `catalogue=` argument where a different catalogue is the
intent. The two enforcement points are described under
[Two enforcement points](users-guide.md#two-enforcement-points).

### Construct `ExecutionContext` by keyword

`ExecutionContext` gained fields, and two of them, `native_pump_cleanup_grace`
and `timeout`, sit straight after `cancel_grace`. A call that passed four or
more positional arguments, such as `ExecutionContext(env, cwd, 0.5, sink)`, now
puts the fourth into a different field. Name every argument instead:
`ExecutionContext(env=env, cwd=cwd, cancel_grace=0.5, stdout_sink=sink)`.

### Observe hooks see new event phases

An observe hook registered with `sh.observe()` receives every `ExecEvent`. In
0.1 the phases were `plan`, `start`, `stdout`, `stderr`, and `exit`. 0.2.0 adds
`stdin`, `stdin_error`, `stdio_error`, `timeout`, `teardown_error`,
`capture_eof_grace_expired`, `pipeline_fail_fast`, `group_teardown`, and
`settled`. A hook that matches exhaustively on `ExecEvent.phase` and raises on
an unknown value now fails the run, because Cuprum re-raises observe-hook
failures. Give such hooks a default arm:

<!-- tested-example: migration-exhaustive-hook -->

```python
import sys

from cuprum import ExecEvent, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="phases")
python = sh.make(Program(sys.executable), catalogue=catalogue)
outcomes = []


def hook(event: ExecEvent) -> None:
    match event.phase:
        case "settled":
            outcomes.append(event.terminal_outcome)
        case _:
            pass  # Phases this hook does not track, including future ones.


with sh.observe(hook):
    python("-c", "pass").run_sync()
assert [outcome.value for outcome in outcomes] == ["exit_zero"]
```

`settled` is the one most hooks will want. It is emitted once for each
execution whose `plan` event began observation, including spawn failure,
timeout, cancellation, and other errors. `terminal_outcome` is one of
`exit_zero`, `exit_nonzero`, `timeout`, `cancelled`, or `error`. The event
reuses the plan's `exec_id`. It includes a `pid` and `exit_code` only when
those child details are known; a spawn failure has neither, and no exception
text is included. Catalogue and allowlist validation still happen before
observation and produce no lifecycle events. `exit` remains the event for
actual child status and resource data.

`group_teardown` reports a teardown outcome Cuprum could not resolve, such as a
signal the kernel refused; see
[Cleanup diagnostics](users-guide.md#cleanup-diagnostics). `stdio_error`
reports a failed standard-stream step, such as a stdin producer that raised,
alongside the exception the caller receives. See
[structured execution events in the users' guide](users-guide.md#structured-execution-events)
for every phase and field.

### Metrics count failures from the settled event

The bundled adapters now use `settled` rather than `exit` for terminal
accounting. In `MetricsHook`, `cuprum_failures_total` and
`cuprum_duration_seconds` are recorded from `settled`, so
`cuprum_failures_total` now counts every outcome except `exit_zero` — a
timeout, a cancellation, and a spawn failure included — where 0.1 counted only
a non-zero exit. `cuprum_failures_total` and `cuprum_executions_total` also
carry `env_mode` and `capture_mode` labels. `TracingHook` closes its spans on
`settled`. Review dashboards and alerts built on these series; the
[metrics adapter reference](users-guide.md#metrics-adapter) lists them all.

### Import `ExecHook` from `cuprum`

The `cuprum.context.ExecHook` re-export has been removed. Import `ExecHook` from
`cuprum` or from its definition site, `cuprum.events`. Only the import path
changes, not the hook signature or registration behaviour.

### Echo is bounded and no longer fails on encoding

Two echo behaviours changed. Captured output is unaffected by either.

- Each echoed line is limited to 64 KiB by default, and longer lines are cut
  with a truncation marker. Pass `RunOutputOptions(max_echo_line_bytes=None)`
  for the 0.1 unbounded echo.
- A text-only sink that cannot encode the child's output, such as a Windows
  CP1252 console receiving UTF-8, no longer raises `UnicodeEncodeError` out of
  the run. Echo stops for that stream, capture completes, a warning is logged,
  and the result records the fallback; see
  [Echo-fallback diagnostics](#echo-fallback-diagnostics).

### Smaller changes

- `ProgramCatalogue.visible_settings` is now a property. The callable spelling
  `visible_settings()` still works during the migration period, but prefer
  attribute access.
- `CommandResult` now lives in `cuprum.sh.results` and `Pipeline` in
  `cuprum.sh.pipeline`. Both remain importable from `cuprum` and `cuprum.sh`,
  which are the supported paths.
- `SafeCmdBuilder` is now a protocol rather than a `Callable[..., SafeCmd]`
  alias.
- Cuprum now ships a `py.typed` marker, so type checkers read its annotations.
  A downstream type check may report errors it could not see before.

## New in 0.2.0

The features below are opt-in for an application coming from 0.1: one that does
not use them behaves as it did. A few of them changed a default between betas;
the two beta sections above list those. Several features are large enough that
the users' guide teaches them from the start:

- Deadlines with `timeout=` and input with `StdinInput`; see
  [Supply input, environment, and a deadline](users-guide.md#supply-input-environment-and-a-deadline).
- Concurrent execution with `run_concurrent()`; see
  [Run commands concurrently](users-guide.md#run-commands-concurrently).
- Validated builders for git, rsync, and tar in `cuprum.builders`; see
  [Wrap commands in project builders](users-guide.md#wrap-commands-in-project-builders).
- An opt-in shutdown guard, `cuprum.install_exit_status_guard()`, that
  preserves the exit status through a closed output pipe; see
  [Preserve the exit status through a closed pipe](users-guide.md#preserve-the-exit-status-through-a-closed-pipe).
- Live byte streams from a running child with `SafeCmd.start_bytes()`, and
  `RunningBytesCommand.drain()` for concurrent live consumption; see
  [Consume output from a running child as bytes](users-guide.md#consume-output-from-a-running-child-as-bytes).
- Detached launch with `launch_detached()`, for a worker that must outlive the
  script that started it; see
  [Launch a detached command](users-guide.md#launch-a-detached-command).

The sections that follow cover the remaining additions.

### Configured timeouts include post-exit work

A configured `timeout=` now bounds the work after the direct child exits as
well as the wait for that child. This includes reconciling a direct run's stdin
writer, draining `SafeCmd.lines()` output (including time spent under consumer
backpressure), and collecting pipeline output. A descendant that inherited a
pipe can no longer keep one of these runs open past its deadline. Expiry raises
`TimeoutExpired`; output already captured, and lines already delivered, are
preserved.

Cleanup can extend the run beyond its deadline by the documented allowances:
`cancel_grace` (0.5 s by default), the 0.25 s capture EOF window once per
capturing run, and up to 1.25 s to settle a stdin writer when the run has stdin
data: a 0.5 s pipe close, two 0.25 s producer-finalization windows, and a 0.25
s scheduling grace. An `OWN_GROUP` command, `lines()` run, or pipeline can also
use up to one second after forcibly killing the group for settlement.
`OWN_GROUP` permits Cuprum to reclaim descendants in the owned group; under
`INHERIT`, only the direct child may be signalled. A pipeline starts its
timeout budget when output collection begins, after stage spawn. With
`timeout=None`, there is no run deadline or timeout expiry, as before; the
direct run's stdin writer still uses its shared settle window.

### Single-project catalogue construction

`ProjectSettings.documentation_locations` and `noise_rules` now default to
empty tuples. Callers whose project has no documentation references or output
noise rules can omit both fields:

<!-- tested-example: migration-catalogue -->

```python
from cuprum import Program
from cuprum.catalogue import ProgramCatalogue, ProjectSettings

settings = ProjectSettings(name="rust-test-gates", programs=(Program("cargo"),))
catalogue = ProgramCatalogue.from_project(settings)
assert catalogue.lookup(Program("cargo")).project_name == "rust-test-gates"
```

Callers with project metadata can continue to pass `documentation_locations=`
and `noise_rules=` explicitly. When a complete `ProjectSettings` is already
available, `from_project()` removes the repeated
`ProgramCatalogue(projects=(settings,))` wrapper; existing catalogue
construction remains compatible. `ProgramCatalogue.from_programs()` builds a
single-project catalogue straight from programs, as the users' guide examples
do.

### Line-level output observation

`SafeCmd.lines()` and the `RunOutputOptions.on_line` callback observe decoded
stdout and stderr lines as they arrive. Existing callers using `SafeCmd.run()`
or pipeline execution require no changes.

`SafeCmd.lines()` yields `LineEvent` values with the stream name, decoded text,
and monotonic arrival time. Its `LineStream.result` attribute exposes the
completed `CommandResult`. `RunOutputOptions.on_line` delivers the same event
payload synchronously during `run()` for callers that do not need an async
iterator. Capture and echo remain independent of line observation, including
when both are disabled.

For pipelines, line observation covers the final stage's stdout and every
stage's stderr. The stdout of an interior stage feeds the next stage and is
therefore not emitted as a line event. See the
[line-level output section in the users' guide](users-guide.md#line-level-output)
for ordering, timestamps, teardown, and capture/echo details.

Line observation now retains at most 64 Ki decoded characters for an
unterminated line by default. Longer lines are delivered as bounded fragments to
`SafeCmd.lines()`, `RunOutputOptions.on_line`, and pipeline line callbacks;
captured output remains complete. `RunOutputOptions.max_line_chars` is a
keyword-only positive integer option for choosing another limit. Pass
`max_line_chars=None` to restore unbounded retention. Both `max_line_chars` and
`max_echo_line_bytes` also accept `None`. A non-integer, including `bool`,
raises `TypeError`; zero or a negative integer raises `ValueError`.

### Owned running-command handle

`SafeCmd.start()` returns a `RunningCommand` handle rather than a
`CommandResult`. The addition is opt-in: `run()`, `run_sync()`, and `lines()`
keep owning their child from start to finish.

The handle owns the child's lifetime. Leaving the handle's `async with` block
settles the run on every exit and stops a still-running child down the same
`SIGTERM`, cancel-grace, and `SIGKILL` path a cancelled `run()` takes. Capture
is always on for a handle, so a stopped child still reports the output it
produced. A `timeout` passed to `start()` is the default deadline for each
`wait()` on that handle rather than a limit on the child's life, because the
clock a timeout is measured against starts at the wait that asks for one.

The handle exposes `wait()`, `signal()`, `terminate()`, and `kill()`. `wait()`
awaits the outcome, which is also readable from `result` once the handle has
settled. `terminate()` stops the child with `SIGTERM` and the cancel grace
before `SIGKILL`; `kill()` compels it with `SIGKILL` alone; both are no-ops on
an already-exited child. `signal()` delivers one POSIX signal without settling
the run. Every caller shares the one settlement, so a later `wait()` reports
the same recorded result rather than starting the run again.

`signal()` has two refusals, because the remedy differs:

- `SignalAfterExitError` means the child has already exited: treat the
  recorded outcome as the command's ending.
- `UnsupportedSignalError` means the platform has no route to a caller-named
  signal; use `terminate()` or `kill()`, which use the platform's own signals.

For a worked example, the wait deadline, and both refusals, see
[hold a running child](users-guide.md#hold-a-running-child-and-decide-when-to-stop-it)
in the users' guide.

### Control observation

Control actions on a running child — `signal()`, `terminate()`, and `kill()` on
a `RunningCommand` — can be observed separately from the command lifecycle.
Register a hook with `observe_control()` to receive a `ControlEvent` for each
one, recording whether the child complied, had to be killed, or the request was
refused; nothing is observed unless a hook is registered. The
`cuprum.adapters.control_metrics` module counts these events. See
[Other observation channels](users-guide.md#other-observation-channels).

### Byte-exact capture

`SafeCmd.run_bytes()` and `Pipeline.run_bytes()`, with `run_bytes_sync()`
counterparts, return the child's output undecoded. These entry points are
additive: `run()` and `run_sync()` keep decoding by default and keep returning
`CommandResult` and `PipelineResult`.

A byte run is the same run in a different result mode. It accepts the same
`output`, `timeout`, and `context` arguments (plus `stdin` for a single
command) and returns `BytesCommandResult` or `BytesPipelineResult`, whose
output fields are `bytes | None` rather than `str | None`. Each stage of a
`BytesPipelineResult` is a `BytesCommandResult`. All measurement fields — `pid`,
`started_at`, `duration`, `max_rss_bytes`, `user_cpu_seconds`,
`system_cpu_seconds`, and `relay_fallbacks` — are unchanged, so nothing is lost
by capturing exactly. `BytesCommandResult` carries the same `captures` records
as `CommandResult`, and `BytesPipelineResult.captures` reads the final stage's,
because a byte payload alone cannot show that a policy bounded, spilled, or
failed to retain it.

Two behaviours are worth noting before adopting it:

- `RunOutputOptions.on_line` is rejected with `ValueError` before the child is
  spawned. The capture is byte-exact, so a callback carrying decoded text would
  contradict it. Structured observation registered with `sh.observe()` is
  unaffected and still receives decoded lines.
- A timeout still raises `TimeoutExpired` and still carries the partial output
  read so far, in the same field, as bytes rather than text. An external
  cancellation still re-raises `asyncio.CancelledError` rather than being
  converted into a timeout.

A byte-exact run's line observation and echo render a _view_ of the child's
bytes rather than reporting them. Undecodable input is replaced in those views
rather than left to raise, so an ambient `sh.observe()` hook cannot end a
`run_bytes()` from the read loop and cost it the bytes it had already captured.
This is the one place `ExecutionContext.errors` does not reach, and it is
scoped to the byte-exact mode. Text mode keeps its policy: `run()`,
`run_sync()`, and `SafeCmd.lines()` under `errors="strict"` still raise
`UnicodeDecodeError` on undecodable output.

Callers who previously worked around decoding by round-tripping through a
surrogate encoding can now drop it and request the byte mode directly. See the
[binary output section in the users' guide](users-guide.md#binary-output) for
the full contract and a worked example.

### Executable bindings

`bind_executable()` separates a program's catalogue identity from the file that
runs. A caller that binds nothing keeps running each catalogued program under
its own name, and the new `resolved_path` field is `None` on every `ExecEvent`
and `CommandResult`.

Before, the only way to run a pinned path was to register the path _as_ the
program, which made that path the catalogue identity, the policy key, and the
telemetry label. Now the binding is a scope and the identity is untouched:

<!-- tested-example: migration-executable-bindings -->

```python
import sys

from cuprum import Program, ProgramCatalogue, ScopeConfig, bind_executable, scoped, sh

PYTHON = Program("python")
catalogue = ProgramCatalogue.from_programs(PYTHON, name="migration-bindings")
python = sh.make(PYTHON, catalogue=catalogue)

with (
    scoped(ScopeConfig(allowlist=frozenset([PYTHON]))),
    bind_executable(PYTHON, sys.executable),
):
    result = python("-c", "import sys; sys.stdout.write(sys.executable)").run_sync()
    assert result.program == PYTHON, "the catalogue identity is preserved"
    assert result.resolved_path == sys.executable, "the bound path ran instead"
```

A binding does not grant permission. If a caller's program is inside the
allowlist it runs; if it is outside, it is refused with
`ForbiddenProgramError`, and the binding's resolver is never called for it.
Nested scopes override one program at a time and leave sibling bindings intact,
so introducing a binding cannot silently change what a neighbouring scope runs.

A resolver must return a `str`; anything else is rejected, which keeps `None`
meaning only "no binding". At an execution boundary, any resolver failure — a
wrong return type, a virtual environment that was never created, a toolchain
that is not installed — surfaces as `ExecutableResolutionError` (a
`RuntimeError`), naming the logical program with the original exception chained
as `__cause__`. Import it from `cuprum`, together with `UnknownProgramError` and
`ForbiddenProgramError` when a caller classifies preparation failures in one
place; `cuprum.sh` re-exports it too, and `cuprum.executable_binding` still
exports it. Callers migrating a hand-rolled resolver should note that a
`FileNotFoundError` raised inside one no longer escapes as itself. A malformed
path is rejected when the binding is made, with
`InvalidExecutableBindingError`, a `ValueError`.

Two limits apply. Path validation is advisory — construction rejects malformed
paths, but the file at the bound path may be replaced between the check and the
`exec`, so filesystem ownership, write permissions, and read-only deployment
remain the operator's responsibility. And `resolved_path` is a _string_ the run
reports, not a hash or a descriptor: it names the executable that was started,
but it does not attest to the bytes at that path. See
[§5.1.2 of the design document](cuprum-design.md#512-executable-bindings) for
the full boundary.

### Environment policies

`EnvMode`, `UNSET`, and the `env_mode` fields on `ScopeConfig`,
`CuprumContext`, and `ExecutionContext` are opt-in; import `EnvMode` and
`UNSET` from `cuprum.context`. Existing callers keep the environment-overlay
behaviour and require no changes. Use `EnvMode.REPLACE` only where a child must
receive an explicitly supplied environment, and use `UNSET` to remove an
inherited variable from an overlay. See
[Choose how a child environment is composed](users-guide.md#choose-how-a-child-environment-is-composed).

Scoped `env(...)` overlays, which are also new in 0.2.0, resolve against the
live `os.environ` when each child is spawned, not against a snapshot taken when
the scope began. Pass an explicit value through the overlay or
`ExecutionContext.env` where a child must not see a later change.

### `CommandResult` execution measurements

`CommandResult` now exposes `started_at` as a wall-clock timestamp and
`duration` as elapsed monotonic seconds. The fields default to `0.0`, so code
that constructs a result with the existing six positional arguments remains
compatible. Results returned by command execution include measured values.

On Linux and macOS, a direct command's sole child-reap owner uses `wait4` to
obtain that child's user CPU time, system CPU time, and maximum RSS. Linux
`ru_maxrss` is converted from KiB to bytes; macOS reports bytes directly. RSS
is not calculated by subtracting process-global `RUSAGE_CHILDREN` snapshots. On
platforms without the child-specific wait interface, CPU fields may use the
aggregate POSIX fallback and are approximate when commands run concurrently;
maximum RSS is unavailable. Windows and platforms without child-resource
accounting return `None` for all three resource fields. Pipeline stages also
return `None` for all resource fields because concurrent child reaping cannot
attribute usage safely to an individual stage.

Consumers that serialize or display these optional fields should preserve
`None` as unavailable and should treat `user_cpu_seconds` and
`system_cpu_seconds` as approximate when the aggregate fallback is in use.

### Echo-fallback diagnostics

`CommandResult` exposes handled text-sink echo failures through its
`relay_fallbacks` tuple. Each `RelayFallback` contains the affected stream and
a closed error category, so consumers can count or report per-command fallbacks
without parsing log messages. The category is `unicode_encode` or `broken_pipe`
for a sink that failed, and `dropped`, `undelivered`, or `delivery_error` for
output that a `BoundedDelivery` could not hand over. Pipeline stage results
expose the records owned by that stage, with stdout records before stderr
records.

The field is trailing and defaults to `()`, so existing six-argument positional
construction and existing keyword construction remain compatible. Commands that
time out or are cancelled do not produce a result-level diagnostics tuple;
their already-emitted echo events remain available through `observe_echo`. The
warning, echo event, and result record carry only bounded categorical values
and never include output, sink details, exception objects, or command arguments.

### Opt-in broken-pipe policy for echoed output

A presentation sink whose destination closes under the run raises
`BrokenPipeError` from the echo drain. `RunOutputOptions.broken_pipe_policy`
defaults to `BrokenPipePolicy.STRICT`, which propagates the error and aborts
the run, so an application that does not opt in behaves as before.

To adopt the policy, name it on the run's output options:

<!-- tested-example: migration-broken-pipe -->

```python
import sys

from cuprum import (
    BrokenPipePolicy,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    sh,
)

catalogue = ProgramCatalogue.from_programs(sys.executable, name="broken-pipe")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('hello')")
options = RunOutputOptions(broken_pipe_policy=BrokenPipePolicy.BEST_EFFORT)
assert options.broken_pipe_policy is BrokenPipePolicy.BEST_EFFORT
result = command.run_sync(output=options)
assert result.ok and result.stdout == "hello\n"
```

Under best-effort, a `BrokenPipeError` from a presentation sink disables echo
for the affected stream only, while capture, line observation, child reaping,
and result diagnostics continue: the command still returns a result, and that
result's `relay_fallbacks` names the `broken_pipe` category. Only
`BrokenPipeError` is affected; any other sink `OSError` still propagates under
both policies. `BrokenPipePolicy` is exported from the package root next to
`RunOutputOptions`.

### Idle heartbeat for quiet children

`RunOutputOptions.idle_after` defaults to `None`, so the heartbeat is off by
default: a run with no interval creates no timer and no watchdog task. When set,
`idle_after` is a strictly positive, finite number of seconds of silence on
the monitored streams before a notification is due. Further notifications
repeat once per further interval of silence, and any non-empty read on a
monitored stream resets the timer.

To adopt the heartbeat, set the interval on the run's output options:

<!-- tested-example: migration-idle -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="idle")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('done')")
result = command.run_sync(output=RunOutputOptions(idle_after=30.0))
assert result.ok and result.stdout == "done\n"
```

By default, the built-in renderer writes one flushed, newline-terminated,
at-most-512-byte, ASCII-safe line to `ExecutionContext.stderr_sink`, falling
back to `sys.stderr`, for example
`[cuprum] still running cargo (idle 30s, total 4m10s)`. That line is never
written into captured stdout or stderr, into child-output line observers, or
into the activity tracker. The heartbeat is an observation only: it reports the
absence of observed output, and never diagnoses a deadlock, terminates a
process, or extends a timeout.

A pipeline uses one aggregate clock over the parent's outward-facing output:
the final stage's stdout and every stage's stderr. Inter-stage transfers do not
reset it, and its line is labelled `pipeline output idle`.

`on_idle(elapsed_total, elapsed_idle)` replaces the built-in renderer rather
than joining it. It is called synchronously on the run's own event loop, so it
must not block. Without bounded delivery, the built-in renderer's sink write
and flush run on that same loop, so a blocking operation delays stream reads,
timeout handling, and cancellation. Setting `delivery=BoundedDelivery(...)` on
`RunOutputOptions` is the supported built-in alternative to hand-rolling a
queue for blocking output destinations. It applies to echoed child output and
the built-in idle renderer; it does not move a caller's `on_idle` callback off
the loop.

<!-- tested-example: migration-queue-sink -->

```python
import queue


class QueueSink:
    """Feed a queue that something off the run's loop drains."""

    def __init__(self, pending: queue.Queue[str]) -> None:
        self._pending = pending

    def write(self, text: str) -> None:
        self._pending.put_nowait(text)

    def flush(self) -> None:
        pass


pending: queue.Queue[str] = queue.Queue()
sink = QueueSink(pending)
sink.write("ready")
sink.flush()
assert pending.get_nowait() == "ready"
```

This sketch remains useful when an application needs its own queue policy. For
the common case, prefer the built-in mode, which supplies a byte bound,
drop-and-report saturation, shared stdout/stderr ordering, and bounded shutdown
handling without requiring each caller to implement those rules.

A separate asyncio task is not enough because draining that queue still runs on
the run's own loop. An ordinary exception from the callback, or a failed
synchronous diagnostic write when bounded delivery is not selected, disables
further notifications for that run, emits one sanitized warning, and leaves the
child's exit status and captured output untouched. With bounded delivery, a
worker write or flush failure is instead reported as `DELIVERY_ERROR`. The
non-suppression guarantee applies to callbacks and synchronous diagnostic
writes. With bounded delivery, any `BaseException` raised by a worker sink
write or flush, including `KeyboardInterrupt` and `SystemExit`, is contained in
the worker and reported as `DELIVERY_ERROR`; it is not propagated to the run
caller.

#### Structured idle observation

For structured observations, register a synchronous hook with
`cuprum.idle_observation.observe_idle`. Each due heartbeat delivers an immutable
`IdleEvent` with the scope, elapsed durations and, for a single command, its
execution ID. Pipeline events describe aggregate parent-side reads and have no
single execution ID. Registration is opt-in and does not enable heartbeats. Set
`RunOutputOptions.idle_after` as well. Observer failures are isolated from the
command result. `cuprum.adapters.idle.IdleMetricsHook` records heartbeats with
a bounded scope label, while `IdleTracingHook` adds a `cuprum.idle` event to a
caller-owned span. See the
[quiet-children guide](users-guide.md#quiet-children) for usage and the
[idle observation design](cuprum-design.md#74-tee-and-output-observation) and
[ADR-039](adrs/adr-0039-isolate-structured-idle-observation.md) for the design
rationale.

### Opt-in presentation sink

`cuprum.sinks.GitHubActionsSink` frames a run's echoed output in a GitHub
Actions collapsible log group and turns a failed run into one `::error::`
annotation. Nothing is framed unless a sink is passed, and capture, success
semantics, and the returned result are unchanged.

To adopt the sink, pass it through `RunOutputOptions` on the `SafeCmd` or
`Pipeline` to be framed:

<!-- tested-example: migration-actions-sink -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="actions")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('hello')")
result = command.run_sync(
    output=RunOutputOptions(echo=True, sink=GitHubActionsSink()),
)
assert result.ok and result.stdout == "hello\n"
```

`GitHubActionsSink` activates automatically when the parent process runs on
GitHub Actions, which is when `GITHUB_ACTIONS` holds the runner's value `true`.
For local reproduction of CI framing, or on a non-standard runner that does not
export the variable, pass `force=True` to activate the sink deliberately.

Single-command groups now default to the bounded `"<project>: <program>"` run
label; pipeline groups continue to use `pipeline`. A caller-provided `title=`
wins, while `argv_title=True` opts into a plain space-joined program and
argument list. The group header is written before the child starts, regardless
of echo or capture settings, so an argv title sends every argument to the
workflow log. Caller-provided titles and project and program names also enter
that log. Workflow-command escaping is not redaction; see the
[GitHub Actions presentation section](users-guide.md#present-output-in-github-actions)
for the disclosure details and redaction options.

### Group and annotate flags

Two flags on `RunOutputOptions` reach the same framing without constructing a
sink, for callers who want collapsible groups and failure annotations and
nothing else:

<!-- tested-example: migration-group-annotate -->

```python
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh
from cuprum.sinks import GitHubActionsSink

catalogue = ProgramCatalogue.from_programs(sys.executable, name="migration-flags")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('hello')")
options = RunOutputOptions(echo=True, group=True, annotate_failure=True)
assert isinstance(options.sink, GitHubActionsSink)
result = command.run_sync(output=options)
assert result.ok and result.stdout == "hello\n"
```

Both flags default to `False`, and unflagged output is byte-for-byte what it
was. `group=True` frames the run in a `::group::` / `::endgroup::` pair with a
stop-commands lease; a pipeline emits one group for the whole pipeline, matching
`GitHubActionsSink`. The two flags are independent: `annotate_failure=True`
alone emits the single `::error::` annotation on a non-zero exit, timeout, or
error and frames no group. An explicit `sink=` takes precedence and makes both
flags no-ops, so a shared options object carrying `group=True` never displaces
a sink chosen at the call site.

The flags synthesize a `GitHubActionsSink`, so they inherit its activation
gate: they take effect only when the parent process runs on GitHub Actions
(`GITHUB_ACTIONS == "true"`), and a run outside that environment behaves as if
they were absent. Passing anything but a `bool` for either flag raises
`ValueError`. Capture, echo destinations, exit codes, and the returned
`CommandResult` are unchanged in every case. The flags are a spelling of the
adapter decision in
[ADR-013](adrs/adr-0013-opt-in-github-actions-presentation-sink.md), which
records why they construct the sink instead of teaching the execution layer
workflow commands. For custom destinations and titles, and deliberate local
activation, see the
[GitHub Actions presentation section](users-guide.md#present-output-in-github-actions)
in the users' guide, which covers the
[group and annotate flags](users-guide.md#group-and-annotate-flags) and
[direct sink configuration](users-guide.md#configure-the-sink-directly).

### Opt-in redaction for telemetry projections

Structured logging and tracing export the argument vector, and events can carry
environment values and output. To keep known secrets out of those exports,
build a `RedactionPolicy` from `cuprum.redaction` with the literal strings and
regular expressions to mask, and pass it as `redaction=policy` to each
exporting adapter: `structured_logging_hook()`, `tracing_hook()`,
`logging_hook()`, and `GitHubActionsSink`. Wrap any other observer with
`redacting_hook(observer, policy)`.

Nothing changes for an application that does not opt in. Redaction alters only
what is exported, never the command, its environment, or the captured result,
and a failing rule raises `RedactionError` rather than exporting raw text. See
[Keep secrets out of telemetry](users-guide.md#keep-secrets-out-of-telemetry)
for an example and the full rules.

### Opt-in process-group ownership

Cuprum terminates the process it spawns, but only that process. When the child
spawns descendants of its own, they are not signalled, and they can hold
inherited pipe descriptors open after the child is reaped — the case a timeout
most often creates, because the work a wedged command is waiting on is usually
a grandchild.

`ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)` is an opt-in
policy for that. It defaults to `ProcessGroupPolicy.INHERIT`, which tears down
only the direct child, so a run that does not opt in behaves as before.

To adopt the policy, name it on the run's execution context:

<!-- tested-example: migration-process-group -->

```python
import sys

from cuprum import ExecutionContext, ProcessGroupPolicy, Program, ProgramCatalogue, sh

catalogue = ProgramCatalogue.from_programs(sys.executable, name="process-group")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import os, sys; print(os.getpgrp() == os.getpid())"
)
owned = ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)
assert owned.process_group is ProcessGroupPolicy.OWN_GROUP
assert command.run_sync(context=owned).stdout == "True\n"
# The default is unchanged: a run that says nothing keeps the caller's group.
assert ExecutionContext().process_group is ProcessGroupPolicy.INHERIT
```

Under `OWN_GROUP` the child becomes the leader of a new session and process
group, so its process-group identifier is its own PID. Teardown signals that
group, which reaches the child's descendants as well as the child itself. Under
`INHERIT` the child remains in the caller's group and teardown signals the
child alone, as it always has.

Session leadership also detaches the child from the controlling terminal. An
application that opts in should expect a terminal interrupt (`SIGINT`) or
`SIGHUP` to stop at the run rather than reach the child, and a child that opens
`/dev/tty` to fail for want of one. Under `INHERIT` the terminal still reaches
the child, so this is part of what the opt-in trades away rather than a
behaviour change to migrate around.

The guarantee is bounded, and the bound is worth stating plainly rather than
burying: a descendant that calls `setsid()` or `setpgid()` leaves the group
deliberately, and nothing here can reach it. Containment of that kind needs a
supervisor, a cgroup, or a container, which belongs to the caller rather than
to a command runner. Ancestors and siblings are outside the group for the same
reason.

`OWN_GROUP` is rejected with `ValueError` at spawn on Windows, which has no
POSIX process groups. The nearest equivalent, a Job Object, cannot be assigned
atomically with process creation, so containment there could begin only after
the child had a chance to spawn a descendant. Refusing is honest; accepting the
option and providing no containment would not be. `INHERIT` works on every
platform, and is the default there as everywhere else.

`ProcessGroupPolicy` is exported from the package root next to
`ExecutionContext`, so an existing import line such as
`from cuprum import ExecutionContext, sh` only needs `ProcessGroupPolicy` added
to it. The decision and its alternatives are recorded in
[ADR-021](adrs/adr-0021-process-group-ownership.md).

### Startup reclaim diagnostics

A run that fails during the setup which follows its spawn — a `start` observe
hook raising, a stream consumer failing to start, or the stdin writer failing —
now reclaims the child before it re-raises. The child is stopped and reaped,
whatever tasks the setup had already started are cancelled and gathered, stdin
is closed, the output pipes are discarded and their transports released, and
any capture spill file the run had opened is removed. The caller still receives
the original exception, so no code needs to change to get this; before the fix
the child was left running with nothing owning it.

The line iterator takes the same route when the builder that starts its tasks
fails partway: the tasks it had already started are cancelled and settled, and
the child is stopped and reaped before the builder's error propagates. Its
post-build path, and `start()`, still stop and reap the child without closing
an output transport, so a descendant that escaped the process group can hold
the parent's descriptor open there.

The reclaim reports rather than hides a cleanup step that itself fails. Each
failure emits a `teardown_error` observe event whose bounded `operation` is one
of `terminate`, `task_settle`, `stdin_close`, `output_discard`,
`transport_close`, or `capture_cleanup`, and writes a matching `cuprum.reclaim`
log record. Applications that already consume these signals should expect two
differences. First, `teardown_error` can now fire more than once for one
execution — once per failed reclaim step — whereas a stream `drain` failure
still fires at most once. Second, `cuprum_teardown_errors_total` previously
counted only consumer drain failures; it now carries, besides the `program` and
`project` labels it already had, an `operation` label naming the step that
failed. A drain failure is labelled `drain`, and the reclaim steps use the
values listed above. A value the metrics adapter does not recognize folds to
`unknown`, so the label stays low-cardinality, which also means a dashboard
grouped by `operation` gains an `unknown` series if a future step is not added
to the bounded set.

Update any collector, dashboard, or alert that reads this counter. A query that
assumed one series per `program` and `project` now sees one series for each
`operation` within them. To keep the previous drain-only total, filter on
`operation="drain"`: a sum over every operation also includes the reclaim
steps, which the previous counter never counted. Grouping by `operation` gives
the breakdown, and filtering is how a query that cares about one step keeps its
scope. The reclaim's own events carry the same `exec_id` as the rest of the
execution, so existing correlation keeps working.

### Aggregate Python stream-operation observation

An opt-in observation channel reports completed operations in the pure-Python
stream paths. No observer or metric is installed unless the application
registers one with `observe_stream_operation`.

To adopt the channel, register a synchronous hook around the command or
pipeline scope that should be observed:

<!-- tested-example: migration-stream-metrics -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.adapters.metrics_adapter import InMemoryMetrics
from cuprum.adapters.stream_metrics import stream_operation_metrics_hook
from cuprum.stream_observation import observe_stream_operation

metrics = InMemoryMetrics()
catalogue = ProgramCatalogue.from_programs(sys.executable, name="metrics")
command = sh.make(Program(sys.executable), catalogue=catalogue)("-c", "print('hello')")
with observe_stream_operation(stream_operation_metrics_hook(metrics)):
    result = command.run_sync()
assert result.ok and result.stdout == "hello\n"
```

The hook receives one aggregate `StreamOperationEvent` for each completed
stream drain or pipeline transfer. Events include the closed operation and
outcome values, total bytes consumed, completed reader-operation count
(including EOF), monotonic duration, and any safely available existing
execution correlation. No event is emitted per read or per chunk.

The optional metrics adapter records byte and reader-operation counters and a
duration histogram. It uses only the closed `operation` and `outcome` labels;
payloads, read sizes, paths, process identifiers, and exception text are not
labels. Observer and collector failures are logged and suppressed, so enabling
observation does not change command or pipeline execution behaviour.

A native Rust hop now reports a third operation value, `native_hop_settle`, for
the bounded post-close window the coordinator runs after its worker has
settled. It is not a `pipeline_transfer`: the Rust worker wrote the hop's
bytes, so the transfer is not the coordinator's to report. An exhaustive
handler or dashboard over `StreamOperation` must add the value; a filter that
names only `stream_drain` and `pipeline_transfer` keeps its existing scope and
simply does not see the settle. The pipeline capability probe also adds
`RustPumpDeclineReason.PIPELINE_PUMP_UNAVAILABLE`,
`RustPumpDeclineReason.NATIVE_LOAD_FAILED`, and
`RustPumpHandoffOutcome.PREFIX_DOWNSTREAM_CLOSED`; exhaustive handlers over
either enum must account for all three new values.

The registration is context-local. Remove the registration by leaving its
context manager or calling `detach()` on the returned handle. The existing
`ExecEvent` observation API is unchanged.

### Pump hand-off hold events and settlement outcomes

The pump observation channel gains a `handoff_hold` phase and two settlement
outcomes. No event is emitted unless an application registers an `observe_pump`
hook.

- `handoff_hold` reports the window in which a hop holds its acquired
  descriptor pair: `PumpEvent.held_delta` is `1` after acquisition and before
  the buffered drain, and `-1` when the hold ends. `held_delta` is appended
  after every existing `PumpEvent` field, so a caller constructing the public
  dataclass positionally keeps its existing argument order.
- `drain_failed`, `drain_cancelled`, `hold_observer_shutdown`, and
  `submission_abandoned` join `RustPumpHandoffOutcome`. Each is counted in
  `cuprum_rust_pump_handoff_total`, so an exhaustive outcome handler or
  dashboard must add them. They keep three drain-window destinations apart:
  `drain_failed` is an error the buffered drain raised, `drain_cancelled` is
  the caller's cancellation reaching it, and `hold_observer_shutdown` is a
  shutdown signal from a hold observer raised while the acquired pair was being
  published, before the drain began. `blocking_setup_failed` already exists in
  this release's base and keeps its meaning: the hop fell back to the Python
  pump because blocking mode was unavailable.

An optional gauge, `cuprum_rust_pump_held_pairs`, reports the pairs held across
pending drains. It is set only for a collector that implements
`GaugeMetricsCollector`, and only when the hook is given a registry: construct a
`HeldPairCounterRegistry` (imported from `cuprum.adapters.pump_metrics`) at
the composition root, and pass it as the `registry` argument of every
`PumpMetricsHook` or `pump_metrics_hook` call that reports to the collector.
Every hook reporting to one collector must share one registry, so a dashboard
reads one value per collector rather than one per hook; two registries give
that collector two unrelated totals. A hook constructed without a registry
reports no gauge and registers nowhere, so constructing one has no process-wide
effect. Keep the registry bound to a caller-held name: each registration ties
it to a hook's lifetime, a registry created per call gives that collector an
unrelated total per hook, and one discarded with a hold outstanding loses the
hold, so a later release reports a count below zero instead of zero.
[Counting pump routing decisions](users-guide.md#counting-pump-routing-decisions)
binds one in its worked example.

Sharing holds for a collector without weak-reference support as well. The
registry must keep such a collector alive for as long as its entry exists,
because the object's identity is the key that keeps the entry unique. It
therefore retires the entry once the last hook reporting to the collector is
gone and nothing is still held, so a collector whose hooks have all been
released is not retained for the life of the process. A count that is still
outstanding when its last hook is collected also keeps the entry, and so the
collector, alive until some later hook settles it, because a collector that
cannot be weakly referenced gives no signal when it dies. An event delivered to
more than one hook for one collector, as a nested `observe_pump` registration
does, moves the shared total once, so the gauge counts held pairs rather than
hook deliveries; a hook that emits an event of its own while it is being called
is a separate hold and counts separately. A collector written against the
two-method `MetricsCollector` contract continues to work unchanged and is
simply skipped for gauges. An exhaustive pump observer that matches on
`PumpPhase` must add `handoff_hold`, and one that matches on
`RustPumpHandoffOutcome` must add `drain_failed`, `drain_cancelled`,
`hold_observer_shutdown`, and `submission_abandoned`; an observer that ignores
unknown values needs no change.

See
[Counting pump routing decisions](users-guide.md#counting-pump-routing-decisions)
for the full event and metric list.

### Windows raw-handle hand-off outcome

`RustPumpHandoffOutcome` gains `WINDOWS_RAW_HANDLE_REJECTED`, recorded as
`windows_raw_handle_rejected` in `cuprum_rust_pump_handoff_total`. This bounded
outcome identifies deliberate rejection when a direct native-shim caller
supplies a raw Windows handle; normal pipeline hops still fall back to the
Python pump as before. Update dashboards and exhaustive outcome handling to
include the new value.

### Streaming stdin and standard-stream redirection

Two additions cover input and output that should not pass through memory. Both
are opt-in: an application that uses neither sees no change, and `StdinInput`
works as before.

- **Streaming input:** `stdin=StdinStream(chunks=...)` feeds the child from an
  async iterable of `str` or `bytes` chunks, pulling the next chunk only after
  the previous write has drained. A producer failure terminates the child and
  raises `StdinSourceError`, with the original exception chained. See
  [Stream input from a producer](users-guide.md#stream-input-from-a-producer).
- **Redirection:** `RunOutputOptions(stdout=..., stderr=...)` takes a
  `StdioTarget` to send a stream to a file (`path()`), a descriptor the caller
  owns (`fd()`), or the parent's own stream (`inherit()`), instead of capturing
  it. Contradictory combinations, such as capture with a redirected stream or
  an inherited stdin alongside a stdin source, raise `ValueError`, and file or
  descriptor targets need a POSIX platform. See
  [Send a stream to a file or the parent](users-guide.md#send-a-stream-to-a-file-or-the-parent).

`StdinStream`, `StdinSource`, `StdinSourceError`, and `StdioTarget` are
exported from the package root. Exhaustive observe hooks also see the new
`stdio_error` phase; see
[Observe hooks see new event phases](#observe-hooks-see-new-event-phases).

`RunOutputOptions.stdout` and `.stderr` accept a `StdioTarget`, which names
where one of the child's standard streams is bound. Its four variants differ in
_ownership_, which is the contract:

- `StdioTarget.pipe()` — a library-owned pipe cuprum creates, consumes or
  writes, and closes.
- `StdioTarget.inherit()` — the parent's own stream, passed straight through.
- `StdioTarget.path(path)` — a file **cuprum owns**. Cuprum opens it
  immediately before the spawn and closes its copy in a `finally` immediately
  after, so the descriptor never outlives the run. The caller names a path and
  never manages a descriptor.
- `StdioTarget.fd(fd)` — a **borrowed** descriptor or open file object the
  caller owns. Cuprum never closes it, and a borrowed file object is flushed
  immediately before the spawn so buffered caller-side bytes reach the child.

The lifetime contract follows from that split. Cuprum closes only what it
opened: a `path` target's file is opened before the spawn and closed right
after it, while a borrowed descriptor or file object is only flushed by cuprum.
A caller who reuses one borrowed descriptor across two runs shares a single
file offset, so the second run writes wherever the first left off.

Contradictory combinations are rejected. `RunOutputOptions` refuses the
combinations whose contradiction is visible once its three targets are
assembled; the inherited-stdin rule is checked when the run is prepared,
because whether a source was also supplied is not known when the options are
built:

- A stream that capture or echo must read cannot be redirected: there is no
  parent-side pipe to read.
- One path cannot be named for both stdout and stderr: each open starts at
  offset 0, so the two streams would interleave unpredictably.
- `RunOutputOptions.stdin` accepts only `StdioTarget.pipe()` and
  `StdioTarget.inherit()`. A `path` or `fd` target is refused, because the
  input itself arrives on the run call's `stdin=` argument.
- An inherited stdin alongside a stdin source is refused: both answer where
  the child's input comes from, and honouring one would silently discard the
  other. An explicit stdin pipe alongside a source is accepted, because the
  source is written through the pipe the target names.
- `Pipeline` rejects explicit standard-stream targets on all three streams;
  redirect a single `SafeCmd` instead.

Redirection through a `path` or `fd` target needs POSIX descriptor semantics:
on a platform without them, cuprum refuses the descriptor arms rather than
opening a stream and failing to hand it over. Inheriting a stream and a
library-owned pipe are not platform-limited, so a supported combination keeps
working there.

`StdioTarget`, `StdinStream`, `StdinSource`, and `StdinSourceError` are all
exported from the package root, so an existing import line only needs the new
name added to it. For the full contract, see
[send a stream to a file or the parent](users-guide.md#send-a-stream-to-a-file-or-the-parent)
for the target vocabulary and the rules policing it, and
[supply input, environment, and a deadline](users-guide.md#supply-input-environment-and-a-deadline)
for the streaming source.

### Per-stream capture policies

Capture was a single joint switch. `capture=True` retained both streams
completely, in the parent's memory, for as long as the result was alive, and
`capture=False` retained nothing. A command that produced more output than the
caller wanted to hold had to choose between an unbounded result and no result
at all.

Cuprum 0.2.0 adds a per-stream policy. `capture_stdout` and `capture_stderr`
accept a policy, and the `capture` shorthand still sets both at once, so
existing applications need no change and a run that says nothing behaves as
before:

<!-- tested-example: migration-per-stream-capture -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.capture_policy import BoundedCapture
from cuprum.sh import RunOutputOptions

catalogue = ProgramCatalogue.from_programs(sys.executable, name="capture-policy")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('abcdefghij'); sys.stderr.write('kept')"
)
bounded = RunOutputOptions(
    capture_stdout=BoundedCapture(max_bytes=4), capture_stderr=True
)
result = command.run_sync(output=bounded)
# stdout is the retained tail; stderr is untouched by the other stream's bound.
assert result.stdout == "ghij"
assert result.stderr == "kept"

# Each stream is bounded on its own, so the two policies coexist in one run.
by_stream = {record.stream: record for record in result.captures}
assert by_stream["stdout"].policy == "bounded"
assert by_stream["stdout"].dropped_bytes == 6
assert by_stream["stderr"].policy == "full"
assert by_stream["stderr"].dropped_bytes == 0

# The default is unchanged: both streams are captured in full.
default = command.run_sync(output=RunOutputOptions())
assert default.stdout == "abcdefghij"
assert default.stderr == "kept"
```

`BoundedCapture(max_bytes=N)` keeps the last `N` **bytes** in memory. The bound
is a byte count rather than a character count, so it is what a caller can
reason about without knowing the encoding. The retained tail can therefore
begin inside a code point, and it is trimmed forwards to a boundary when the
capture is finalized; the leading bytes that trim costs are counted as dropped,
so the count stays exact.

That repair is only possible for encodings whose boundaries survive the loss of
the head: UTF-8, fixed-width UTF-16 and UTF-32, and single-byte codecs. A
multi-byte East Asian codec — Shift-JIS, EUC, GBK, Big5, the ISO-2022 families
— is refused with `ValueError` before the spawn when the capture is text, since
a trail byte separated from its lead would otherwise decode as a character the
child never wrote. Byte captures are never restricted. Use `FullCapture` or
`FileBackedCapture` if such an encoding must be read as text.

The run also reports what it dropped, on the new `captures` field of
`CommandResult` and `PipelineResult` (and of their byte-exact counterparts):

<!-- tested-example: migration-capture-metadata -->

```python
import sys

from cuprum import Program, ProgramCatalogue, sh
from cuprum.capture_policy import BoundedCapture
from cuprum.sh import RunOutputOptions

catalogue = ProgramCatalogue.from_programs(sys.executable, name="capture-metadata")
command = sh.make(Program(sys.executable), catalogue=catalogue)(
    "-c", "import sys; sys.stdout.write('abcdefghij')"
)
result = command.run_sync(
    output=RunOutputOptions(
        capture_stdout=BoundedCapture(max_bytes=4), capture_stderr=False
    )
)
(record,) = result.captures
assert (record.stream, record.policy, record.storage) == ("stdout", "bounded", "memory")
assert (record.total_bytes, record.dropped_bytes, record.truncated) == (10, 6, True)
# An uncaptured stream contributes no record at all, rather than an empty one.
assert [entry.stream for entry in result.captures] == ["stdout"]
```

A bound applies to what the result keeps. It does not shorten a pipeline
stage's output on its way to the next stage — the relay is the child's own
pipe, which the parent never reads — and it does not shorten the mirrored copy
an echo sink receives. `max_echo_line_bytes` and a capture bound are separate
limits on separate paths.

`FileBackedCapture` is the policy for a stream too large to hold: it keeps the
stream on the heap until `spill_threshold_bytes`, then moves it to a file. In
text mode the payload for a spilled stream is `None` and the record names the
file, because reading the file back would defeat the point of spilling it; in
byte mode the file is read back, so byte mode does not carry the bounded-memory
guarantee. The file is removed by the run before it returns unless
`keep_file=True` is passed, on every exit route including a timeout and a
cancellation. Set `keep_file=True` if the caller wants the file, and read
`record.owned` to know which case applies. One cancellation is the exception:
if the run stops before the initial spill's prefix is written, the file is not
the caller's yet and cleanup removes it even under `keep_file=True`.

A failure to create, write, flush, or read back the spill file does not fail
the run: it is reported on the record as `storage_failed=True` and through a
`CaptureEvent`, because a failure to _retain_ output is not a failure of the
command that produced it. If the file could not be created the stream stays in
memory and is still reported complete; if an append failed the record holds
what reached the file before the failure; if a byte-mode read-back failed the
file remains in place only when the policy sets `keep_file=True`, since the
default cleanup removes it before the run returns. A failure to remove the file
at the end of the run is absorbed silently, so that cleanup cannot replace the
caller's own timeout or cancellation.

`BoundedCapture`, `FileBackedCapture`, `FullCapture`, `CapturedStream`, and
`CapturePolicyKind` are exported from the package root and from `cuprum.sh`, as
well as from `cuprum.capture_policy`. The full field list of a capture record
is in
[Reading a stream's capture metadata](users-guide.md#reading-a-streams-capture-metadata).

### An explicit relative path never falls back to PATH

In beta3, `bind_executable(PROG, "./tool", allow_relative=True)` was documented
as selecting the file `./tool` in the run's working directory. In fact it
normalized `"./tool"` to the bare name `"tool"`, which the operating system
resolved on `PATH`. With no execution directory supplied, the run could
therefore start a _different_, `PATH`-installed executable with the same name.
The working-directory file was never run. A library whose purpose includes
explicit, safe command construction and deliberate executable substitution must
not change which executable a binding selects by accident.

An explicit relative path now either selects the file at that path or fails. It
is anchored at the execution directory when `ExecutionContext.cwd` is set, and
otherwise resolved against the inherited working directory — never on `PATH`.
An absent, directory, or non-executable target fails through the ordinary
launch error (`FileNotFoundError` or `PermissionError`) with no fallback to the
catalogued name or to a same-named executable elsewhere. The example plants a
same-named decoy earlier on `PATH` and shows the local file is the one that
runs. It writes a POSIX shell script as the executable, which is what the
example's own test does; a Windows deployment supplies an `.exe` or a
`sys.executable`-based script instead, with the same binding and assertions:

<!-- tested-example: migration-explicit-relative-path -->

```python
import os
import stat
import sys
import tempfile
from pathlib import Path

from cuprum import (
    ExecutionContext,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    ScopeConfig,
    bind_executable,
    scoped,
    sh,
)

SCRIPT = "#!/bin/sh\nprintf '%s\\n' \"$0\"\n"


def _write_tool(directory: Path) -> Path:
    tool = directory / "tool"
    tool.write_text(SCRIPT, encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return tool


TOOL = Program("tool")
catalogue = ProgramCatalogue.from_programs(TOOL, name="explicit-relative-path")

with tempfile.TemporaryDirectory() as scratch:
    workdir = Path(scratch, "work")
    pathdir = Path(scratch, "path")
    workdir.mkdir()
    pathdir.mkdir()
    local = _write_tool(workdir)
    _write_tool(pathdir)
    context = ExecutionContext(
        cwd=str(workdir),
        env={"PATH": os.pathsep.join([str(pathdir), os.environ["PATH"]])},
    )
    with (
        scoped(ScopeConfig(allowlist=frozenset([TOOL]))),
        bind_executable(TOOL, "./tool", allow_relative=True),
    ):
        result = sh.make(TOOL, catalogue=catalogue)().run_sync(
            output=RunOutputOptions(capture=True, echo=False),
            context=context,
        )

    assert result.resolved_path == str(local), "the local explicit path was run"
    assert (result.stdout or "").strip() == str(local), "the PATH decoy did not run"
```

If the application relied on the old behaviour — spelling `"./name"` and
expecting the platform to find `name` on `PATH` — opt into an intentional
bare-name lookup by binding `"name"` (no separator) instead.

Two related changes make the distinction usable:

- Directory spellings are refused rather than collapsed to a searchable name.
  `"."`, `"./"`, and a trailing separator such as `"tool/"` raise
  `InvalidExecutableBindingError` with the classified reason `DIRECTORY_ONLY` or
  `TRAILING_SEPARATOR`, because the old normalization ran `"tool/"` as
  `"tool"` — the same substitution by another spelling.
- `InvalidExecutableBindingError` is exported from the package root, beside
  `bind_executable`, so an adapter that catches the registration failure needs
  one import. It remains importable from `cuprum.executable_binding` and
  `cuprum.executable_paths` as the same object, still subclasses `ValueError`,
  and keeps its `program`, `path`, and `reason` attributes with the original
  spelling.

Constructor validation is unchanged in timing: it is syntactic and happens at
registration, so a binding may still be created before the file exists. A
path-like value such as `Path("./tool")` already exposes `"tool"` through
`os.fspath` and is therefore an intentional bare name; pass the `"./tool"`
`str` (or an absolute path) to request local-path intent. The advisory
filesystem check and its limits are unchanged — this change establishes
path-selection semantics, not inode pinning.

## For contributors: benchmark and profiling changes

These two sections concern the harnesses in `benchmarks/`, not the `cuprum`
library. Applications that only use `cuprum` need no change.

### Aggregate stream telemetry in profiling reports

The tee hot-path profiling harness gained two keys, and both are additive: the
keys that were already present are unchanged, and the artefacts remain plain
JSON. No stream read behaviour changes.

- `stream_telemetry` in each scenario's `worker-result.json`, covering that
  worker run, including every repeat in its repeat loop.
- `stream_telemetry_summary` in a sweep's `read-size-sweep.json`, combining the
  telemetry of every completed sample in the sweep.

Both keys are written unconditionally, so every worker run and every sweep now
carries them. A report consumer that ignores unknown keys needs no change, and
a consumer that validates these artefacts strictly must accept the new keys.

Both keys use the same shape: a `groups` mapping keyed first by the closed
operation (`stream_drain`, `pipeline_transfer`, or `native_hop_settle`) and
then by the closed outcome (`eof`, `cancelled`, `failed`, `downstream_closed`,
or `post_close_drain_timeout`), plus a `totals` group summed over every group
present. Each group carries four aggregate fields, and nothing else. The three
counters `bytes_consumed`, `read_operations`, and `operation_count` are
integers, and `duration_seconds` is a float summing monotonic operation
durations.

The telemetry observes every completed stream-operation event, including the
bounded post-close settle that follows a native Rust pipeline hop, so a
`pipeline_transfer` group may be absent when the Rust backend handles a hop and
a `native_hop_settle` group appears only when that settle runs; an absent group
is not a failure. No per-read or per-chunk telemetry is emitted. The aggregate
shape mirrors
[aggregate Python stream-operation observation](#aggregate-python-stream-operation-observation),
the opt-in production channel described above.

### Benchmark ratchet measurement protocol

The `benchmark-ratchet` job now measures a single 64 MiB payload at five worker
iterations and twenty hyperfine runs, selected with `--ci-ratchet`. It
previously compared a Rust-to-Python ratio over payload tiers where interpreter
start-up, the `cuprum` import, and per-iteration set-up were most of both
means, so a runner-to-runner swing in that fixed cost could move the ratio past
the threshold on its own — the false positive reported against
[PR #158](https://github.com/leynos/cuprum/pull/158).

A local ratchet reproduction, or a comparison against recorded history, is
affected by the following changes:

- `BENCHMARK_PROFILE_VERSION` is now `pipeline-worker-release-ratio-v5`. The
  payload and iteration changes are sampling-protocol changes, so the version
  was bumped with them. The ratchet compares only samples whose profile
  metadata agrees, and a plan carrying the older version is refused rather than
  compared, so a stale plan must be regenerated instead of reused.
- `--ci-ratchet` defaults `--worker-iterations` to the count the job measures
  at. Omitting the flag on the sweep keeps the sweep's own count. An explicit
  `--worker-iterations` overrides either.
- `--ci-ratchet` and `--smoke` select contradictory payloads and are mutually
  exclusive.

While the rolling window refills with compatible `main` samples, the comparison
falls back to a single-sample bar where the flat threshold decides alone. The
workflow's `--max-regression`, `--noise-sigmas`, and `--history-window` values
are pinned to the defaults in `benchmarks/ratchet_history.py` by a CI contract
test, so a reproduction should not need to pass them explicitly.

For the full description, see
[the CI ratchet workload](developers-guide.md#the-ci-ratchet-workload) in the
developers' guide and `docs/cuprum-design.md` (§13.9), which also links
[the noise measurements](debugging/debugging-plan-2026-09-16-ratchet-overhead-noise.md)
behind the change.
