# Changelog

## [0.2.0-beta4]

_Applications upgrading from 0.2.0-beta3 should follow
[Upgrading from 0.2.0-beta3](docs/v0-2-0-migration-guide.md#upgrading-from-020-beta3)._

<!-- markdownlint-disable-next-line MD024 -->
### Added

- **Structured idle observation:** Register synchronous observers with
  `cuprum.idle_observation.observe_idle` to receive immutable `IdleEvent`
  records for due heartbeats. The `IdleMetricsHook` and `IdleTracingHook`
  adapters project those events to metrics and tracing while keeping observer
  failures separate from command results. See the
  [migration guide](docs/v0-2-0-migration-guide.md#structured-idle-observation)
  and [#424](https://github.com/leynos/cuprum/issues/424).

- **Head-bounded capture policy:** `RunOutputOptions` accepts
  `HeadBoundedCapture(max_bytes=N)`, the head-keeping mirror of
  `BoundedCapture`. It retains the first `N` bytes of a stream, reads on past
  the bound so the bound itself never holds the child back, and reports the
  exact dropped byte count on the `CapturedStream` record
  (`policy == "head_bounded"`). A caller that bounds a chatty command's memory
  while validating the _beginning_ of its output — a version banner, a
  first-error line — no longer has to capture the whole stream and slice the
  head afterwards. Unlike `BoundedCapture`, the head policy admits nearly every
  text encoding — a head is only ever cut at its trailing edge, which the
  decoder repairs — refusing only the codecs whose decoded text is not a prefix
  of the stream's (IDNA and punycode, which decode whole labels, and the
  unicode-escape family, where a cut escape changes meaning)
  ([#825](https://github.com/leynos/cuprum/issues/825)).

- **One typed output interface for text and byte results:** `CommandResult`,
  `CapturedResult`, and `BytesCommandResult` now expose a `streams` property.
  Each stream offers `value`, `capture`, `require_value()`,
  `value_or(default)`, and `as_text(encoding=..., errors=...)`, and the pair
  offers `require_values()` and `as_text(...)`. A text result's views carry
  `str` and a byte result's carry `bytes`, so an adapter can read either family
  through one shared code path and reach text only through an explicit
  projection. The views are built on access from the payloads and records a
  result already holds, so no field, copy, or file access is added
  ([#820](https://github.com/leynos/cuprum/issues/820)).

  ```python
  text = result.streams.as_text(encoding="utf-8", errors="replace")
  outcome = {
      "exit_code": result.exit_code,
      "stdout": text.stdout.value_or(""),
      "stderr": text.stderr.value_or(""),
  }
  ```

  `require_value()` preserves an empty `""`/`b""` and raises `ValueError` only
  when the payload is absent. `value_or` substitutes only for `None`; a text
  stream spilled to a file therefore takes the default, which is deliberately
  lossy and not evidence the child wrote nothing. Neither operation reads a
  file or claims the capture was complete. `require_captured()` remains the
  checked narrowing for text callers who want the narrowed class.

- **`project_partial_outputs`:** a public helper that normalizes the partial
  `TimeoutExpired.output` and `.stderr` fields through the same projection,
  taking each field's own `str | bytes | None` union and preserving absence
  ([#820](https://github.com/leynos/cuprum/issues/820)).

- **`ExecutableResolutionError` is importable from the package root:**
  `cuprum` re-exports it beside `UnknownProgramError` and
  `ForbiddenProgramError`, so a caller that classifies preparation failures
  catches all three from one import. `cuprum.sh` re-exports it too, next to
  `UnknownProgramError` (import `ForbiddenProgramError` from `cuprum` when a
  facade importer needs that one as well). Previously only
  `cuprum.executable_binding`, the definition site, exported it, which meant an
  adapter distinguishing catalogue, scope, and resolver refusals had to know
  which module each name came from. `cuprum.executable_binding` still exports
  it, with unchanged object identity. No behaviour changes
  ([#827](https://github.com/leynos/cuprum/issues/827)).

- **Bounded, supervised teardown for `start_bytes()`:**
  `ExecutionContext.teardown_timeout` bounds the caller's wait for a live byte
  handle's `async with` teardown. The grace between `SIGTERM` and `SIGKILL` was
  already bounded, but the reap that follows it had no ceiling, so a child the
  kernel held in uninterruptible sleep kept its reaper — and the caller —
  waiting. When the bound expires the stop, reap, and settlement continue under
  a task Cuprum retains and the overrun is reported on the `teardown_error`
  observe event with `operation="reap"`: the caller proceeds, the child is
  still reaped, and no waiter is leaked. The default is `None`, which keeps
  today's wait-through-cleanup contract; `start()` handles ignore the field. A
  teardown failure discovered after the handoff is reported on that event and
  the `cuprum.lifecycle` log record rather than being raised
  ([#832](https://github.com/leynos/cuprum/issues/832)).

- **A concurrent drain of both live byte streams:**
  `RunningBytesCommand.drain(stdout=..., stderr=...)` consumes `handle.stdout`
  and `handle.stderr` concurrently and returns a `StreamClosures` pair with
  each stream's actual terminal closure. Reading one reader to end-of-stream
  before the other can deadlock if the child blocks writing the unread stream
  before closing the first. `drain()` removes that ordering hazard. Both
  consumers are optional asynchronous callables over `ByteChunk`. Omitting one
  discards that stream without affecting capture or echo. The helper reuses the
  existing readers, queues, and settlement machinery, does not close stdin,
  signal the child, or settle the run, and leaves the byte result to `wait()`.
  Concurrent use of one reader is refused with the new `StreamClaimedError`,
  and a consumer that ends cancelled is reported as `ConsumerCancelledError`
  with the cancellation chained
  ([#830](https://github.com/leynos/cuprum/issues/830)).

<!-- markdownlint-disable-next-line MD024 -->
### Changed

- **A standalone command with no input reads end-of-file (breaking):** a
  `run()`, `run_sync()`, `run_bytes()`, `run_bytes_sync()`, `lines()`,
  `start()`, or `start_bytes()` call that supplies neither a `stdin=` source
  nor a `RunOutputOptions.stdin` target now hands the child `/dev/null`, so it
  reads zero bytes and sees end-of-file at once. Previously such a call
  inherited the parent's stdin, and a child reading to end-of-file could wait
  until its deadline, or for ever without one, whenever the parent's stdin was
  a terminal, a redirected file, or an open pipe. An explicit
  `RunOutputOptions(stdin=StdioTarget.inherit())` still passes the parent's
  stdin through, and an explicit `StdioTarget.pipe()` still gives an
  immediately closed pipe. Pipelines are unchanged: the first stage has always
  read `/dev/null` ([#819](https://github.com/leynos/cuprum/issues/819)).

- **Migration guidance for captured output:** the 0.2.0 migration guide no
  longer advises replacing every `result.stdout or ""` with a strict check. It
  now presents a strict policy (`require_captured()`, `require_value()`) and a
  deliberately lossy policy (`value_or("")`) side by side, and states the
  presence-only guarantee of `CapturedResult` and `require_captured()`,
  including bounded captures
  ([#820](https://github.com/leynos/cuprum/issues/820)).

- **Stated capture-decoding defaults and the `subprocess` contrast:** the users'
  guide gains a "Decoding captured output" section stating that capture decodes
  as UTF-8 with `errors="replace"`, and contrasting that with
  `subprocess.run(..., text=True)`, which uses `locale.getencoding()` (or UTF-8
  under UTF-8 Mode) with `errors="strict"`. A caller migrating a call that
  relied on `UnicodeDecodeError` now has a documented way to keep that
  contract, and an executed example that observes all three outcomes. The
  migration section and troubleshooting table point at it
  ([#829](https://github.com/leynos/cuprum/issues/829)).

- **A precise account of `EnvMode.REPLACE`:** "empty environment" is now
  explained as _nothing inherited_ — no parent variable and no outer overlay,
  with the supplied mapping then applied — rather than as an environment the
  child starts with. The section states that a platform interpreter may add
  variables of its own — CPython's PEP 538 coercion sets `LC_CTYPE` on glibc —
  and that `UNSET` cannot remove a variable that does not exist at spawn time.
  An executed example shows both halves
  ([#829](https://github.com/leynos/cuprum/issues/829)).

- **`OWN_GROUP` and terminal coupling stated as a choice:** a new
  "Choose between descendant reclamation and the terminal" subsection records
  that `ProcessGroupPolicy.OWN_GROUP` implies `start_new_session=True`, so the
  child leads a new session and does not inherit the caller's controlling
  terminal: `/dev/tty` and terminal `SIGINT` and `SIGHUP` are unavailable
  unless it later acquires one. It gives both honest options for a launcher and
  states that ownership without a new session is a separate capability this
  release does not offer. An executed example reads `os.getsid(0)` under both
  policies, and [ADR-021](docs/adrs/adr-0021-process-group-ownership.md) gains
  an addendum ([#829](https://github.com/leynos/cuprum/issues/829)).
<!-- markdownlint-disable-next-line MD024 -->
### Fixed

- **Hard-linked backups are replaced by verified independent snapshots:**
  benchmark artefact publication now copies each pre-existing destination into
  an independent snapshot bounded by the extraction's `ArchiveLimits`, instead
  of hard-linking it. A writer holding a descriptor opened before publication
  can no longer mutate the saved backup through the old destination inode. Each
  snapshot records its length and SHA-256 digest, and rollback hashes the exact
  bytes copied into the restore temporary and refuses to install a snapshot
  whose length, digest, signature, or metadata no longer matches. Unverifiable
  snapshots leave the destination untouched and reported unresolved, and other
  owned destinations still roll back. Snapshot capture is not point-in-time
  atomic under concurrent writes and adds copy I/O and disk use proportional to
  existing destinations ([#855](https://github.com/leynos/cuprum/issues/855)).

- **Benchmark artefact publication is now transactional:** extraction could
  replace some archived baseline files and then fail, leaving a mixed set of
  old and new baselines with no copy of the overwritten ones. Publication now
  stages every member first, backs up each existing destination beside itself,
  and replaces each destination atomically. If any later step fails, every
  destination the run replaced is restored from its backup (or removed when it
  had none), provided the run still owns it; ownership is decided from an
  inode, size, modification-time, and permission-mode signature, so a file
  another writer has taken, a mode change, or a symlink is left untouched and
  reported instead. The final ownership check narrows the race with a foreign
  writer but cannot guarantee that every foreign file remains untouched: a
  writer that acts after the check and before the rename or unlink can still
  lose its file. An incomplete rollback retains the staging directory and writes
  `backup/manifest.json`, mapping each backup to its destination, and
  `backup/unresolved.json`, naming the outputs left pending; both are
  best-effort and either may be absent or stale if writing it fails. It then
  raises `RollbackIncompleteError` chained to the original failure. Staging
  cleanup runs after publication returns: a failure there raises `OSError` with
  the new outputs still installed and does not roll back publication, and
  backup removal is best-effort, so a backup whose removal fails may remain on
  disk. A refresh also keeps a destination's original permission bits
  ([#785](https://github.com/leynos/cuprum/issues/785)).

- **The live-byte guide no longer shows a hang:** the `start_bytes()` recipe
  read `handle.stdout` to end-of-stream and only then read `handle.stderr`,
  which can hang if the child blocks writing stderr before it can write or
  close stdout. The example now uses `drain()`, and the section explains the
  backpressure mechanism, when to choose `run_bytes()`, settlement, or
  `drain()`, how to check closures, and the single-budget deadline recipe. A
  fail-closed bounded-capture example, and a section on why the independent
  readers remain, accompany it
  ([#830](https://github.com/leynos/cuprum/issues/830)).

- **A configured timeout is one budget from the spawn onwards, not one per
  wait:** the exit wait used to start a fresh relative `timeout` after the
  spawn, while the post-exit boundaries subtracted elapsed time from the run's
  earlier start. A run whose spawn, or whose earlier phases, had already spent
  part of the budget was therefore refunded all of it at the first exit wait,
  and on a slow host that refund is a visible completion delay. Every phase
  from the sampled start onwards now spends the remainder, a spent remainder
  expires deterministically, and the configured timeout is still what
  `TimeoutExpired.timeout` reports
  ([#821](https://github.com/leynos/cuprum/issues/821)). The preparation
  before the start is sampled — the catalogue checks and before hooks — remains
  outside the budget.

- **An explicit relative executable path can no longer become a `PATH`
  lookup:** `bind_executable(PROG, "./tool", allow_relative=True)` was
  documented as selecting `./tool` in the run's working directory, but
  normalization turned `"./tool"` into the bare name `"tool"`, which the
  operating system resolved on `PATH`. With no execution directory it could
  therefore run a different, `PATH`-installed executable of the same name. The
  explicit-path/bare-name distinction now survives normalization and resolution:
  `executable_path("./tool", allow_relative=True)` returns `"./tool"`, an
  explicit relative path is anchored at the execution directory (or resolved
  against the inherited one, never `PATH`) and an absent, directory, or
  non-executable target fails through the ordinary launch error with no
  fallback. Directory spellings (`"."`, `"tool/"`) are refused rather than
  collapsed to a searchable name, and `InvalidExecutableBindingError` is now
  exported from the package root beside `bind_executable`
  ([#831](https://github.com/leynos/cuprum/issues/831)). Applications that
  relied on `"./name"` falling back to `PATH` must opt into an intentional
  bare-name lookup by binding `"name"` instead; see
  [Upgrading from 0.2.0-beta3](docs/v0-2-0-migration-guide.md#upgrading-from-020-beta3).
- **A Rust-backend hop now releases an early-closed producer:** a pipeline whose
  later stage exits before an earlier one finishes writing can settle under the
  Rust stream backend instead of running until its own `timeout=`. The native
  pipeline transfer stops at the downstream close and the dispatcher runs the
  same bounded post-close window the pure-Python pump runs, so when that window
  expires Cuprum attempts to close the reader transport and a still-writing
  producer meets a broken pipe under either backend when the close succeeds.
  The release remains best-effort, so a pipeline whose completion must be
  bounded whatever its producer does still needs its own `timeout=`. The
  standalone `rust_pump_stream` entry point still drains its source to end of
  input and returns the byte count, and an ordinary downstream close remains a
  success rather than an error
  ([#822](https://github.com/leynos/cuprum/issues/822)).
- **A forced reader release is visible without debug logging:** the release
  that can make a pipeline stage fail now logs `stream_reader_released` or
  `stream_reader_release_skipped` at `WARNING` on `cuprum._streams_pump`,
  carrying the operation, the window length, and the discarded byte count.
  `observe_stream_operation` also gains the `native_hop_settle` operation, so a
  native Rust hop's post-close window is observed like the pure-Python pump's
  rather than being reported as a transfer the coordinator did not perform
  ([#822](https://github.com/leynos/cuprum/issues/822)).

- **Public docstrings no longer promise behaviour the code does not have:**
  two claims were wrong, and both were reproduced verbatim by Sphinx-generated
  references, so they reached readers who never opened the users' guide.
  `ByteStreamReader` described iteration as draining queued chunks for `EOF`,
  `READER_CLOSED`, and `TRUNCATED_BY_SETTLEMENT` alike, but `aclose()` discards
  the queue: it publishes `READER_CLOSED` unless a closure was already
  published, and either way anything still queued is gone. `StreamClosure`
  repeated that claim, and its description is now amended in
  [ADR-032](docs/adrs/adr-0032-owned-live-byte-streams.md).
  `BytesCommandResult.stdout` described `None` as meaning only that capture was
  disabled, while a spilled `FileBackedCapture` whose read-back fails also
  reports `None`, with the `captures` records (`storage_failed`) the only way
  to tell the two apart. `CommandResult.stdout`/`stderr`,
  `PipelineResult.stdout`, `BytesPipelineResult.stdout`,
  `TimeoutExpired.stdout`, and `StreamOutput.value` carried the same incomplete
  description, and in text mode every spill reports `None` because no read-back
  is attempted. The users' guide, design document, and live-reader unit test
  are corrected with them ([#834](https://github.com/leynos/cuprum/issues/834)).

## [0.2.0-beta3] - 2026-12-13

_Applications upgrading from 0.2.0-beta2 should follow
[Upgrading from 0.2.0-beta2](docs/v0-2-0-migration-guide.md#upgrading-from-020-beta2)._

<!-- markdownlint-disable-next-line MD024 -->
### Changed

- **Scope managers derive policy on entry (breaking):** `scoped()` validates
  and stores its configuration when constructed, and each entry derives its
  policy from the context active at that moment. A manager prepared before a
  restriction now intersects with that restriction where it previously widened
  it, and an out-of-order or foreign-context exit raises `RuntimeError`
  ([#537](https://github.com/leynos/cuprum/issues/537)).
- **Configured timeouts bound post-exit work on every route (breaking):** a
  `timeout=` on `SafeCmd.lines()` or a pipeline now bounds output collection
  after the children exit, as it already did for `run()`, so a descendant
  holding an inherited pipe can no longer keep the run open past its deadline
  ([#533](https://github.com/leynos/cuprum/issues/533)).
- **GitHub Actions group titles omit arguments by default (breaking):** a
  single command's log group is titled with the bounded run label,
  `"<project>: <program>"`, because the header is written before the child
  starts and regardless of echo or capture. Pass
  `GitHubActionsSink(argv_title=True)` to restore the argument-bearing title
  ([#535](https://github.com/leynos/cuprum/issues/535)).
- **Line observation is bounded by `max_line_chars` (breaking):** a line longer
  than 64 Ki characters now reaches `on_line`, `lines()`, and observe hooks as
  fragments, while captured output stays complete.
  `RunOutputOptions.max_line_chars` chooses another limit, and `None` restores
  unbounded retention ([#532](https://github.com/leynos/cuprum/issues/532)).
- **A prepared line stream is authorized when it is pulled (breaking):**
  `SafeCmd.lines()` re-checks the allowlist and re-resolves an inherited
  timeout in the task that requests the first event, so a stream built in a
  permissive scope cannot run a program, or outlive a deadline, that the
  consuming scope forbids ([#543](https://github.com/leynos/cuprum/issues/543)).
- **Source builds of the native extension need Rust 1.88:** the crates use
  `std::io::pipe` and `encoding_rs` 0.8.44 and declare
  `rust-version = "1.88.0"`, up from 1.85. Pure Python installations and
  pre-built wheels are unaffected
  ([#507](https://github.com/leynos/cuprum/issues/507), [#758](https://github.com/leynos/cuprum/issues/758)).
- **`rust_consume_stream` validates the buffer before the reader:** a call with
  both an invalid `buffer_size` and an invalid reader descriptor now reports
  the buffer failure, matching `rust_pump_stream`
  ([#659](https://github.com/leynos/cuprum/issues/659)).
- **Typed captured text results:** A default single-command text run returns
  `CapturedResult`, whose streams are strings and use `""` when empty. Calls
  with explicit `RunOutputOptions` remain typed as `CommandResult` because
  those options may disable capture. Replace the permissive fallback with
  checked narrowing:

  ```python
  captured = result.require_captured()
  outcome = CommandOutcome(
      exit_code=result.exit_code,
      stdout=captured.stdout,
      stderr=captured.stderr,
  )
  ```

  This replaces `stdout=result.stdout or ""` and `stderr=result.stderr or ""`;
  if capture was omitted, `require_captured()` raises `ValueError` and names
  the missing streams ([#515](https://github.com/leynos/cuprum/issues/515)).
  `CapturedResult` is a distinct dataclass: it does not compare equal to a
  `CommandResult` with the same fields, and `type(result) is CommandResult` no
  longer matches captured runs. Consumers relying on those checks should use
  `isinstance(result, CommandResult)` and compare fields individually.
- **Per-line hook dispatch stops asking every result whether it is awaitable:**
  The dispatcher that hands each line event to each observe hook called
  `inspect.isawaitable` on every hook's return value, which is `None` for the
  synchronous hooks that dominate real use. It now decides from the result
  instead of classifying the hook: `None` is dismissed by one identity
  comparison, a native coroutine is recognized by one exact-type comparison
  against `types.CoroutineType`, and only the remaining shapes — an
  `asyncio.Future`, an object with `__await__`, a generator-based coroutine —
  reach the unchanged `inspect.isawaitable` test. Scheduling, ordering, failure
  propagation, and every supported hook shape (including a lambda or plain
  wrapper that returns a coroutine) are unchanged. Three matched py-spy pairs
  put the detector at 1,932–2,207 sampled frames under the per-line emitter in
  the control and **zero** in every candidate. A synchronous hook costs about
  167 ns per event instead of 433 ns, and the line-callback workload's
  geometric-mean wall-time ratio was 0.9355 with a 95% interval of [0.8977,
  0.9748], so the change does not regress the scenario. The 5.2.1
  construction-share metric rises from a 28.1409% control median to 29.3436%,
  which is that metric's documented inversion when work outside the counted
  constructor is removed, not a regression. See the
  [evidence record](docs/tee-hotpath-observe-hook-dispatch-5-2-2.md) and the
  raw captures under
  [`docs/profiling/5-2-2-observe-hook-dispatch/`](docs/profiling/5-2-2-observe-hook-dispatch/README.md).

<!-- markdownlint-disable-next-line MD024 -->
### Added

- **Owned live byte streams with bounded per-stream queues:** `SafeCmd` gains
  `start_bytes()`, which returns a `RunningBytesCommand` whose `stdout` and
  `stderr` are independent `ByteStreamReader`s over the running child's bytes.
  Each reader yields `ByteChunk` values in per-stream order, reports its own
  terminal `StreamClosure`, and can be closed without touching the other stream
  or the child. Delivery is lossless while a reader is live — a stalled
  consumer applies backpressure to the child rather than losing a byte — and
  each queue is bounded by `max_buffered_bytes` (64 KiB by default). Once
  settlement begins the queues stop waiting, a tail that still fits is
  delivered, and a discarded remainder makes the reader report
  `TRUNCATED_BY_SETTLEMENT`; capture follows the configured policy, and the
  settled result is a `BytesCommandResult`. A stop releases the queues before
  the child is signalled, so a shutdown trailer is not blocked behind a full
  queue. The settlement task races the child's exit against the stdin writer
  and both consumers through the existing rendezvous precedence, so an early
  consumer failure stops the child and surfaces as a chained `LiveStreamError`
  while a producer failure remains a `StdinSourceError`; a held handle also
  stops its child when either the stdin producer or a drain fails. Capture
  defaults on, but an explicit `capture=False` or per-stream opt-out is
  honoured because the live readers remain the primary channel. A
  caller-supplied `on_line` observer and non-pipe output targets are refused
  before a child exists. The text `RunningCommand`, `lines()`, and
  `run_bytes()` contracts are unchanged. The feature is unreleased and absent
  from `0.2.0-beta2` ([#706](https://github.com/leynos/cuprum/issues/706)).
- **Detached command launch with explicit ownership transfer:** `SafeCmd` gains
  `launch_detached()` and `launch_detached_sync()`, which start a command in
  its own POSIX session and process group with all three standard streams on
  `/dev/null`, return a `DetachedLaunch` receipt naming the worker's PID, and
  transfer the worker's termination and reaping to the caller. The allowlist,
  executable binding, argument vector, environment, and working directory are
  resolved exactly as for a managed run; dropping a `RunningCommand` still
  never detaches anything, and no managed default changes. A platform without
  POSIX process groups is refused before a child exists
  ([#647](https://github.com/leynos/cuprum/issues/647)).
- **`cuprum.install_exit_status_guard()` preserves the exit status through a
  closed output pipe:** CPython flushes `sys.stdout` and `sys.stderr` after
  every `atexit` callback, so a reader that has gone away replaces the
  application's requested status with 120. The opt-in, per-process helper
  registers one shutdown callback that flushes each standard stream and
  redirects only a stream whose flush raises `BrokenPipeError`, leaving
  healthy, deliberately closed, and `None` streams alone. It is the per-process
  complement to `BrokenPipePolicy`, which covers echoes during a run
  ([#671](https://github.com/leynos/cuprum/issues/671)).
- **Per-stream capture policies:** `RunOutputOptions` accepts `capture_stdout`
  and `capture_stderr`, each naming one of `FullCapture` — the default, and
  today's behaviour — `BoundedCapture(max_bytes=N)`, or
  `FileBackedCapture(spill_threshold_bytes=…, directory=…, keep_file=…)`. A
  stream left at `None` inherits the existing `capture` shorthand and an
  explicit per-stream value wins for its own stream: for example,
  `capture=True, capture_stderr=False` captures stdout in full and nothing on
  stderr. Every current caller resolves exactly as before. A value that is
  neither a policy nor a `bool` is refused with `ValueError` before the child
  spawns, so a typo costs an exception rather than a run that captured
  something unintended.

  A capture policy governs the _result_, never the relay. Bytes a pipeline
  stage hands the next stage are relayed rather than captured, so a bounded
  stage still delivers a complete stream to its consumer, and a bound does not
  shorten the mirrored copy an echo sink receives, which `max_echo_line_bytes`
  bounds separately on its own path. A `BoundedCapture` therefore retains a
  suffix of the child's output at the cost of a caller-chosen byte budget
  rather than a lifetime of unbounded growth, which is what makes a
  long-running or noisy child affordable to diagnose. The bound is on bytes
  rather than characters, since bytes are what the child wrote and what the
  parent holds; the retained tail is trimmed forwards to a code-point boundary
  before decoding, so a truncated capture never grows a replacement character
  at its leading edge and never raises out of a strict decoder. It may be a few
  bytes shorter than `max_bytes` after the trim — never longer, and always a
  suffix.

  `FileBackedCapture` keeps the stream on the heap until it passes a threshold
  — one mebibyte by default, and `None` spills on the first byte — then writes
  the bytes that have arrived to a temporary file and appends every later chunk
  there, so retention stops growing with the child's output. A stream that
  never crosses the threshold is finalized exactly as `FullCapture` would have
  finalized it, so raising the threshold is a pure memory decision and never
  changes what the caller reads. A spilled text-mode capture reports `None` on
  `stdout`/`stderr` and names the spill at the record's `path`; the run removes
  that file before returning, so `CapturedStream.read_text` can read the spill
  only when the policy was built with `keep_file=True`. A byte-exact run reads
  the file back before removal instead, because a caller who asked for the
  child's own bytes cannot be handed anything less, and that read is O(stream
  size) so byte mode does not carry the bounded-memory guarantee text mode does.

  Cuprum owns the file it creates and removes it on every outcome — success,
  non-zero exit, timeout, and cancellation alike — so a long-lived process
  cannot accumulate spill files across runs. `keep_file=True` leaves the file
  for the caller on every exit route, except for a cancellation landing before
  the initial spill's prefix is written: until that write lands the file is
  still the run's, so cleanup removes it. Cleanup is a pair of steps with one
  owner: the result-construction site closes the handle every settled drain
  reports, and teardown reconciles the accumulators themselves, which is the
  only path that reaches a drain cancelled mid-await. `SpillHandle.close` is
  idempotent and both callers run it under `_shielded_cleanup`, so the two
  paths agree rather than racing. Spill I/O is shielded as well, so a stalled
  spill filesystem stalls the run with it: a timeout or cancellation cannot
  settle until a blocked write returns.

  Every captured stream contributes one `CapturedStream` to the new
  stdout-then-stderr-ordered `CommandResult.captures`, and `PipelineResult`
  reports the final stage's records; an uncaptured stream contributes none, so
  a record's presence is itself the statement that the stream was captured.
  `total_bytes` reports what the child wrote beside `dropped_bytes` for what
  the bound discarded, with `truncated` derived from the two, so a caller can
  always tell a short stream from a shortened one and the counts cannot
  disagree. `storage` distinguishes memory from file, `path` names the spill,
  `owned` says who must remove it, and `storage_failed` says the file is
  incomplete rather than merely short. A storage failure is absorbed rather
  than raised — a failure to _retain_ output is not a failure of the command
  that produced it — so the child is still reaped and a run that otherwise
  returns still hands the caller a result; on a timeout or cancellation there
  is no result to equip, and the failure is absorbed so the run's own outcome
  stands. A failed creation leaves the stream on the heap where it is still
  reported complete, while a failed append keeps the prefix that reached the
  file and reports `storage_failed`. Both are distinguished by reading the flag
  together with `storage`. `cuprum.capture_events` and
  `cuprum.capture_observation` publish the same facts as `CaptureEvent`s on an
  opt-in `observe_capture` channel carrying only a stream name, a closed-set
  category, byte counts, and an error _class name_ — never the payload, the
  spill path, or exception text — so a hook may forward them to a metrics
  backend whose labels are low-cardinality by contract
  ([#443](https://github.com/leynos/cuprum/issues/443)).
- **Bounded delivery of echoed output:**
  `RunOutputOptions(delivery=BoundedDelivery(...))` moves echo and built-in
  idle rendering off the run's event loop through a bounded queue, so a
  blocking sink no longer delays stream reads, timeouts, or cancellation.
  Output that could not be handed over is reported in `relay_fallbacks` as
  `dropped`, `undelivered`, or `delivery_error`
  ([#436](https://github.com/leynos/cuprum/issues/436)).
- **Capture observation:** `observe_capture()` registers a hook that receives a
  `CaptureEvent` when a capture policy truncates, spills, or fails
  ([#443](https://github.com/leynos/cuprum/issues/443)).
- **Pump hand-off hold events and a held-pairs gauge:** the pump observation
  channel gains a `handoff_hold` phase with `PumpEvent.held_delta`, and
  `RustPumpHandoffOutcome` gains `drain_failed`, `drain_cancelled`,
  `hold_observer_shutdown`, and `submission_abandoned`, which an exhaustive
  outcome handler must add. A `HeldPairCounterRegistry` passed to
  `PumpMetricsHook` reports `cuprum_rust_pump_held_pairs` to a collector that
  implements `GaugeMetricsCollector`
  ([#549](https://github.com/leynos/cuprum/issues/549)).
- **A documented lifetime budget for owned handles:** the users' guide gains a
  tested recipe for bounding how long a `RunningCommand` may be held
  ([#707](https://github.com/leynos/cuprum/issues/707)).

<!-- markdownlint-disable-next-line MD024 -->
### Fixed

- **`git_checkout()` cannot restore a path by mistake (breaking):** the
  builder emits a trailing `--` in its switch modes, so a name that matches
  only a tracked path is refused instead of discarding uncommitted edits
  ([#546](https://github.com/leynos/cuprum/issues/546)).
- **`tar_create()` and `rsync_sync()` separate operands from options
  (breaking):** both emit `--` before their path operands, so a path beginning
  with `-` is archived or copied as a file instead of being parsed as an option
  ([#538](https://github.com/leynos/cuprum/issues/538)).
- **Coroutines returned by echo and stream-operation hooks are closed
  safely:** a failure while closing one is logged and later hooks still run,
  while shutdown and cancellation signals propagate
  ([#485](https://github.com/leynos/cuprum/issues/485)).
- **Overlapping grouped GitHub Actions sessions share one stop-commands
  lease:** the runner holds one stop-commands state per step command processor,
  shared by the step's stdout and stderr, so two grouped sessions writing to
  the same destination used independent tokens. Closing the first session
  resumed workflow-command interpretation while the second was still echoing
  child output, letting supported commands such as forged annotations through.
  Sessions on one destination object now share one group and lease: the first
  opens the frame, later sessions join it, and only the last close releases the
  lease and publishes deferred failure annotations. Capture, sequential runs,
  and distinct destinations are unchanged
  ([#536](https://github.com/leynos/cuprum/issues/536)).
- **A failed stream consumer ends a single command's run instead of waiting on
  a blocked child:** when a stdout or stderr consumer fails — a line or output
  callback that raises, or the incremental decoder that feeds it rejecting a
  byte under `errors="strict"` — that command's run now ends at once. Previously
  `run()` and `lines()` waited for the child to exit before observing the
  failed consumer, so a child that kept writing to an undrained pipe filled it
  and never exited, leaving a run with no `timeout=` waiting indefinitely. A
  pipeline run keeps its previous behaviour: it waits for every stage to exit
  before settling its readers, so a consumer failure there is reported at
  finalization and `timeout=` is the bound. The failure's own error is
  re-raised unchanged, and a `TimeoutError` inside it is not mistaken for the
  run's deadline; an exit wait that has already settled with its own timeout is
  the run's outcome instead. The child and its owned group are terminated and
  reaped before the error reaches the caller. The failure is reported through
  the run's existing teardown diagnostics: the `ERROR`
  `subprocess_teardown_drain_failed` record and the `teardown_error` event now
  name the failing streams, a `stream_consumer_failed` record is emitted per
  failing reader, and the run settles with `terminal_outcome=error`. No new
  `ExecPhase` member was added for it, because that literal is matched
  exhaustively by consumers. A stdin source that failed as well outranks it — a
  producer's `StdinSourceError` naming the input contract that broke, or
  whatever escaped a supplied payload's write: the writer publishes its failure
  before its own teardown runs, so the caller receives that failure rather than
  the one it caused ([#551](https://github.com/leynos/cuprum/issues/551)).
- **A cancelled stream consumer ends a single command's run instead of waiting
  on a blocked child:** a consumer that ends cancelled — a callback that raises
  `asyncio.CancelledError`, or a consumer task cancelled from outside — or that
  returns while preserving a partial capture used to be dropped from the exit
  race, so a child that kept writing filled its undrained pipe and a run with no
  `timeout=` waited indefinitely. Both entry points now classify that outcome
  as an early failure, terminate and reap the child, and raise the new
  `ConsumerCancelledError` naming the stream. It is an ordinary exception,
  deliberately not an `asyncio.CancelledError` or `TimeoutError`, so a caller
  cancelling the run itself still receives `CancelledError` and neither
  `except asyncio.CancelledError` nor `asyncio.timeout` can mistake the
  consumer's ending for its own. Precedence is unchanged: a settled exit, then
  the stdin writer, then the consumers in stream order; a cancelled stdin
  writer remains quiet teardown. Pipelines and running-command handles keep
  their existing behaviour and settle readers at finalization
  ([#733](https://github.com/leynos/cuprum/issues/733)).
- **A streamed run that stops before end-of-file releases its output
  descriptors:** the consumer-failure, deadline and cancellation routes now
  close the child's parent-side output pipes once their readers are settled.
  They previously closed nothing — the `wait4` owner reaps without closing a
  transport, and the fallback's asyncio transports close only at end-of-file,
  which a descendant holding an inherited write end prevents — so those
  descriptors survived until garbage collection. The release is composed with
  the reconciliation it follows, so a cancellation that interrupts the settling
  cannot skip it. Closing is idempotent, so a stream that already reached
  end-of-file is unaffected. The line-stream coordinator and the streamed
  route's own post-exit collection still leave this to the collector
  ([#551](https://github.com/leynos/cuprum/issues/551)).
- **Awaitable observe hooks are bounded per run:** an observed run now admits
  line observation against a ceiling of 256 unfinished observe-hook tasks,
  shared by every stage of a pipeline. Line observation waits for a slot at the
  ceiling, which holds the read loop and, through it, the child's pipe, so a
  slow observer applies backpressure instead of growing parent memory without
  limit. The bound is `256 + hooks_per_event - 1` unfinished tasks plus at most
  one retained settled failure; non-line events are not admitted and can still
  add tasks to the shared list. The bound covers observer-task retention only:
  with capture enabled, the child's retained output can still grow parent
  memory with the number of lines it writes. Retention logs
  `observe_task_capacity_wait` at `INFO` and its decisions at `DEBUG`, each
  with a fixed `cuprum_*` field set. `TracingHook` records the capacity wait
  and each effective prune as a span event at most once per execution, so
  tracing cannot grow a span with the line count either. A hook that never
  settles now holds completion indefinitely, because the final drain runs
  outside the configured `timeout=`
  ([#544](https://github.com/leynos/cuprum/issues/544)).
- **Native pump hand-off cannot attach to a recycled pipe descriptor:** the
  hand-off now acquires its worker descriptor pair synchronously, before it
  first awaits, instead of opening the recorded descriptor numbers after the
  buffered drain. A transport that closed during that await could release its
  number for another pipeline to reuse, and the worker would then read the
  wrong pipe. A failed acquisition resumes the reader and falls back to the
  Python pump without draining; a drain failure or cancellation closes the
  unactivated pair exactly once. The hand-off counter keeps the drain window's
  endings apart, so an operator can tell them: `drain_failed` for an error the
  buffered drain raised, `drain_cancelled` for the caller's cancellation
  reaching it, and `hold_observer_shutdown` for a shutdown signal from a hold
  observer raised while the acquired pair was being published, before the drain
  began ([#549](https://github.com/leynos/cuprum/issues/549)).
- **The mutation sandbox copies every root input the baseline reads:** mutmut
  builds `mutants/` from `cuprum/`, `[tool.mutmut].also_copy`, and its own
  defaults, so the baseline previously failed during collection because
  `README.md` was absent, then failed again on the next missing root input
  because pytest runs with `-x`. `also_copy` now also carries `README.md`,
  `.yamllint.yml`, `.concordat`, `pyproject.toml`, `scripts/`,
  `tools/dev-fast/`, `tools/mold/`, `tools/rust-prover-tools/`,
  `rust/.config/`, and `rust/rust-toolchain.toml`, with directories listed
  before the loose files they parent. The configuration contract test checks
  the complete inventory, that each entry exists with the expected kind, and
  that no build output or cache directory is copied
  ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The mutation harness pins mutmut 3.7.0 and scopes its test selection:**
  3.6.0's async-generator trampoline forwarded iteration only, so a mutated
  async generator deferred its cleanup until event-loop shutdown and the
  unchanged-source baseline failed in `test_bounded_delivery_lines`. The caller
  now passes `mutmut-version: "3.7.0"`, the first release that forwards
  `close()` and `athrow()` to the wrapped generator. The mutation selection
  also omits the two tooling contracts that construct an environment of their
  own (`test_nextest_route_floor` and `test_sh_typing_contract`): the sandbox's
  rewritten modules import `mutmut`, which those environments do not provide.
  Both modules still run in every normal gate, and the configuration contract
  pins the exclusion list. Because mutmut reruns the suite in one process,
  Hypothesis saw each class-based property test from several executors and
  raised its `differing_executors` health check; a `mutmut-sandbox` profile,
  selected through `pytest_add_cli_args`, now suppresses that one check while
  inheriting the suite's unlimited deadline. mutmut's forced-fail probe then
  aborted the run as well: the root `conftest.py` imported `cuprum` in its
  module body, so the probe raised during conftest import, which pytest reports
  as a usage error that mutmut refuses. The conftest now imports the package
  under test only inside the fixtures that need it and declares its
  fixture-only module under `pytest_plugins`, so the probe fails where the
  mutated package runs, which is the outcome mutmut expects. A contract test
  imports the root conftest in a fresh interpreter and asserts `cuprum` stays
  unimported ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The mutation sandbox discards copied caches:** mutmut copies every
  `[tool.mutmut].also_copy` directory, and its default `tests/` tree, with
  `shutil.copytree` and no ignore filter, so a `__pycache__` or `.pytest_cache`
  in the host worktree reached the baseline run inside `mutants/`. The
  statistics phase, which runs once before any mutant is tested, now purges
  generated directories from the sandbox. The root `conftest.py` first runs an
  inlined, stdlib-only bootstrap that deletes every `__pycache__` before any
  project package is imported — importing the purger itself would execute
  `tests/helpers/__init__`, which imports helpers eagerly — then runs the full
  purge and repeats it from `pytest_configure` for anything created since. The
  purge is gated to the phases that read the sandbox — statistics collection
  and the collection pass of a resumed run — to a directory named `mutants`,
  and to a git worktree, because every sandbox subprocess inherits
  `MUTANT_UNDER_TEST`. A regression test populates one directory of every
  generated name and proves the cache is already gone when the conftest
  finishes importing ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The mutation selection skips the container-backed scenarios:** `make test`
  runs the three `act` scenarios only from `test-act`, because they need a
  container runtime. mutmut collected all of `tests/integration/`, so on a host
  with `act` installed the baseline executed them and failed on a scenario
  expectation that had drifted from `ci.yml`, while a host without `act`
  skipped them; the baseline therefore depended on the host rather than on the
  source. The mutation selection now ignores those three modules, alongside the
  two tooling contracts that build their own environment, and the configuration
  contract pins the complete list
  ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The Makefile-reading contracts leave the mutation selection:**
  `tests/test_ci_exemption_contract.py`,
  `tests/test_ci_recipe_flow_contract.py` and
  `tests/test_ci_test_selection_contract.py` parse the Makefile with
  `makeutil`, a Rust binary that only the Makefile's own `makeutil` target
  installs. A mutation run invokes pytest directly and never runs that target,
  so the parser was absent on a runner and each contract refused instead of
  reading the selector as empty. Those three modules are omitted whole, and six
  parser-dependent tests in `tests/test_ci_rust_boundaries.py`,
  `tests/test_ci_selection_guard_controls.py` and
  `tests/test_distribution_artefacts.py` are deselected individually so the
  rest of each module keeps its mutation coverage. Every one still runs in
  `make test` and pull-request gates; the configuration contract pins the
  omission and the deselect list
  ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The observe-hook dispatch tests survive the mutation harness:** mutmut runs
  every mutated function through a trampoline that forwards to a renamed copy
  (`x_<name>__mutmut_orig` and `x_<name>__mutmut_<n>`), so the named examples'
  spy, which attributed `inspect.isawaitable` calls by comparing code objects
  with the dispatcher's `__code__`, recorded nothing and failed the baseline.
  They now ask `cuprum/unittests/_observe_hook_dispatch_code.py`, which
  recognizes both the function's own code and the trampoline's copies, and a
  unit test pins that predicate; the examples stay selected so they can still
  kill mutants. The two oracle modules that read the scheduled coroutine's code
  object and frame locals cannot hold under the async trampoline and are
  omitted from the mutation selection only
  ([#592](https://github.com/leynos/cuprum/issues/592)).
- **The mutation caller adopts the shared environment preflight:** the
  mutation-testing caller now pins the shared revision that consolidates
  mutation preflight, and passes `preflight: true`. Before mutmut enumerates a
  mutant, the preflight checks the new `[tool.mutation-preflight]` declaration,
  whose `sandbox_paths` repeat the `also_copy` inventory, against the copy
  contract of the pinned mutmut release; a path the run will not materialize
  fails as a named finding. A declared `makefile-dry-run` check runs inside a
  fresh sandbox copy and fails there when a root-relative Makefile input is
  missing, and a `make` requirement records the executable the baseline
  invokes. Because the pinned revision publishes its preflight report and a
  failing baseline's bounded, `always()`-uploaded diagnostics itself, the
  caller's own `baseline-diagnostics` job is removed
  ([#592](https://github.com/leynos/cuprum/issues/592)).
- **Synchronous entry points refuse a running event loop explicitly:**
  calling `SafeCmd.run_sync()`, `SafeCmd.run_bytes_sync()`,
  `Pipeline.run_sync()`, or `Pipeline.run_bytes_sync()` from inside a coroutine
  now raises the new `RunningEventLoopError`, a `RuntimeError` subclass whose
  message names `run()` or `run_bytes()`. Previously the call failed with
  `asyncio`'s own `RuntimeError` and discarded an un-awaited coroutine, which
  also emitted a `RuntimeWarning`. The users' guide now states that the
  synchronous entry points own the loop they create and that async callers must
  await the asynchronous alternative
  ([#663](https://github.com/leynos/cuprum/issues/663)).
- **`lines()` shields echoed output behind a GitHub Actions lease:** a
  configured presentation sink now opens when iteration begins and closes on
  every teardown path — exhaustion, early close, and cancellation — so
  `RunOutputOptions(group=True)` releases its stop-commands lease after the
  child's output and a failed stream is annotated. Previously the line path
  never opened the sink, so child output reached the job log as live workflow
  commands and could close the group or forge an annotation
  ([#547](https://github.com/leynos/cuprum/issues/547)).
- **`rsync_sync()` refuses remote operands (breaking):** both operands are now
  checked against rsync's own grammar as well as the generic safe-path policy.
  A colon before the first `/` (`host:path`, `user@host:path`,
  `host::module/path`, `[::1]:path`) and any `rsync://` prefix are rejected,
  whether or not `allow_relative=True` is set. Previously those spellings
  passed validation and rsync read them as a remote endpoint, so a value that
  looked like a local path could start a network transfer. `safe_path()` also
  decides absoluteness with the running host's grammar now, so a Windows drive
  prefix is rejected on POSIX instead of being accepted as absolute.
- **A failed start no longer leaves a spawned child running:** a synchronous
  observe hook that raises on `start`, or a failure while the child's stdin
  writer or stream consumers are being set up, now terminates and reaps the
  child, releases its pipes, settles the tasks that had already started, and
  removes any capture spill file before the original error propagates.
  Previously the caller saw the failure while the child kept running unowned. A
  reclaim step that fails is still reported on both diagnostic channels — a
  `cuprum.reclaim` warning and a `teardown_error` observe event — and
  `cuprum_teardown_errors_total` gains an `operation` label naming the failed
  step, so an incomplete reclaim is visible rather than silently suppressed
  ([#545](https://github.com/leynos/cuprum/issues/545)).
- **An early-closing pipeline stage releases its upstream producer:** when the
  Python pump's bounded post-close drain times out, the pump now attempts to
  close the upstream reader transport before pipeline completion waits for
  every stage. When that close succeeds, the producer's next write meets a
  broken pipe, so a stage that would otherwise keep writing into a pipe nobody
  reads normally exits, and the pipeline settles inside its own timeout. The
  release is best-effort: a close that is skipped or fails, or a producer that
  ignores the broken pipe, may leave the stage running, so a run that must
  settle whatever the producer does still needs a pipeline timeout. A
  downstream stage that has already exited keeps its own result and exit
  status, while fail-fast may terminate one that has stopped reading but is
  still running. Only the timed-out drain path changes, and every fallback hop
  inherits the rule, since all of them reach `_pump_stream`
  ([#552](https://github.com/leynos/cuprum/issues/552)).

## [0.2.0-beta2] - 2026-10-18

_Applications upgrading from 0.1 should follow the
[0.2.0 migration guide](docs/v0-2-0-migration-guide.md)._

<!-- markdownlint-disable-next-line MD024 -->
### Changed

- **Builder keywords named after execution options are rejected (breaking):**
  `sh.make()` builders serialized every keyword into a child `--name=value`
  argument, so `python("-c", script, cwd=repo_dir)` produced `--cwd=<path>`
  instead of changing the child's working directory —
  `git("tag", cwd=repo_dir)` ran in the ambient directory, and a tool that
  ignores unknown flags succeeded in the wrong place with no error. The builder
  now raises `TypeError` for the `ExecutionContext` field names (`env`, `cwd`,
  `cancel_grace`, `native_pump_cleanup_grace`, `timeout`, `stdout_sink`,
  `stderr_sink`, `encoding`, `errors`, `tags`, `env_mode`, `process_group`) and
  for `run_sync`'s parameters (`output`, `timeout`, `context`, `stdin`), with a
  message naming the correct spelling:
  `cwd is an execution option; pass ExecutionContext(cwd=...) to run_sync`.
  Pass the value to `run_sync(context=..., timeout=..., stdin=...)` instead. A
  command line that genuinely takes such a flag still receives it positionally
  (`python("--cwd=<dir>")`), and names merely resembling the reserved ones —
  `working_dir`, `stdin_file` — keep rendering as flags
  ([#513](https://github.com/leynos/cuprum/issues/513)).
- **`bytes` builder arguments are rejected (breaking):** `sh.make()` builders
  and `build_argv` raise `TypeError` for a `bytes` value in any position,
  instead of passing its `repr` — `b'release'` rather than `release` — to the
  child. Decode caller-held filesystem bytes with `os.fsdecode()` first
  ([#512](https://github.com/leynos/cuprum/issues/512)).
- **Builder arguments are a typed contract (breaking):** `sh.make()` builders
  accept exactly the new public `ArgValue` alias,
  `str | int | float | bool | pathlib.Path | os.PathLike[str]`, and
  `SafeCmdBuilder` becomes a protocol that states it, so a static checker
  rejects an unsupported argument at the call site. At run time any other type
  raises `TypeError` naming the type rather than reaching the child as its
  `repr`, and a `__fspath__` returning `bytes` is rejected likewise
  ([#483](https://github.com/leynos/cuprum/issues/483)).
- **`sh.make` resolves the active scoped catalogue (breaking):** When no
  `catalogue` argument is supplied, `sh.make` now resolves the innermost active
  `scoped(catalogue=...)` before falling back to `DEFAULT_CATALOGUE`, which
  applies only outside any catalogue scope. A call that previously inherited
  `DEFAULT_CATALOGUE` inside a catalogue scope which does not contain the
  program now raises `UnknownProgramError` when the builder is created, rather
  than at run time. Code that builds from a catalogue the enclosing scope does
  not allow, or that relies on the default catalogue inside a catalogue scope,
  needs an explicit `catalogue=` argument. A scope carrying only an allowlist
  (`ScopeConfig(allowlist=...)`) leaves the active catalogue unchanged. The
  resolved catalogue is bound to the builder, so it survives the scope's exit;
  see [Two enforcement points](docs/users-guide.md#two-enforcement-points) for
  how this interacts with the allowlist check at run time
  ([#514](https://github.com/leynos/cuprum/issues/514)).
- **New `ExecPhase` value (breaking for fail-closed hooks):** `settled` closes
  each observed execution exactly once and carries a bounded `terminal_outcome`
  (`exit_zero`, `exit_nonzero`, `timeout`, `cancelled`, or `error`), including
  spawn failures and cancellations. Exhaustive hooks must handle the new phase.
  Catalogue lookup and allowlist validation happen before observation and are
  outside this contract. The bundled adapters now account terminal outcomes from
  `settled`: `cuprum_failures_total` counts every outcome except `exit_zero`,
  so timeouts, cancellations, and spawn failures are included, and
  `cuprum_duration_seconds` is observed from `settled`, while `TracingHook`
  closes its spans there ([#441](https://github.com/leynos/cuprum/issues/441)).
- **New `ExecPhase` value (breaking for fail-closed hooks):** `ExecPhase`
  gains `group_teardown`, published when a teardown leaves an outcome Cuprum
  could not resolve: a refused signal, an unsignalable process group, or a
  capped settlement wait. It carries `owns_group`, a bounded `group_outcome`,
  and `settle_s`. Exhaustive hooks must handle the new phase
  ([#438](https://github.com/leynos/cuprum/issues/438)).
- **New `ExecPhase` value (breaking for fail-closed hooks):** `ExecPhase`
  gains `stdio_error`, published beside the caller-visible exception when a
  standard-stream step fails: the stdin producer, the encoder, opening a
  redirect file, or flushing a borrowed file object. It carries a bounded
  `error_category`, which also labels the new `cuprum_stdio_errors_total`
  counter. `stdin_error` gains the `early_close` operation. Exhaustive hooks
  must handle the new phase
  ([#445](https://github.com/leynos/cuprum/issues/445)).
- **Windows native I/O accepts only synchronous-compatible handles:** A direct
  native-shim caller that supplies a raw Windows handle is now rejected
  deliberately, and the rejection is counted as
  `RustPumpHandoffOutcome.WINDOWS_RAW_HANDLE_REJECTED`
  (`windows_raw_handle_rejected`) on `cuprum_rust_pump_handoff_total`. Normal
  pipeline hops still fall back to the Python pump; dashboards and exhaustive
  outcome handling need the new value
  ([#428](https://github.com/leynos/cuprum/issues/428)).
- **`Pipeline` moves to `cuprum.sh.pipeline`:** The `Pipeline` class left
  `cuprum/sh/safe_cmd.py`, which now holds only `SafeCmd`. `SafeCmdBuilder` is
  unaffected and stays in `cuprum/sh/builder.py`, where it already lived.
  `cuprum.sh.Pipeline`, `cuprum.Pipeline`, the `|` operator, and type
  resolution all still work as before. The one observable difference is
  `Pipeline.__module__`, which now names the new module rather than
  `cuprum.sh.safe_cmd`. Each of the two modules imports the other at the foot
  of its file, after the class it defines exists, so `typing.get_type_hints`
  still resolves the names in their quoted annotations. The split is what made
  room for `SafeCmd.start()`, which this release adds: with `Pipeline` in its
  own module, `safe_cmd.py` had 257 lines, so the 84 that `start` then
  contributed left it at 341 rather than carrying it past the repository's
  400-line module ceiling. See the
  [ADR-007](docs/adrs/adr-0007-subprocess-execution-module-boundaries.md)
  addendum of 2026-10-12 for the deferred-import direction the two classes now
  take.
- **The spawn seam moves to `cuprum._subprocess_spawn`:**
  `_SubprocessExecution`, `_spawn_subprocess`, and `_start_owned_process` left
  `cuprum/_subprocess_execution.py`, which had grown past the 400-line module
  ceiling, and `cuprum._subprocess_execution` re-exports the bundle and the
  stream-wiring names so existing importers are unaffected. `_spawn_subprocess`
  is deliberately _not_ re-exported: the name is resolved from its own module's
  globals, so a patch applied to a copy would leave the real spawn running.
  Code that refuses a spawn patches the module whose globals resolve the seam
  for the path it is intercepting: `cuprum._subprocess_spawn` for `run()` and
  `cuprum._line_stream.coordinator` for `lines()`, while `SafeCmd.start()`
  resolves it through `cuprum._process_handle.tasks`. See the
  [ADR-007](docs/adrs/adr-0007-subprocess-execution-module-boundaries.md)
  addendum of 2026-10-11.
- **Line-callback event emission stops rebuilding invariant metadata:** The
  observe-hook path resolved `program`, `argv` (including the full
  program-prefixed tuple), `cwd`, `env`, `pid`, tags, and the execution
  correlation token once per _line_, inside the same per-line `_EventDetails`
  construction. A private `_LineEventEmitter` now binds them once per observed
  stream, after spawn when the `pid` is known, and each line adds only the line
  text and a fresh monotonic timestamp to a fresh frozen `ExecEvent`. The
  observable contract is unchanged: the same payloads and field order, a
  distinct event object and clock read per line, unchanged hook ordering and
  failure propagation, and the same dispatcher. On the wrap-76 callback
  workload the construction share of the consume subtree fell from 34.2928% to
  29.9087% (median of three matched pairs) and median wall time fell 30.96%
  profiled and 26.28% unprofiled. The gain is concentrated in line-callback
  workloads; see the
  [evidence record](docs/tee-hotpath-line-event-emission-5-2-1.md) and the raw
  captures under
  [`docs/profiling/5-2-1-line-event-emission/`](docs/profiling/5-2-1-line-event-emission/README.md).

<!-- markdownlint-disable-next-line MD024 -->
### Added

- **Streaming stdin:** `stdin=StdinStream(chunks=...)` feeds a child from an
  async producer of `str` or `bytes` chunks, pulling each chunk only after the
  previous write has drained, so large input never has to be held in memory. A
  producer failure terminates the child and raises `StdinSourceError` with the
  original exception chained; a child that closes stdin early is not an error
  ([#445](https://github.com/leynos/cuprum/issues/445)).
- **Standard-stream redirection:** `RunOutputOptions.stdout` and `.stderr`
  accept a `StdioTarget` that sends the stream to a pipe, the parent's own
  stream, a file Cuprum opens and closes, or a descriptor the caller owns.
  Contradictory combinations, such as capture with a redirected stream or one
  path for both streams, raise `ValueError` before the spawn. File and
  descriptor targets require POSIX
  ([#445](https://github.com/leynos/cuprum/issues/445)).
- **Opt-in telemetry redaction:** `RedactionPolicy` applies caller-configured
  literal and regular-expression rules to selected text in structured logging,
  tracing, plain-text start records, explicit or argv-derived GitHub Actions
  titles, and observation consumers wrapped with `redacting_hook`. It is inert
  unless configured, does not discover unconfigured secrets, and never changes
  command execution or captured results. Each destination opts in
  independently; overlapping or adjacent rule matches are merged against the
  original text before the opaque mask is inserted. Redaction failures raise
  `RedactionError` without falling back to raw text. Metrics remain unchanged
  with bounded labels ([#442](https://github.com/leynos/cuprum/issues/442)).
- **Scoped executable bindings:**
  `bind_executable(program, path_or_resolver, *, allow_relative=False)` binds a
  catalogued program to the executable it should run inside the enclosing
  scope, so a pinned absolute path, a virtual-environment interpreter, or a
  controlled test replacement no longer has to become the program's catalogue
  identity. The logical `Program` still governs the allowlist, project
  metadata, and telemetry, while the binding decides only what a _permitted_
  program executes; resolution therefore happens strictly after allowlist
  enforcement, and a refused program never calls its resolver. `ExecutablePath`
  and `ExecutableBinding` are the value types, `resolve_binding` the pure
  resolution helper, `InvalidExecutableBindingError` the rejection, and
  `merge_executable_bindings` the overlay-only composition rule.
  `CuprumContext.resolve_executable()` inspects the effective binding without
  running anything. The path argument accepts any `os.PathLike`, not only
  `pathlib.Path`, so a `PurePosixPath` binds the way `executable_path()`
  already accepted it; a value that is neither path-like nor callable is
  rejected with `TypeError` instead of being stored as a resolver that fails at
  spawn time. A resolver must return a `str`, so a resolver returning `None`
  cannot be mistaken for "no binding" and silently run the catalogued name
  instead. `resolve_binding()` raises `TypeError` for any other result; every
  execution instead reports a wrong return type, or a resolver that raises, as
  `ExecutableResolutionError`, naming the logical program and chaining the
  original exception. `ExecEvent` and `CommandResult` gain `resolved_path`,
  carrying the executed executable or `None` when nothing was bound; the
  logging adapter projects it as `cuprum_resolved_path` and the tracing adapter
  as `cuprum.resolved_path`, and it is deliberately absent from the metrics
  labels, which stay low-cardinality. `ExecEvent.cwd` reports the directory the
  caller configured, normalized as a `Path`; only a relative _binding_ is
  anchored at the execution's directory, and that anchoring is not reflected
  back onto the event. Path validation is advisory: construction rejects an
  empty path, a relative path unless `allow_relative=True`, and NUL or `..`
  segments, but it cannot close the window between the check and the `exec`, so
  filesystem ownership, permissions, and read-only deployment remain the
  operator's responsibility
  ([#440](https://github.com/leynos/cuprum/issues/440)).
- **Opt-in process-group ownership:**
  `ExecutionContext(process_group=ProcessGroupPolicy.OWN_GROUP)` opts in; the
  field accepts a `ProcessGroupPolicy`. `INHERIT` remains the default and tears
  down only the direct child, exactly as before. `OWN_GROUP` spawns the child
  as its own session and process-group leader on POSIX (`PGID == PID`) and
  tears the whole group down through `os.killpg`, so a descendant the direct
  child left behind — including one that ignores `SIGTERM` and keeps an
  inherited pipe open — is reclaimed and the run settles within the documented
  bounds instead of waiting out the drain's grace window. For an owning run,
  settlement is the group rather than the direct child, so a descendant is
  still reached after the child has exited and even after it has been reaped;
  `INHERIT` keeps the direct-child-only behaviour, where a reaped child settles
  the run and no group is signalled. Only the group the spawn created is
  signalled, so unrelated processes and the caller's own group are untouched.
  The guarantee is bounded and stated as such: a descendant that leaves the
  group with `setsid()` or `setpgid()` is out of reach, as are ancestors and
  siblings. `OWN_GROUP` raises `ValueError` on Windows, which has no POSIX
  process groups and would need a Job Object whose assignment cannot be made
  atomic with process creation, so containment could begin only after a child
  might already have spawned a descendant. A teardown signal the kernel refuses
  with an `OSError` wider than the tolerated race — a group this process may
  not signal, or a name already handed on — is reported as
  `cuprum.teardown_signal_failed`, naming the signal, so a failed teardown is
  not read as an orderly one; a target that had already gone stays silent, as
  that race is expected. The refusals, an unsignalable group, and a capped
  post-`SIGKILL` settlement are each published as a `group_teardown` execution
  event besides the record, carrying a bounded outcome category. The metrics
  adapter projects that event to `cuprum_group_teardowns_total{outcome}` and,
  on the settlement timeout alone, a `cuprum_group_settle_seconds` histogram,
  so a teardown that left a process alive is a countable series. See
  [ADR-021](docs/adrs/adr-0021-process-group-ownership.md)
  ([#438](https://github.com/leynos/cuprum/issues/438)).
- **`EnvMode`:** Select inherited, additive-overlay, or replacement child
  environments without mutating process-global state
  ([#434](https://github.com/leynos/cuprum/issues/434)).
- **`UNSET`:** Explicitly remove an inherited variable while composing a child
  environment ([#434](https://github.com/leynos/cuprum/issues/434)).
- **`env_mode` fields:** `ScopeConfig`, `CuprumContext`, and
  `ExecutionContext` now carry the selected environment policy
  ([#434](https://github.com/leynos/cuprum/issues/434)). The effective policy
  also reaches observers: `ExecEvent` carries an `env_mode` field on every
  phase, which the logging and tracing adapters project as an extra and a span
  attribute. The metrics adapter labels `cuprum_executions_total` and
  `cuprum_failures_total` with it, so a non-zero exit under a replacement
  policy is distinguishable from an ordinary overlay one. A spawn failure — for
  example, a replacement policy whose missing `PATH` leaves a bare program name
  unresolvable — emits no `start` or `exit` event, but is still counted through
  its `settled` event. The per-line stream counters deliberately omit the
  label, because a line's environment says nothing that its execution's mode
  does not already carry.
- **`SafeCmd.start()`:** Start a command and hold it. The child is spawned and
  its PID announced before the call returns, so the caller decides what happens
  next, and an owned `RunningCommand` is returned rather than a
  `CommandResult`. A spawn that cannot start belongs to `start()` itself: it
  raises the failure the spawn produced — `FileNotFoundError` for an absent
  executable, for instance — and returns no handle, so there is no orphaned
  child to own and nothing for the caller to clean up. Await its `wait()` for
  the outcome — with an optional deadline, whose expiry stops the child exactly
  as a timed-out `run()` does and raises `TimeoutExpired` carrying the output
  captured before it, while the outcome of the child it stopped is recorded for
  every later `wait()`, `terminate()`, `kill()`, or teardown on the same handle
  — or read the settled outcome from `result`. Deliver a POSIX signal with
  `signal()` without settling the run; stop the child gracefully with
  `terminate()` (`SIGTERM`, the cancel grace, then `SIGKILL` if it is still
  there); or compel it with `kill()`, which sends `SIGKILL` without asking so
  the recorded outcome reports the forced signal rather than whichever one
  happened to end the child. Signals are never the caller's race to lose: a
  child that has already exited raises `SignalAfterExitError`, and a platform
  with no route to a caller-named signal raises `UnsupportedSignalError`. The
  refusal holds for every collection the handle's own reap performs: where the
  platform can be asked, the delivery is checked against the kernel as well as
  the published exit code; where it cannot be asked, the check collects the
  exited child instead, so the refusal still names how the child ended rather
  than a placeholder. On every platform the check is taken together with the
  kill under the reaper's own lock, so the handle's own reap cannot free a PID
  between them — whether the reap waits for the child and collects once, or
  polls to collect it because the platform cannot say when it is waitable, and
  whether the collection happens in the reap or in the delivery's own guard. A
  collection the handle does not own is a separate matter: it belongs to code
  the library cannot serialize against, and a refusal cannot always name the
  code for one. Where nothing was published, it reports `-1` rather than
  inventing an exit status. Using the handle as an `async with` block settles
  the run on every exit — a child still running is torn down the same way a
  cancelled `run()` does, `SIGTERM`, the cancel grace wait, then `SIGKILL` —
  and never suppresses the block's own error. Every control operation is
  idempotent: a repeated or concurrent wait reports the one settlement rather
  than building a second result, and no child is left unreaped. Capture is
  forced on, so a stopped child still reports the output it produced
  ([#437](https://github.com/leynos/cuprum/issues/437)).
- **`RunningCommand`:** The owned handle `SafeCmd.start()` returns, exposing
  `pid`, `exec_id`, the settled `result`, and the `wait()`, `signal()`,
  `terminate()`, and `kill()` control operations
  ([#437](https://github.com/leynos/cuprum/issues/437)).
- **`SignalAfterExitError`:** Raised when a signal is requested for a child
  that has already exited. A `ProcessLookupError` subclass carrying the child's
  exit code and the PID it belonged to
  ([#437](https://github.com/leynos/cuprum/issues/437)).
- **`UnsupportedSignalError`:** Raised when the platform cannot deliver a
  caller-named signal, carrying the signal that was asked for and the platform
  that declined it ([#437](https://github.com/leynos/cuprum/issues/437)).
- **Control observation:** What a control operation _did_ to its child is now
  reportable, which the exit code alone cannot express — a `-15` is the same
  whether the child took the first `SIGTERM` or needed `SIGKILL` after its
  grace window ran out, and a stop refused because the child had already gone
  leaves no trace at all. `observe_control` registers a `ControlHook` on a
  context-local channel and returns a registration handle; every completed
  `signal()`, `terminate()`, and `kill()` then reports one `ControlEvent`
  carrying the closed `ControlOperation` and `ControlOutcome`, the measured
  `duration_s`, and the run's `exec_id` where the handle safely provides one,
  the `signal_number` where one was asked for, and the child's `pid` where the
  handle had one. Refusal is a first-class outcome rather than an inference
  from a missing delivery: `REFUSED_UNSUPPORTED` is a platform limitation no
  retry can fix, `REFUSED_EXITED` is an ordinary racing outcome, and each is
  paired with the public error the caller receives. Emission is fail-open, so
  an observer that raises cannot replace the refusal the caller is owed or
  interrupt the child cleanup the operation is performing; a raising hook, and
  one that returns a value rather than `None`, are reported at `WARNING` and
  the remaining hooks continue. A caller who registers nothing pays no clock
  read and allocates nothing. `record_control_events(hook)` joins the channel
  to tracing by recording each event on the execution span the run's
  `TracingHook` has already opened, keyed by `exec_id`, so an operation can
  complete after the run settles without needing a span of its own; and
  `ControlMetricsHook` projects bounded counters and a duration histogram whose
  only labels are the closed `operation` and `outcome`, re-validated against
  the enums at emission. PID reaches the event and the span event but never a
  label, because its domain is unbounded and a recycled PID would fold two
  unrelated children into one series
  ([#437](https://github.com/leynos/cuprum/issues/437)).
- **Byte-exact result mode:** `SafeCmd.run_bytes()` / `run_bytes_sync()` and
  `Pipeline.run_bytes()` / `run_bytes_sync()` return a subprocess's output as
  the child's own bytes, through `BytesCommandResult` and
  `BytesPipelineResult`. The new classes declare the same fields as
  `CommandResult` and `PipelineResult` — measurements included — except that
  `stdout` and `stderr` are `bytes | None`, so a binary payload survives the
  round trip instead of being decoded with a lossy error handler. Capture is
  the only thing the mode changes: text stays the default, `run()` never
  returns bytes and `run_bytes()` never returns text, echo sinks and idle
  heartbeats behave as they do in text mode, and a timeout still carries
  partial output in the same field. A caller-supplied
  `RunOutputOptions.on_line` is refused with `ValueError` before the child
  spawns, because a decoded-text callback beside a byte-exact capture would be
  a second, contradictory contract for one stream; structured observation
  registered with `sh.observe()` is unaffected and still receives decoded
  lines, since capture and line emission travel on separate channels. That
  holds even under `ExecutionContext(errors="strict")`: a byte-exact run's
  observation and echo render a _view_ of the child's bytes and replace
  undecodable input, so an ambient hook cannot raise from the read loop and
  cost the byte-exact run the bytes it had already captured.

  The replacement view is scoped to byte mode, so text mode is unchanged. A
  strict text run still raises from the line reader and from echo, exactly as
  it did before the byte-exact mode existed; its views decode under
  `ExecutionContext.errors` in step with the capture. Only a byte-exact run
  gets the non-aborting view, and only where the capture is the child's own
  bytes.

  An external cancellation re-raises `asyncio.CancelledError` rather than being
  reported as a timeout.

  The mode an execution used is observable. `ExecEvent` carries a
  `capture_mode` field on every phase — `CaptureMode.TEXT` or
  `CaptureMode.BYTES` — for the reason `env_mode` is carried: the mode is
  resolved before the child spawns and describes the whole execution rather
  than one measurement, and without it a byte-exact run and a text run of the
  same command are identical in every counter and span attribute, leaving a
  timeout or teardown failure unattributable to the mode that hit it. It is a
  trusted typed field rather than an observation tag, since a caller may shadow
  any tag key. The logging adapter projects it as `cuprum_capture_mode`, the
  tracing adapter as `cuprum.capture_mode`, and the metrics adapter as a
  `capture_mode` label on `cuprum_executions_total` and
  `cuprum_failures_total`. Only the mode travels; no captured payload, argument
  vector, or other unbounded value joins it. Two mode-boundary diagnostics are
  recorded without rendering their inputs: a refused `on_line` logs the mode it
  turned away, and a mode/payload invariant mismatch logs the mode, stream, and
  the two types ([#444](https://github.com/leynos/cuprum/issues/444)).
- **Opt-in recovery from a closed echo destination:** A presentation sink whose
  destination has closed reports `BrokenPipeError`, which aborted the run and
  took the otherwise-captured result with it. Passing
  `RunOutputOptions(broken_pipe_policy=BrokenPipePolicy.BEST_EFFORT)` now
  disables echoing for the affected stream only, so capture, line observation,
  and child reaping continue and `run_sync` still returns a `CommandResult`
  carrying one `RelayFallback` whose `error_category` is `broken_pipe`. The
  transition is reported once through `CommandResult.relay_fallbacks` /
  `PipelineResult.stages[i].relay_fallbacks`, the echo observation channel, and
  a structured `cuprum.stream` `WARNING`; `EchoMetricsHook` counts it on its own
  `cuprum_echo_broken_pipe_total` series, so a sink that cannot encode stays
  distinguishable from a reader that keeps disconnecting. Only
  `BrokenPipeError` is affected — any other sink `OSError` still propagates —
  and `BrokenPipePolicy.STRICT` remains the default, so every caller that does
  not opt in keeps the existing behaviour byte-for-byte
  ([#435](https://github.com/leynos/cuprum/issues/435)).
- **PEP 561 typing marker:** The package now ships `cuprum/py.typed`, so a type
  checker treats `cuprum` as a typed package and reads its annotations instead
  of falling back to `Any` for every import. The marker is empty, which under
  PEP 561 declares the package fully typed; the marker travels in the pure
  Python wheel, the native wheels, and the published source distribution
  ([#501](https://github.com/leynos/cuprum/pull/501)).
- **Source distribution and GitHub Release:** Each release now publishes a
  source distribution beside the wheels, attests build provenance for every
  file, and publishes a GitHub Release carrying the same files as PyPI.
  Building from the source distribution yields the pure Python package
  ([#488](https://github.com/leynos/cuprum/pull/488)).
- **Aggregate stream telemetry in profiling reports:** `worker-result.json`
  now reports bounded completed-operation totals, and `read-size-sweep.json`
  adds their cross-sample summary. The reports consume the opt-in production
  stream observer and add no per-read or per-chunk production telemetry
  ([#367](https://github.com/leynos/cuprum/issues/367)).
- **Documentation for 0.2.0:** The users' guide opens with a reading map,
  adds tested examples for capture and echo, the idle heartbeat, and migrating
  from `subprocess`, and documents the control, echo, and line-stream
  observation channels. The
  [0.2.0 migration guide](docs/v0-2-0-migration-guide.md) now leads with an
  upgrade checklist covering every breaking change since 0.1
  ([#634](https://github.com/leynos/cuprum/pull/634)).

## [0.2.0-beta1] - 2026-09-24

<!-- markdownlint-disable-next-line MD024 -->
### Fixed

- **Capture preserved when echo sinks reject unicode:** A text-only echo sink
  whose encoding cannot represent the subprocess output (for example a Windows
  CP1252 console echoing UTF-8 `ś`/`ń`) no longer aborts stream draining with
  an escaping `UnicodeEncodeError`. Echoing is disabled for only the affected
  stream while capture completes, a `cuprum.stream` `WARNING` records the first
  failure, sinks exposing a binary `buffer` keep receiving the original bytes,
  and other I/O errors still propagate [^1]. Registering `EchoMetricsHook` via
  `cuprum.echo_observation.observe_echo` additionally counts one
  `cuprum_echo_encoding_failures_total` increment per affected stream, labelled
  only by the bounded `stream` (`stdout` or `stderr`) and `error_category`
  (`unicode_encode`) values; the hook is opt-in and no payload or sink metadata
  becomes a metric label.
- **`IOOptions(echo=True)` echoes again:** The deprecated compatibility alias
  overrode the new per-stream resolver with a warning-only initializer, so
  `IOOptions(echo=True)` left both streams silent. It now resolves the
  inherited per-stream fields before emitting the deprecation warning.
- **Native pump no longer wedges a hop it could not duplicate:** Extracting a
  transport's descriptor and duplicating it for the Rust worker are separate
  steps, so a short-lived process whose descriptor asyncio closed in between
  used to fail the duplication. That failure was re-raised, which left the
  writer transport open — the downstream stage never saw EOF and the pipeline
  hung until its deadline. The failure now declines the fast path instead and
  the hop completes on the Python pump, reported like any other decline with a
  `duplicate_fds_unavailable` reason and a `duplicate_writer_failed` hand-off
  outcome. Two failures still report to the caller: an executor rejection, and
  a failure to duplicate descriptors Cuprum already owns, which means
  descriptor exhaustion rather than a race. Those now close the writer
  transport before the error propagates, so a downstream stage exits and the
  failure reaches the caller instead of the pipeline waiting out its deadline.
  Intermittent pipeline hangs on `auto` or `rust` backends are what this
  addresses.
- **Native pump workers are pooled instead of one thread per hop:** Repeated
  native hand-offs used to start a thread per submitted pump and never reclaim
  it, so a long-lived process with many pipelines grew a thread for every hop
  ever taken. Submitted pumps now run on a small pool that keeps up to four
  idle workers for reuse and lets the rest exit once their pump settles.
  Concurrency stays unbounded by design: a native pump cannot finish until a
  later hop in the same pipeline drains its pipe, so queueing a submission or
  waiting for a free worker would deadlock the very pipelines the pool exists
  to serve. Only idle retention is bounded, and `submit` never blocks.
- **Deferred native-pump cleanup releases its paused reader:** When a
  cancellation's cleanup grace expires before the Rust worker settles, the
  caller now closes the paused reader transport at expiry, while its event loop
  can still run the close, rather than leaving it for the completion callback
  that outlives that loop. A hop that was only paused kept its descriptor and
  its subprocess transport alive past `loop.close()`, which surfaced later as
  an unclosed-transport report and a `RuntimeError: Event loop is closed`
  raised from the transport's own finalizer. The deferred callback still closes
  its borrowed worker reader, restores callback-owned state, and emits
  `cleanup_deferred`; resuming the already-closed transport is a no-op. A
  release that fails is recorded at `DEBUG` as `rust_pump_teardown_failed` with
  `cuprum_site="reader_close"`.
- **Shutdown signals from pump hooks are no longer lost on hand-off:** A
  `KeyboardInterrupt`, `SystemExit`, or `asyncio.CancelledError` raised while a
  pump hook observed a `handoff` event used to be logged as
  `pump_handoff_observer_failed` and discarded, contrary to the pump channel's
  contract that shutdown signals always propagate. Hand-off events now follow
  the same policy as every other pump event: ordinary hook exceptions are still
  reported and absorbed, while shutdown signals reach the caller.
- **Native wheels cover every supported Python:** Releases built native wheels
  for CPython 3.13 only, so installations on 3.12 and 3.14 silently fell back
  to the pure Python wheel and lost Rust acceleration. The extension now
  targets the CPython 3.12 stable ABI, so each platform's single `cp312-abi3`
  wheel loads on 3.12 and every later version. Free-threaded builds still use
  the pure Python wheel. See ADR-016.

<!-- markdownlint-disable-next-line MD024 -->
### Added

- **`ProgramCatalogue.from_project()`:** Build a single-project catalogue from
  an existing `ProjectSettings` without repeating the
  `ProgramCatalogue(projects=(...))` wrapper
  ([#374](https://github.com/leynos/cuprum/issues/374), part of
  [#361](https://github.com/leynos/cuprum/issues/361)).
- **`ProgramCatalogue.from_programs()`:** Build the single-project catalogue
  that a standalone script needs from its programs alone — for example
  `ProgramCatalogue.from_programs("git", "cargo")` — instead of spelling out
  `ProjectSettings` and the `ProgramCatalogue(projects=(...))` wrapper.
  Programs may be `Program` values or strings, the default project name joins
  their base names with `-`, and `name=` overrides it. An empty call raises
  `ValueError`, while a repeated program still raises `DuplicateProgramError`.
  `ProjectSettings.documentation_locations` and `noise_rules` now default to
  empty tuples, so a project that needs neither can omit them
  ([#396](https://github.com/leynos/cuprum/issues/396)).
- **Command execution measurements:** `CommandResult` now includes the
  wall-clock `started_at` timestamp and monotonic `duration`, plus child user,
  system CPU-time, and maximum RSS fields where the platform can attribute
  usage to the reaped child. Linux and macOS direct commands use child-specific
  `wait4` results; Linux RSS is normalized from KiB to bytes and macOS RSS is
  already in bytes. Platforms without that interface retain aggregate CPU-only
  accounting and leave `max_rss_bytes` as `None`; Windows and pipeline stages
  leave all three resource fields as `None`. Existing six-argument positional
  construction remains valid, with timing fields defaulting to `0.0`. The
  terminal `exit` event also carries these figures, plus a
  `resource_usage_mode` naming their source; the logging and tracing adapters
  project them as extras and span attributes. The metrics adapter adds
  `cuprum_resource_usage_measurements_total` and the three
  `cuprum_child_max_rss_bytes`, `cuprum_child_user_cpu_seconds`, and
  `cuprum_child_system_cpu_seconds` histograms, each carrying a
  `resource_usage_mode` label.
- **Idle heartbeat for quiet children:** `RunOutputOptions` accepts
  `idle_after` and `on_idle`, so a run that produces no output for a given
  number of seconds says so instead of leaving a blank CI log to be
  interpreted. With `idle_after` set and no callback, Cuprum writes one bounded
  keepalive line — `[cuprum] still running cargo (idle 30s, total 4m10s)`, at
  most 512 bytes including its newline, ASCII-safe and control-safe — to the
  parent's stderr, reporting the total elapsed time and the time since the last
  observed output and repeating for each further interval of silence; any
  output on a monitored stream resets the interval. `on_idle` receives the same
  two durations as a synchronous `(elapsed_total, elapsed_idle)` callback and
  replaces the built-in line rather than joining it. A callback that raises an
  ordinary exception, or a diagnostic destination that refuses the line,
  disables the channel for the remainder of that run with one sanitized
  `cuprum.idle` warning; the child's exit status, capture, and echo are
  unchanged, and `KeyboardInterrupt` and `SystemExit` are not absorbed. A
  callback that returns a value instead of `None` — including a synchronous
  wrapper around an asynchronous one, which returns a coroutine — is reported
  once and then silences the channel for the remainder of the run, on the same
  terms as a raising callback rather than repeating the report every interval.
  The keepalive starts a fresh line whenever the echo it would otherwise join
  ended mid-line, including when a caller points `stdout_sink` and
  `stderr_sink` at one sink and the child's newline-less stdout shares the
  diagnostic's destination. A pipeline reports one aggregate clock over its
  outward-facing output — the final stage's stdout and every stage's stderr,
  never inter-stage transfers — labelled `pipeline output idle`. The feature is
  off by default, adds no timer, task, or pipe to a run that does not ask for
  it, never terminates a process, and never extends a timeout. A run may watch
  its streams without retaining them: `capture=False, echo=False, idle_after=…`
  drains them while leaving `stdout` and `stderr` as `None`. A value that
  converts to a float but is not one — the string `"30"`, say — is normalized
  at construction rather than accepted and then left for the schedule's
  arithmetic to reject from inside the run. The built-in line is written to the
  configured `stderr_sink` synchronously on the run's event loop, so that sink's
  `write` and `flush` must return promptly. The heartbeat reports absent
  output, not absent progress, so it is never a deadlock diagnosis
  ([#359](https://github.com/leynos/cuprum/issues/359)).

- **Bounded mirrored lines:** `RunOutputOptions.max_echo_line_bytes` defaults to
  64 KiB and limits each echoed logical line, including retained child bytes,
  the encoded truncation marker, and its line ending. Captured output remains
  complete. Set the option to `None` to restore chunk-for-chunk mirroring. The
  preferred marker is `… [truncated N bytes]`; sinks whose encoding cannot
  represent the ellipsis receive the ASCII-compatible `... [truncated N bytes]`
  marker instead. A bound too small for the complete marker or a CRLF ending
  abbreviates the echoed marker or omits the ending to preserve the bound.
  Truncation is also reported through the echo observation channel with its
  stream and dropped-byte count.
- **Per-stream echo control while capturing:** `RunOutputOptions` accepts
  `echo_stdout` and `echo_stderr`, each defaulting to the existing `echo`
  shorthand, so a caller can capture a stream silently while the other still
  mirrors to the parent — for example, capturing the `cargo metadata --locked`
  JSON document without printing it to a CI log. Capture stays a single joint
  boolean and continues for a stream that is not echoed; `ConcurrentConfig`
  forwards the same per-stream fields, which are keyword-only, so positional
  callers keep binding `context` and `fail_fast` as before. The change is
  additive: existing `echo=True` callers resolve both streams to `True` exactly
  as before.
- **`SafeCmd.lines()`:** Iterate a command's decoded output lines as they
  arrive. Each yielded `LineEvent` carries the stream it arrived on (`stdout` or
  `stderr`), monotonic seconds since the command started (`at`), and the
  decoded text without its line terminator. Lines preserve arrival order within
  each stream; capture and echo stay governed by the usual `RunOutputOptions`
  and are not disabled by iterating. After iteration completes, the returned
  `LineStream` exposes the run's `CommandResult` on its `result` attribute.
  Cancelling a task that is iterating `lines()`, or closing the `LineStream` via
  `aclose()` or an `async with` block, tears the subprocess down the same way
  a cancelled `run()` does: `SIGTERM`, the cancel grace wait, then `SIGKILL`.
  Breaking out of the loop on its own does not: `async for` never closes a
  custom iterator, so the stream must be closed. Timeouts behave identically to
  `run()`.
- **`LineEvent`:** The frozen payload a line observer receives, carrying
  `stream`, `at`, and `text`.
- **`LineHook`:** The synchronous callable type a line observer must satisfy.
- **`LineStream`:** The async iterator `SafeCmd.lines()` returns, exposing
  the final `CommandResult` once iteration completes.
- **`LineStreamName`:** The closed literal type of a line event's stream
  name (`"stdout"` or `"stderr"`).
- **`RunOutputOptions.on_line`:** Register a synchronous line callback that
  receives the same `LineEvent` values while `run()` executes. Independent of
  `capture` and `echo`; registering it keeps the stream on the Python pathway.

- **Per-command echo-fallback diagnostics:** Every `CommandResult` — including
  each pipeline stage's result — now carries `relay_fallbacks`, a defaulted
  trailing tuple of frozen `RelayFallback` records (`stream` and
  `error_category`, reusing the existing echo vocabulary) describing the
  handled echo-disablement transitions of that command's own streams: one
  record per affected drain, ordered stdout-then-stderr, empty when nothing was
  handled, and never affecting `exit_code` or `ok` [^2]. Diagnostics are
  collected without a registered observer and with capture disabled, are
  isolated per command, stage, and nested or concurrent run, and on a timeout
  or cancellation that prevents a result the already-emitted echo events stay
  available through `observe_echo` with no new exception payload fields. The
  `cuprum.stream` warning for this transition now carries only stable
  categorical extras (`cuprum_operation`, `cuprum_stream`, `cuprum_transition`,
  `cuprum_error_category`) and no longer attaches the exception object or sink
  encoding: `UnicodeEncodeError.object` retains the rejected input, so neither
  the payload nor the original exception may reach the log, the events, or the
  result records, and metric labels stay bounded. Lading can consume these
  records and the existing echo observation channel
  ([lading#253](https://github.com/leynos/lading/issues/253)); this alone does
  not let Lading delete `stream_relay.py`, whose text-first and broken-pipe
  semantics differ from Cuprum's binary-first policy, so a linked downstream
  migration issue owns caller migration, thread-name utility removal, and the
  helper's final deletion.

- **Pipeline fail-fast telemetry:** A pipeline now emits one
  `pipeline_fail_fast` `ExecEvent`, marking a termination decision, when a
  non-final stage is the first to fail and at least one other stage is still
  running, published before every other still-running stage — upstream
  producers and downstream consumers alike — is terminated, and carrying that
  stage's existing `exec_id` alongside `stage_index`, `stage_count`,
  `exit_code`, and `duration_s`. `stage_index` and `stage_count` are typed
  fields rather than tags, so a caller that sets its own `pipeline_stage_index`
  or `pipeline_stages` tag cannot shadow the stage the pipeline actually acted
  on. `MetricsHook` counts it as `cuprum_pipeline_fail_fast_total`, labelled
  only by `program` and `project`; `TracingHook` records it as a
  `cuprum.pipeline_fail_fast` span event on the failing stage's open span; the
  structured logging adapter renders it at `LogLevels.fail_fast_level` (WARNING
  by default).

- **`observe_pump`:** Register a hook for Rust-pump routing events in the
  current context, returning a detachable `PumpHookRegistration`. The channel
  is separate from `sh.observe`, so an existing observer is untouched.
- **Native Rust-pump cleanup telemetry:** Add `cleanup_started` and
  `cleanup_completed` `PumpEvent` phases, with completion-only
  `PumpEvent.duration_s`, the unlabelled `cuprum_rust_pump_cleanup_total`
  counter and `cuprum_rust_pump_cleanup_duration_seconds` histogram, and the
  cleanup `DEBUG` records. The native worker retains descriptor ownership until
  cleanup completes, so these events and records describe the
  cancellation-cleanup contract.
- **Bounded native-pump cancellation cleanup:**
  `ExecutionContext.native_pump_cleanup_grace` sets the finite, non-negative
  caller wait (0.5 seconds by default). When the grace limit expires,
  cancellation returns `CancelledError` while worker-owned descriptors remain
  quarantined until the completion callback can safely clean them up. The
  `cleanup_grace_expired` and `cleanup_deferred` pump events, together with the
  unlabelled `cuprum_rust_pump_cleanup_grace_expired_total` and
  `cuprum_rust_pump_cleanup_deferred_total` metrics, report the bounded and
  eventual outcomes. The dedicated native-pump executor is independent of
  `asyncio.run()` shutdown, so the caller-facing bound remains effective for
  synchronous execution; a late completion still finalizes descriptors after
  the originating event loop has closed.
- **`PumpEvent`:** The frozen event a pump hook receives, carrying the routing
  `phase` and, for a decline, the `reason` for the decline.
- **`PumpHook`:** The synchronous callable type a pump observer must satisfy.
- **`PumpHookRegistration`:** The handle `observe_pump` returns, usable as a
  context manager or detached explicitly.
- **`RustPumpDeclineReason`:** The closed enum of reasons an inter-stage hop
  falls back from the Rust pump to the Python one, bounding the `reason` label.
- **`UNKNOWN_DECLINE_REASON`:** The fixed label a decline carrying no recognized
  reason degrades to, so a malformed event cannot widen the label domain.
- **`PumpMetricsHook`:** A pump observer that counts routing decisions against
  any `MetricsCollector`.
- **`cuprum_rust_pump_declined_total{reason}`:** Incremented once per hop that
  fell back to the Python pump, labelled with the decline reason.
- **`cuprum_rust_pump_failed_after_cancel_total`:** Incremented once,
  unlabelled, per Rust-pump worker failure recovered after its hop was
  cancelled.

- **GitHub Actions presentation sink:** Add opt-in
  `cuprum.sinks.GitHubActionsSink`, passed via `RunOutputOptions(sink=...)` on
  command and pipeline runs. The sink activates only where workflow commands
  are meaningful: `open_session` reads `GITHUB_ACTIONS` from the parent
  environment per run and frames only on the runner's `true` value, passing
  `force=True` overrides the check for local reproduction or non-standard
  runners, and outside Actions an inactive sink writes nothing. A framed run
  writes `::group::<program args>` before the subprocess starts, shields the
  group with a random stop-commands lease so child output cannot inject
  workflow commands, and writes `::endgroup::` at teardown; a run that ends in
  a non-zero exit, timeout, or error emits exactly one `::error::` annotation
  carrying only the bounded run label and a categorical detail. Capture, exit
  codes, and returned results are unchanged, runs without a sink are
  byte-for-byte identical to before
  ([#360](https://github.com/leynos/cuprum/issues/360)).

- **Timeout and teardown telemetry:** Emit `timeout` and `teardown_error`
  `ExecEvent` phases. `timeout` carries `operation="wait"`, `error_type`,
  `timeout_s` (the configured timeout), and `timeout_mode`, which distinguishes
  an elapsed deadline from an immediate non-positive expiry; `teardown_error`
  instead carries `operation="drain"` and `error_type` (the comma-joined
  failure classes), with both timeout fields unset. Both phases are accompanied
  by a structured `cuprum.timeout` log channel, the `cuprum_timeouts_total` and
  `cuprum_teardown_errors_total` metrics counters, and ancillary tracing span
  events. Adoption is additive: existing hooks, the `TimeoutExpired` exception
  and its payload, and the `start` / `exit` events are unchanged, so no caller
  has to do anything, and telemetry failures cannot mask `TimeoutExpired` or
  `CancelledError` ([#271](https://github.com/leynos/cuprum/pull/271)).
- A public `TimeoutMode` type alias is exported from `cuprum.events`, naming
  the two stable `timeout_mode` values (`"elapsed_deadline"` and
  `"non_positive_immediate"`), and `ExecEvent.timeout_mode` is now annotated
  with it instead of a bare `str`
  ([#271](https://github.com/leynos/cuprum/pull/271)).
- **`RunOutputOptions.group` and `RunOutputOptions.annotate_failure`:** Two
  opt-in flags that frame a run on GitHub Actions with no sink to construct.
  `group=True` frames the run in a collapsible log group with its stop-commands
  lease; `annotate_failure=True` turns a failed run into an `::error::`
  annotation. They are a zero-ceremony spelling of `GitHubActionsSink`, which
  they construct and store as the run's sink, so the execution layer stays
  unaware of workflow commands and `RunOutputOptions(sink=...)` still wins
  where a caller wants the adapter directly. The flags are independent —
  annotation without framing is supported, and a suppressed group takes its
  lease with it — and inherit the adapter's environment gate, so they are inert
  unless `GITHUB_ACTIONS == "true"`. A non-`bool` `RunOutputOptions` flag raises
  `ValueError`; direct adapter toggle values retain `TypeError`. Both flags
  default to `False`, so unflagged runs are unchanged. The flags are a spelling
  of the adapter decision in
  [ADR-013](docs/adrs/adr-0013-opt-in-github-actions-presentation-sink.md),
  which records why they construct the sink rather than teach the execution
  layer workflow commands ([#375](https://github.com/leynos/cuprum/issues/375)).
- **`GitHubActionsSink` framing toggles:** The adapter's constructor takes
  `emit_group=` and `emit_annotation=` to switch the two halves of its frame
  off independently, matching the flag vocabulary above
  ([#375](https://github.com/leynos/cuprum/issues/375)).

### Breaking changes

- **`ProgramCatalogue.visible_settings` is now a property:** Prefer
  `catalogue.visible_settings` over the former callable spelling. Existing
  `catalogue.visible_settings()` callers remain supported during the next-minor
  migration and receive the same cached, read-only mapping of project names to
  `ProjectSettings`
  ([`079d6698`](https://github.com/leynos/cuprum/commit/079d6698cfdc833928628b0c3278a5cb7d646d9b)).
- **New `ExecPhase` value (breaking for fail-closed hooks):** `ExecPhase` gains
  `pipeline_fail_fast`. Observe hooks that match exhaustively on phase and
  reject unknown values will raise on it until updated, and Cuprum re-raises
  observe-hook failures rather than swallowing them. Cuprum's own adapters are
  updated in the same change; third-party hooks written the same fail-closed
  way need an explicit arm.
- **New `ExecPhase` value (breaking for fail-closed hooks):** `ExecPhase` gains
  `capture_eof_grace_expired` when a capturing timeout drain exhausts its
  bounded EOF grace with one or more readers still pending. Existing hooks that
  reject unknown phases need an explicit arm. The event adds
  `operation="drain"`, `eof_grace_s`, and `pending_readers` to the common
  `ExecEvent` fields, including `pid` and the required `exec_id`; it never
  contains captured stream payloads. `MetricsHook` counts it as
  `cuprum_capture_eof_grace_expired_total`, labelled only by `program` and
  `project`, and `TracingHook` records a correlated
  `cuprum.capture_eof_grace_expired` span event.
- **`ExecHook` import path (breaking):** Import `ExecHook` from top-level
  `cuprum` or its definition site, `cuprum.events`. The former
  `cuprum.context.ExecHook` re-export has been removed; only the import path
  changes, not the hook signature or registration behaviour.

<!-- markdownlint-disable-next-line MD024 -->
### Changed

- **Benchmark ratchet measures the pipeline, not worker start-up:** The
  `benchmark-ratchet` job compared a within-run Rust-to-Python ratio over
  payloads where the interpreter start, the `cuprum` import, and the
  per-iteration set-up were most of both means, so a runner-to-runner swing in
  that fixed cost could move the ratio past the 30% threshold on its own — the
  false positive reported against
  [PR #158](https://github.com/leynos/cuprum/pull/158) and analysed in
  [#219](https://github.com/leynos/cuprum/issues/219). The job now measures a
  single 64 MiB payload (`--ci-ratchet`, labelled `ratchet`) at five worker
  iterations and twenty hyperfine runs, where streaming dominates what is timed;
  `ci_benchmark_ratchet_profile.py` rejects any scenario outside its 32 MiB to
  128 MiB band. Both the payload change and the iteration change are
  sampling-protocol changes, so `BENCHMARK_PROFILE_VERSION` was bumped to
  `pipeline-worker-release-ratio-v5` and the rolling window refills with
  compatible `main` samples; until the second sample lands the comparison falls
  back to a single-sample bar where the flat threshold decides alone. The
  workflow's `--max-regression`, `--noise-sigmas`, and `--history-window`
  values are now pinned to `benchmarks/ratchet_history.py`'s single
  authoritative defaults by a CI contract test, and the sample-recording and
  baseline-upload steps are contract-tested to depend only on the measurement,
  never on the ratchet's verdict. `--ci-ratchet` also defaults its
  `--worker-iterations` to the count the job measures at, so a local
  reproduction records the same protocol the gate will judge rather than
  silently planning a sample the history cannot be compared against. See
  [§13.9](docs/cuprum-design.md) and the
  [noise measurements](docs/debugging/debugging-plan-2026-09-16-ratchet-overhead-noise.md).

- **Maturin 1.15.0:** The development, wheel-workflow, and composite-action
  maturin pins now agree on 1.15.0, and the PyO3 0.29 line is confirmed
  compatible with the new backend
  ([#332](https://github.com/leynos/cuprum/pull/332)).

- **Pure-Python stream read size:** The private parent-side stream read size is
  now 65536 bytes, selected from a fresh 15-round interleaved sweep. Large tee
  workloads improved by 22.9997% against the same-session 4096-byte control,
  with no measured regression across echo, text-sink, PTY, or line- callback
  scenarios. The value is not a public configuration option; see the
  [sweep record](docs/tee-hotpath-read-size-sweep-2026-08-29.md).
- **Source spelling enforcement:** Check tracked Python and Rust source as well
  as Markdown for en-GB-oxendict spelling, including code identifiers, so
  contributor changes can now fail the spelling gate on source-code drift
  ([#259](https://github.com/leynos/cuprum/pull/259)).

- **Environment overlays (breaking):** Document that scoped `env(...)` overlays
  resolve against the live `os.environ` at subprocess spawn time, so callers
  that depended on an import-time or scope-entry snapshot must pass explicit
  values through the overlay or `ExecutionContext.env` instead
  ([#175](https://github.com/leynos/cuprum/pull/175), [d2e2b92](https://github.com/leynos/cuprum/commit/d2e2b921bde69b8162ba0ca37ed68d36c5d6c8a6)).

<!-- markdownlint-disable-next-line MD024 -->
### Fixed

- **CRLF line emission at a read boundary:** A carriage return at the end of a
  stream read now remains pending until the next decoded text or end of file. A
  following line feed therefore completes the existing line rather than
  producing a spurious empty stdout or stderr line event.

- **Partial capture on timeout:** A capturing `run()` or `run_sync()` that times
  out now reports text for both streams, preserving partial output when readers
  have not yet observed EOF. The bounded drain grace avoids dependence on
  event-loop scheduling while leaving non-capturing teardown prompt
  ([#292](https://github.com/leynos/cuprum/issues/292)).

- **Repeated cancellation during teardown:** Repeated cancellation arriving
  during timeout or fail-fast teardown no longer strands a `SIGTERM`-immune
  child process; the shielded teardown wait is now retried until it completes,
  so the `SIGKILL` escalation and reap always run
  ([#271](https://github.com/leynos/cuprum/pull/271)).
- Cleanup now completes before a cancellation arriving mid-cleanup propagates.
  Stream consumers, the stdin writer, and background observe-hook tasks are
  reconciled through a shielded, cancellation-resistant wait, so a cancelled
  run no longer unwinds while the tasks it owns are still live
  ([#271](https://github.com/leynos/cuprum/pull/271)).
- An observe hook raising on a pipeline stage's terminal `exit` event during a
  timeout no longer replaces the `TimeoutExpired` nor stops the remaining
  stages emitting their `exit` events
  ([#271](https://github.com/leynos/cuprum/pull/271)).
- `TracingHook` no longer accumulates span entries for executions that never
  emit an `exit` event (external cancellation, a stdin-writer failure, or a
  terminal `teardown_error`); the registry of open spans is now bounded and
  evicts the oldest, ending it as failed
  ([#271](https://github.com/leynos/cuprum/pull/271)).

[^1]: <https://github.com/leynos/cuprum/issues/348>
[^2]: <https://github.com/leynos/cuprum/issues/356>

[0.2.0-beta3]: https://github.com/leynos/cuprum/compare/v0.2.0-beta2...v0.2.0-beta3
[0.2.0-beta2]: https://github.com/leynos/cuprum/compare/v0.2.0-beta1...v0.2.0-beta2
[0.2.0-beta1]: https://github.com/leynos/cuprum/releases/tag/v0.2.0-beta1
