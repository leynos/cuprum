# ExecPlan: Opt-in Linux supervised-descendant cleanup

## Status

ACTIVE. Commit `b82063cd8` protected post-exit diagnostic delivery. All six
local gates, CodeScene, ten required checks, 454 selected macOS cases and six
installed-wheel probes passed. The separate Python 3.13 job failed in the
live-byte shutdown scenario. Full validation of the fixture change, fresh
assessments and formal review remain open.

The [synchronous timeout fix](https://github.com/leynos/cuprum/pull/882) now
sits below [PR #794](https://github.com/leynos/cuprum/pull/794) in stack number
883. It supersedes the earlier deferral of the cancellation-resistant
`run_sync()` hook. The baseline logged timeout expiry without returning. The
isolated direct and nested callback cases now verify timeout delivery and child
reaping on both layers. The original review thread was resolved after
publication. Both layers remain under review.

## Conformance basis

- Issue [#779](https://github.com/leynos/cuprum/issues/779): add an opt-in
  Linux supervised-descendant policy at the `ExecutionContext` boundary.
- [ADR-021](../adrs/adr-0021-process-group-ownership.md): opt-in process-group
  ownership, its two-phase teardown, and its documented limits.
- [ADR-007](../adrs/adr-0007-subprocess-execution-module-boundaries.md):
  subprocess execution is split by lifecycle concern.
- [ADR-009](../adrs/adr-0009-enforce-oxford-spelling-in-source.md): en-GB
  oxendict spelling in source and documentation.
- `AGENTS.md` and the
  [documentation style guide](../documentation-style-guide.md).
- The documented limit in the [users' guide](../users-guide.md) that a
  descendant which calls `setsid()` escapes `OWN_GROUP`.

## Purpose and observable outcome

Cuprum's `ProcessGroupPolicy.OWN_GROUP` gives a run bounded termination and
reaping of the process group its child leads. A worker that starts a separate
POSIX session leaves that group, so it outlives the group leader and is outside
the guarantee. The concrete adopter is Shared Actions' coverage command, whose
Linux watchdog subreaps orphaned workers so a timed-out command cannot leave
work running.

After this change a caller can write:

```python
ExecutionContext(process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS)
```

and observe, on Linux:

- command output, exit status, and resource usage are unchanged;
- on timeout, async cancellation, and ordinary command exit, the supervisor
  stops and reaps descendants within the documented cleanup allowance,
  including a worker in its own session. A child in uninterruptible sleep can
  survive. The supervisor reports detected survivors as incomplete cleanup. A
  descendant reparented outside its subtree can escape detection and survive
  without a diagnostic, as described in ADR-0040;
- an unrelated process, and the wait status of any other child of Cuprum's
  host process, are untouched;
- clean-up signals are delivered only to processes that are provably still
  this run's unreaped children, so a recycled process identifier cannot be
  signalled;
- a platform or setup failure before command creation is reported without
  creating a command, and a startup failure after creation attempts reclamation
  and reports the failure;
- `INHERIT`, `OWN_GROUP`, and detached-launch semantics are byte-for-byte
  unchanged.

`lines()`, `Pipeline`, `start()`, `start_bytes()`, and `launch_detached()`
reject the new policy with a clear `ValueError`; the issue scopes the policy to
`run()` / `run_sync()` and their byte counterparts.

## Context and orientation

The policy rides on `cuprum/sh/execution.py::ProcessGroupPolicy` and
`ExecutionContext.process_group`. Spawn decisions live in
`cuprum/_subprocess_context.py` (`_ownership_spawn_kwargs`) and the spawn seam
in `cuprum/_subprocess_spawn.py` / `cuprum/_wait4_spawn.py`. Teardown decisions
live in `cuprum/_process_lifecycle.py`, `cuprum/_process_signal.py`,
`cuprum/_teardown_policy.py`, and `cuprum/_group_teardown.py`. Direct runs are
orchestrated by `cuprum/_subprocess_execution.py`,
`cuprum/_subprocess_direct_run.py`, and `cuprum/_subprocess_stream_run.py`;
results and events read `process.pid`.

The clean-up guarantee requires a process that is an ancestor of the command
and is a child subreaper, because only a subreaper adopts orphaned descendants
that have left the command's session or group. Cuprum's host process must not
change its own process-wide `PR_SET_CHILD_SUBREAPER` state, so each supervised
run gets a dedicated supervisor process.

The supervisor is a stdlib-only Python script at `cuprum/_supervise.py`,
launched as `sys.executable -I -S <path> --descriptor-fd N --control-fd M`. It
sets `PR_SET_CHILD_SUBREAPER` through `ctypes` (the only standard-library route
to `prctl`), spawns the real command as its child in the caller's session, and
supervises the subtree. The command inherits the run's standard streams, so
capture, echo, inherited output, and result assembly are unchanged.

## Design

### Public surface

Add one member, `SUPERVISE_DESCENDANTS = "supervise_descendants"`, to
`ProcessGroupPolicy`. Its docstring states the Linux-only boundary, the
ordinary-exit behaviour, the identity guarantee, and what remains out of reach.
`INHERIT` and `OWN_GROUP` keep their current meaning.

### Supervisor lifecycle

1. The library creates a memfd containing a JSON `_SpawnRequest` (argv, resolved
   environment or `null`, cwd or `null`, grace) and an `AF_UNIX`/`SOCK_STREAM`
   socket pair.
2. It spawns the supervisor with the run's stdin/stdout/stderr, no environment
   overlay, and the host working directory, passing both descriptors.
3. The supervisor sets the subreaper attribute, reads the request, spawns the
   command with the request's argv, environment, and cwd (default
   `Popen`/`posix_spawn`; no shell, no `preexec_fn`), sends
   `{"type": "started", "pid": <command pid>}`, and closes its own copies of
   file descriptors 0, 1, and 2 so inherited pipes reach EOF with the command
   subtree.
4. The library reads the started record, builds a process wrapper whose public
   `pid`, `returncode`, and resource usage are the command's, and returns it.
   The supervisor process itself remains the library's direct child and is
   reaped by the existing `_Wait4Process`.
5. The supervisor reaps its children with `wait4(-1, WNOHANG)` while the
   command runs, remembering the command's status and resource usage. Control
   EOF (the host went away) or a `terminate` request starts cleanup.
6. On command exit or a terminate request, cleanup repeatedly:
   - reads the kernel's per-task `children` list, which names exactly the
     supervisor's children;
   - signals only those direct children, which are unreaped children and whose
     identifiers therefore cannot be recycled;
   - reaps them, and rescans: a child's own descendants are reparented to the
     supervisor when that child *exits*, not when it is reaped, so the rescan
     is what finds the next level;
   - repeats until no children remain;
   with a single graceful `SIGTERM` window (`cancel_grace`) followed by a
   bounded forced window (`SIGKILL`). The supervisor then sends a `final`
   record with the command's raw wait status, exit code, resource usage, and
   bounded cleanup diagnostics, and exits.

The supervisor never signals a process group, never signals a non-child, and
never reaps anything but its own children.

### Library integration

- `_SubprocessExecution` gains `supervises_descendants`.
- `_TeardownPolicy` gains a keyword-only `supervised` flag (scalar; pipelines
  reject the policy), copied by `for_index`.
- `_terminate_process_with_wait` gains one narrow supervised branch: send the
  terminate request through `process.terminate()` (the wrapper), wait for the
  supervisor's final record and exit within `cancel_grace` plus a fixed
  allowance, and on expiry send a real `SIGKILL` to the supervisor and report
  incomplete cleanup. The existing shielded cleanup and timeout translation are
  reused unchanged.
- `_spawn_subprocess` routes the policy to
  `cuprum/_supervisor_process.py::spawn_supervised_process`.
- `_wait4_spawn.resource_usage_for` reads a `resource_usage` attribute from the
  wrapper, preserving command-attributed usage.
- Unsupported entry points reject the policy before any spawn:
  `_pipeline_spawn`, `_line_stream/spawn`, `_process_handle/tasks`, and
  `_detached_launch`.

### Diagnostics

A new logger channel records:

- `cuprum.supervisor_unavailable` when the policy is requested where the
  platform or setup cannot honour it (raised as a clear error before the
  command exists);
- `cuprum.supervised_cleanup_incomplete` when the supervisor's own budget
  expires, a signal is refused, or a child cannot be reaped, naming bounded
  counts and the detected survivor identifiers;
- `cuprum.supervised_cleanup_allowance_expired` when the library's wait for the
  supervisor expires and the supervisor is force-killed.

## Milestones

Each milestone ends in a committed, testable repository state.

1. M1: policy member, parsing, Linux-only validation, and rejection on
   unsupported entry points. Acceptance: policy tests pass.
2. M2: `cuprum/_supervise.py` protocol and supervisor, with unit tests for
   descriptors, child scanning, identity-safe signalling, reaping, and error
   records.
3. M3: `cuprum/_supervisor_process.py` spawn handshake and process wrapper;
   `run()` reports the command's pid, status, and resource usage.
4. M4: teardown integration and diagnostics, including timeout and async
   cancellation paths.
5. M5: real lifecycle tests: sessioned worker outliving its parent; a
   `SIGTERM`-immune worker; a leader that exits before its workers; ordinary
   exit cleanup; unrelated child and concurrent supervised run untouched;
   unsupported platform/setup failure; Shared Actions-like coverage contract.
6. M6: documentation, ADR, changelog, and the design document.
7. M7: full gates, CodeRabbit review, draft pull request, merge once
   equilibrium is reached.

## Verification plan

Invariants:

- I1: A `SUPERVISE_DESCENDANTS` run reports the command's own pid, exit status,
  and `wait4` resource usage, not the supervisor's.
- I2: Every signal cleanup sends targets an unreaped direct child of the
  supervisor, so identity reuse cannot redirect it.
- I3: The supervisor reaps its children within the cleanup budget and never
  reaps a non-child. It reports failed reaps and budget exhaustion.
- I4: On ordinary command exit the supervisor stops descendants within its
  subtree and reports detected survivors as incomplete cleanup. Inherited pipes
  reach EOF once all writers close. A descendant reparented outside the subtree
  can escape detection and retain a writer, so silence from cleanup diagnostics
  guarantees neither reaping nor EOF.
- I5: Timeout and cancellation still raise `TimeoutExpired` / `CancelledError`
  after shielded cleanup completes.
- I6: `INHERIT`, `OWN_GROUP`, and detached launch are unchanged.
- I7: Platform and setup failures before command creation are raised without
  creating a command; post-creation startup failures attempt reclamation and
  raise.

Obligations and methods:

- I1 and I4: real subprocess lifecycle tests with pid files and readiness
  signals, asserting from outside the run.
- I2 and I3: deterministic tests of `_supervise` helpers with injected
  children-probe, kill, and reap doubles, including a recycled-identifier
  negative control; plus a real test proving an unrelated sibling survives and
  its status is not consumed.
- I5: timeout and `asyncio.wait_for` cancellation tests, with captured output
  and elapsed bounds.
- I6: the existing ownership and detached-launch suites, unchanged.
- I7: monkeypatched platform tests and a supervisor setup-failure record.

Non-vacuity: every lifecycle test asserts a descendant was alive before the
event; negative controls assert the `INHERIT`/`OWN_GROUP` behaviour still
differs; injected-double tests assert the double was actually called.

## Tolerances (exception triggers)

- Code change budget: 1,200 net lines across production and tests. If exceeded
  by more than 20%, stop and record a decision.
- Documentation budget: 500 net lines, including the ADR and changelog.
- Recorded deviation: the implementation is about 2,600 added lines rather than
  the 1,200-line code budget. The overrun is the supervisor/protocol module
  split required by the 400-line ceiling, the deterministic cleanup and
  protocol tests, and the lifecycle support. Every production module remains at
  or below 400 lines. The user's instruction to complete the feature takes
  precedence over the plan's size tolerance.
- If the supervisor approach cannot keep the command's exit status and resource
  usage attributable, stop before M4 and record alternatives.
- If a platform other than Linux is required, stop: the issue scopes Linux.

## Risks

- A dedicated Python supervisor adds interpreter startup to every supervised
  spawn. Mitigation: a stdlib-only script invoked by path, no package import.
- The per-task `children` list is Linux-specific; that matches the policy's
  scope, and a kernel without it is refused before the command starts.
- A descendant that is ptraced by an external tracer can be reparented outside
  the supervisor. Documented as out of reach.
- Deeply nested detached chains need several kill/reap rounds. The forced
  budget bounds them and reports detected survivors.

## Progress

- [x] Reconnaissance: policy, spawn, teardown, result, and test seams.
- [x] Prototype: subreaper adoption, detached session worker killed and reaped.
- [x] M1 policy and validation.
- [x] M2 supervisor and protocol.
- [x] M3 spawn and wrapper.
- [x] M4 teardown and diagnostics.
- [x] M5 lifecycle tests.
- [x] M6 documentation: ADR-0040, users' guide, design, contents, changelog.
- [x] M7 opened PR #794 and passed all six local gates, ten required checks,
  CodeScene, 444 macOS lifecycle cases, and six installed-wheel probes at
  `7ee95e0ea844985738f034361eca3e661668a924`.
- [x] Recovered partial pipe attachment and kept attachment recovery reads
  non-blocking before supervisor spawn; the independent-watchdog regression
  passes in both error and cancellation modes.
- [x] Verified known final records with asyncio debug enabled.
- [x] Separate read-only exit queries from publication and reporting values
  from delivery. Supply clocks and inherited environment at the spawn edge.
  Keep per-run state outside the frozen direct spawn configuration.
- [x] Verify that warning handlers preserve startup failure identity and that
  post-exit cancellation and abandonment remain observable at public seams.
- [x] Reproduce and correct post-exit diagnostic failures on both logging
  channels. Verify the known status, supervisor wait, incomplete outcome and
  control socket closure.
- [ ] M7 complete formal review and merge the validated stack.

### Live-byte shutdown on 31 December 2026

The hosted wait4 case escalated after its ten-second grace. The available log
could not distinguish a pending signal from a blocked trailer write. The
original scenario passed locally. The original trailer size also passed with
pre-stop release disabled in the instrumented scenario. The larger trailer and
independent stderr markers detect the missing release on both wait routes. Both
negative controls ended with status `-9` and markers `RSF`. With release
enabled, five Python 3.13 runs of both prefix orderings on both routes passed.
The exact hosted cause remains unknown. The change preserves the production
stop path and the existing deadlines.

Commit `5a8ac1aa4` covered the buffered and flushed cases and passed all six
local gates. Review identified a missing third ordering. A partial raw write
now keeps the initial flush active until the masked signal is pending. Five
Python 3.13 rounds of all three orderings on both wait routes passed. Disabling
pre-stop release for the new case yielded `RPSF` and exit `-9` on both routes.
The pending marker precedes return from the partial write, so this case cannot
pass merely because the prefix is still buffered.

### Post-exit warning failures on 31 December 2026

Commit `c8c0e2612` isolated exit publication, injected clocks and spawn inputs,
and protected startup recovery. A later failure record still reached a warning
handler before the supervisor wait. A second warning could interrupt delivery
after settlement. In `test_supervisor_reporting_delivery.py`, all four
combinations of logger and exception failed before routing the warnings through
the existing fail-open adapter. Both `RuntimeError` and handler-raised
`CancelledError` now leave the known command status and cleanup facts intact.

## Surprises & discoveries

- The supervisor must close its own stdin/stdout/stderr after spawning the
  command, or inherited pipes never reach EOF.
- Reaping is what makes the next level of descendants adoptable: `do_exit`
  reparents children before the process becomes a waitable zombie, so a
  kill-then-reap-then-re-read loop converges.
- Direct-child-only signalling removes the process-group identifier reuse
  window that ADR-021 documents, at the cost of level-by-level cleanup.
- The supervisor loop initially treated a control request as data to record
  rather than as a reason to stop waiting for the command; the first real
  timeout test exposed it when the host force-killed the supervisor two seconds
  later. A ``terminate`` record must set the loop's termination flag.
- The shim's stub-package trick keeps the supervisor to interpreter startup plus
  two stdlib-only modules. Loading the real package costs about half a second
  per spawn, which is not acceptable on a command-runner hot path.
- Scripts in ``/tmp`` pick up a huge ``sys.path[0]``; tests and probes run with
  ``-P`` or from a small directory.
- The third review round found that a forced request arriving after cleanup
  started was never read, so the hook existed but did not shorten the remaining
  grace. The hook is now consulted each round, and the test asserts the
  escalation time rather than only the signal list, which passed either way.
- The ordinary-exit test's leader could exit before the sessioned worker had
  written its pid file, letting cleanup stop the unarmed worker first. A pipe
  acknowledgement now holds the leader until the worker is armed.
- The fourth review round found that the final record's `budget_expired` and
  `elapsed_s` fields bypassed strict validation, so a malformed record raised a
  raw `ValueError` or `TypeError` out of `wait()` and lost the command's
  status. Both fields now use the same strict helpers as the usage record.
- The stat-based scan read unrelated processes, which a `hidepid` mount can
  deny. Cleanup now reads only the kernel's per-task `children` lists, which
  name this supervisor's children directly and cannot be hidden by `hidepid`; a
  kernel that does not expose the list is refused before the command starts.
- The process wrapper mapped every signal except `SIGKILL` onto graceful
  termination, so a caller asking for another signal got cleanup instead. The
  wrapper now refuses signals the control protocol cannot carry.
- The one-signal-per-child history was keyed only by pid, so a child reaped and
  a newly adopted descendant that reused the pid could inherit the old entry
  and be skipped. Entries are now retired as soon as `wait4` reaps the child.
- `_reclaim_supervisor` returned `None` silently when a supervisor survived
  `SIGKILL`; it now logs `cuprum.supervised_reclaim_failed` with the pid.
- The spawn request's `grace` accepted booleans and non-finite values, and a
  huge JSON integer raised `OverflowError` past the protocol boundary. It now
  uses the strict seconds validator and still clamps a negative value to zero.
- A child-list read failure during cleanup escaped before signalling, and the
  failure handler's second cleanup attempt failed the same way, leaving the
  command running. The scan helper now signals an unreaped command before the
  error escapes, and the handler kills and reaps the command as a last resort.
- `communicate()` left a piped stdin open when no input was given, could block
  writing a large input before reading output, and let an early stdin close
  replace the command's result. It now closes stdin in every case, feeds it
  concurrently with the output reads, and reports an early close as a warning.
  The pipe helpers moved to `cuprum/_supervisor_pipes.py` to keep the wrapper
  inside the module-size ceiling.
- The supervised teardown reported `escalated=False` whenever the supervisor
  settled within its host allowance, even when the supervisor's own cleanup had
  compelled the command with `SIGKILL`. The final record now carries an
  `escalated` flag, and the teardown combines it with the host-side allowance
  result. The ADR also now says the startup-reclamation diagnostic names the
  supervisor rather than the command.
- A persistent child-list failure during cleanup could still abandon an adopted
  worker: the command fallback reached only the original child. Discovery now
  retries until the forced deadline, signals an unreaped command each attempt,
  and reports an expired budget with incomplete cleanup instead of a bare
  supervision failure. A scan failure alone therefore no longer returns status
  70 while the subtree is unaccounted for.
- The supervisor inherited the host's interpreter settings, so a variable such
  as `PYTHONPROFILEIMPORTTIME` could print startup timings into the command's
  stderr. It now launches with `-I -S`, which ignores `PYTHON*` settings and
  site hooks before the command exists.
- The unframed spawn request had no size bound, and JSON `true`/`1.0` passed
  the version check. The request is now capped at 8 MiB on both sides, and the
  version must be an integer. JSON parser `ValueError` (including the integer
  conversion limit) is translated to a protocol error.
- The second issue assessment noted that the kernel's children list can omit a
  living child while it exits concurrently, so an empty scan is now proof of
  settlement only when the preceding `wait4` round also reports no children;
  otherwise cleanup retries until the forced deadline and reports expiry.
- The second ExecPlan assessment tightened five seams: PID-namespace
  identity is now proved from `/proc/self/status`'s `NSpid` chain rather than
  numeric equality; teardown awaits cleanup settlement after a missing status;
  the run's remaining deadline is measured from its pre-spawn start at both the
  handshake and exit wait; the supervised post-exit drain is classified as a
  synthetic bound that preserves the result; and setup failure records now emit
  `cuprum.supervisor_unavailable`.
- The issue assessment found that procfs could be mounted from a different
  PID namespace, that the supervisor published only a post-cleanup final
  record, and that a late-adopted child could miss its own graceful signal.
  Startup now refuses a mismatched `/proc/self` namespace, the command's exit
  is published before cleanup and awaited under the run deadline, and a child
  first seen after the shared grace receives one `SIGTERM` before escalation.
- The third assessment round found cancellation windows around cleanup
  settlement: the non-stream path awaited it unshielded, and the stream path
  shielded it outside the reconciliation scope. Both now settle under one
  cancellation-safe sequence. The synthetic drain bound is now used only for
  incomplete cleanup, the normal collection deadline is measured from command
  exit, the startup deduction applies only to the supervised policy, the
  supervisor spawn phase is bounded by the remaining budget, and host-side
  memfd/socketpair failures emit `cuprum.supervisor_unavailable`. Separate
  regressions cover the settled and incomplete collection branches and the
  direct policies' unchanged exit wait.
- The first ExecPlan assessment found that supervisor startup was outside the
  run's deadline, that an incomplete-cleanup drain could hang without a run
  timeout, that discovery failure was not cleared after a successful rescan,
  and that the planned `cuprum.supervisor_unavailable` record was never
  emitted. Startup now carries the remaining run budget and raises
  `TimeoutExpired`, the drain is bounded after incomplete cleanup, recovery
  clears the failure flag, and the refusal path logs the record.
- The fourth assessment round found shutdown gaps the earlier shields did not
  cover. A cancellation during the post-exit idle-monitor stop, or while a
  post-exit stdin writer was still parked, could return before the supervisor
  settled; the watchdog stop and supervisor settlement now share one shield on
  every exit path, with public `run()` cancellation cases for both windows. A
  missing final record, or a settlement that exhausted its allowance, now marks
  cleanup unproven so the drain stays bounded without a configured timeout. The
  original-issue assessment also found that settlement was awaited before the
  collection deadline started, so a slow consumer received the remainder
  measured from command exit and could finish after the run's deadline; the
  drain is now bounded by what remains of the run's own deadline, while I/O
  that already finished is returned even if cleanup outlasted it. A
  `close-stdio` tree mode lets the tests end the captured streams while cleanup
  continues. The macOS lifecycle leg failed because the new Linux-only
  setup-failure case skipped under its required-outcomes guard; the case is now
  a reasoned deselection.
- The fifth assessment round found that checking only whether line tasks were
  done could not tell I/O that finished in time from I/O that finished during
  cleanup after the deadline, that the synthetic incomplete-cleanup bound hid a
  configured timeout, and that the 0.25-second settle window also applied to
  `INHERIT` and `OWN_GROUP`. The synthetic bound now yields to an earlier run
  deadline, line I/O is judged by its own record rather than the consumer task,
  and the accommodation is scoped to the supervised policy. An unproven cleanup
  with an exhausted configured deadline now raises rather than returning the
  result. The lost-final-record regression now kills the supervisor through the
  public `run()` boundary so a survivor really holds the pipes, the coverage
  fixture exercises `GC_COVERAGE_FORMAT` reports, staleness, absence, and
  signal-status mapping, and the structural split keeps every production module
  under 400 lines. CodeScene reports 10.0 for the stream modules.
- The sixth assessment round found two remaining timing edges: an incomplete
  cleanup with a positive remainder shorter than a second still chose the
  synthetic bound, and consumer-task completion could not distinguish line work
  that had finished from a reader waiting for a descendant to release the pipe.
  Each run now carries a shared line-activity record updated by the callback
  itself, so an in-time callback is returned even when a TERM-immune worker
  holds the pipe until cleanup ends, while a late or in-flight callback raises.
  Incomplete cleanup uses the earlier of the run deadline and the synthetic
  bound, and the duplication gate's import-declaration family now names the
  post-exit module with a reasoned entry; a second reasoned entry records the
  post-exit teardown prose overlap. The original-issue reply added a third
  edge: a streaming stdin producer that finished after the deadline could be
  treated as settled work. The writer now has its own completion stamp, a late
  or pending producer raises, and a public `run()` case exercises a producer
  that outlives the deadline while cleanup continues. The stdin writer's await
  moved beside the stdin reclaim policy, and the line-work lifecycle cases are
  one parameterized case so CodeScene no longer reports duplicated test bodies;
  the startup and line-emission doubles gained the activity record they now
  need.
- The seventh assessment round found two follow-on edges: a callback for an
  unterminated line could run only at end-of-file inside the settle window, and
  an expired run deadline from an unproven cleanup could be softened by the
  later drain decision. Line and stdin activity are now rechecked after the
  drain, the unterminated-line case is a public regression with a worker
  holding the pipe, and an expired unproven deadline is returned unchanged. The
  fixture caller also exercises removing a stale report before a writing run
  and rejecting missing or empty reports.
- The eighth assessment round found three remaining gaps: a synthetic-expiry
  reconciliation could return before the late-I/O check, forcing a zero bound
  for unproven cleanup could fail work that finished on time, and a post-drain
  timeout skipped capture finalization. The late check and finalization now run
  on both the natural-success and synthetic-expiry return paths, unproven
  cleanup always uses the preserving synthetic bound while the activity records
  decide lateness, and the timing tests assert that the callback or producer
  actually reached its window. The wheel jobs also run an allowlisted bash
  coverage command with inherited streams and ordinary-exit cleanup.
- The ninth assessment round found that the synthetic drain bound could cancel
  a callback that still had run budget, and that `_record_line_outcome` counted
  that cancellation as completion. Cancellation is now recorded separately and
  treated as incomplete work, and unproven cleanup with active callback or
  producer work bounds the drain by the run's own deadline instead of the
  synthetic second, preserving the result while active work keeps its budget.
  The lost-final on-time case now uses a two-second callback under a
  four-second deadline and asserts it finished; the spill regression exercises
  a real file-backed capture; and the unterminated case asserts the callback
  ran.
- The tenth assessment round found two remaining drain edges: with
  `timeout=None` an active callback could still be cancelled by the synthetic
  one-second bound, and with a long configured timeout a settled callback could
  hold the run for its whole budget because a survivor kept the pipe open.
  Unproven cleanup now separates a work-settlement window (the run's remaining
  deadline, or five seconds when no timeout exists) from a one-second EOF
  window once the line and stdin work has settled. Cancellation is recorded as
  incomplete work even without a timeout. New public cases cover a no-timeout
  lost-final run whose callback starts and finishes, and an hour-long deadline
  whose no-op callback does not hold the run open; the spill regression also
  proves the callback ran and a spill file existed before removal.
- The eleventh assessment round found that sampling the work state once could
  either hold a settled run for its whole budget or cancel a callback that
  started during the EOF window, and that a no-timeout work-window expiry
  reported an invariant error. The drain now re-evaluates the work and EOF
  windows after every wait: active work keeps its budget, settled work gets the
  one-second pipe window, and work starting during that window returns to the
  work budget. A no-timeout work-window expiry reports the synthetic
  five-second window instead of raising an invariant error. Public regressions
  cover both transitions, the no-timeout work-window timeout, and a callback
  lasting longer than the former one-second bound. The lifecycle test module
  carries an exact-file CodeScene file-length exception alongside its
  real-process coverage.
- The twelfth assessment round found two more drain edges: the wait did not
  wake when active work settled, and reconciliation after the pipe window could
  start a fragment callback with no work bound. An idle event from the line
  activity and the stdin writer now wakes the wait, so a settled callback
  switches to the pipe window promptly; reconciliation is raced against the
  work window, cancels the consumers again, and reports a timeout instead of
  waiting on a parked fragment callback. The pipe window widens to two seconds.
  A late-line tree mode exercises a callback starting during the pipe window;
  the no-timeout parked-callback regression asserts the synthetic timeout.
- The thirteenth assessment round found that cancellation during the bounded
  reconciliation left it running behind its shield, and that an expired
  settlement timer discarded already-settled output. Cancellation now cancels
  the settlement and consumers and awaits their cleanup before propagating, and
  an expired timer gives the shielded settlement a short grace so its drains
  are still reported. The long-deadline case uses an active callback and
  asserts a prompt return; a lost-final unterminated case parks a fragment
  callback and asserts the timeout with no run-owned tasks left; and the
  late-line fixture now prints from the surviving worker after the leader
  exits, so the callback is coordinated with the pipe window.
- The tenth round removed a quadratic membership rebuild in each cleanup round,
  retained refused signals from the discovery fallback, chained the channel or
  decoding cause when the command status is missing, and made `communicate()`
  return `None` for an uncaptured stream. It also corrected the ADR's `-I -S`
  flags and reclamation diagnostic, and made the exited-sibling test use a
  `Popen` child that asyncio does not watch.
- The forty-fifth round found that judging late work against the fixed settle
  window had been applied to every drain, not only an unproven one. The window
  exists because a survivor may hold the pipe; a proven cleanup has no such
  survivor, so a proven run with `timeout=None` has no work deadline at all.
  Stamping one onto the writer made a callback that ran long after a proven
  drain raise `TimeoutExpired` on an otherwise successful run. The drain now
  stamps a work start only for an unproven cleanup; the proven route leaves the
  stamp unset, and `_work_deadline` already reads an unset stamp as unbounded,
  so no second guard was needed. A proven-drain case and its unproven
  counterpart pin both directions, and each fails when the stamp is forced
  either way. The same round asked for a late-EOF case rather than a
  completion-timestamp comparison, so the late pipe is now driven through the
  drain's own rounds under a controlled clock, with non-vacuity assertions that
  the EOF really came after the pipe window and the callback really finished
  inside the work window.
- The forty-sixth round raised four items. Two were test-quality defects on the
  held-stdin fixture. Its grandchild watched `os.getppid()`, but the kernel
  reparents it the moment that parent dies, so the probe then watched the
  *adoptive* parent and the loop never ended; measured directly, the old
  script's grandchild was still alive a second after its parent was killed. The
  exit signal is now end-of-file on a pipe the parent holds, which names no
  process and so survives reparenting. The descriptor case also called
  `_close_child_stdin` directly and yielded before reading the pipe, exercising
  the helper rather than the route; it now cancels `_reconcile_bounded` with a
  buffered close in progress and reads the real descriptor with no intervening
  yield, and skipping the forced release still fails it. The block moved to
  `cuprum/unittests/test_stream_held_stdin_release.py` for its own subject and
  to stay under the 600-line file limit. The remaining two items repeated
  earlier findings: the synthetic work deadline, fixed in the forty-fifth
  round, and the claim that bounding the collection expiry changed `INHERIT` and
  `OWN_GROUP`. The second was tested rather than argued. Applying its proposed
  remedy reproduced the exact hosted failure the earlier gate caused, and three
  measurements of the scenario it describes — a synchronous callback
  overrunning the deadline, an async callback parking past it, and a
  pipe-holding descendant — showed no difference between this branch and the
  base. The base was extracted from `215b99bd1` and run beside the branch for
  the comparison. The reply records the measurements and asks for a concrete
  failing input. The assessor withdrew the claim and confirmed the other three
  dispositions.
- The forty-seventh round found that the rewritten descriptor case was still
  passing without reaching an abandonment. Its reconcile double settled on the
  caller's cancellation, so `settle.done()` was true and `_reconcile_bounded`
  correctly took the "settled, do not abandon" branch; the descriptor it read
  had never been closed by anything. The double now absorbs cancellation until
  released, the case waits on the writer's own close rather than on the double,
  and a spy asserts `_release_abandoned_run` ran. The spy is not a second
  detector — removing it while the forced release stands still passes — it is
  what stops the case silently ceasing to test an abandonment. A first reply
  claimed otherwise and was corrected on the pull request rather than left
  standing.
- The forty-eighth round was the first fresh formal review since round 44, and
  its two Major findings were both real. `_eof_bound` re-anchored the pipe
  window from any recorded completion, so a callback that finished *after* the
  work deadline got a fresh two-second window; a survivor writing a line every
  couple of seconds kept the drain open past the deadline it had overrun.
  ADR-040 requires late work to raise, so only an on-time completion re-anchors
  now. Two capture defects were on the same abandonment path: a released
  accumulator that had already spilled forwarded the next chunk to a closed file
  (`ValueError` into the reader), and a spill whose create outlived the
  release published a handle nothing closed. The stdin writer had a third:
  `finished_at` is filled by the task's done callback, which asyncio schedules
  for a later loop pass, so a drain round could see the writer done with the
  field unset and judge it pending. The review's remaining Minor findings were
  mostly test quality — a worker parked on a fresh `Event` that `release.set()`
  never woke, two cases that could pass without the step they named, and two
  timeouts that never checked the sessioned worker had ended — plus two
  users'-guide statements that named the wrong diagnostic and denied an expiry
  that `timeout=None` can still produce. Its second Major finding, that
  bounding the legacy expiry loses captured text, was measured again and not
  reproduced: the described scenario reports `'captured-line\n'` on both this
  head and the base, and the suggested fix reproduces the hosted failures the
  earlier gate caused.
- The forty-ninth step was the rebase onto `main` at `751fa997d`. `main` had
  taken ADR-034 for the standalone-stdin policy while this branch was open, so
  the same number named two documents and `docs/contents.md` conflicted. The
  branch's ADR is now 036, with every reference following it and the ADR's own
  heading recording both renumbers. The rebase also merged `main`'s stdin
  default-EOF change into `_subprocess_stdin.py` and `cuprum/sh/execution.py`;
  the stdin suites (237 cases) and the drain suites all pass on the result. The
  formal review's evidence was invalidated by the rebase, so a fresh review and
  both assessments were requested against the new head. The rebase also exposed
  a Pylint `too-many-lines` failure the local sub-targets had not: `main` grew
  `cuprum/sh/execution.py` to 388 and this branch's policy documentation took
  it to 402. Neither `make python-lint` nor `make duplication` runs the
  strict-surface `too-many-lines` check on a file the branch edits only in
  prose; only `make lint` does. The docstring now says the same in two fewer
  lines, and the lesson is that a rebased tree needs `make lint`, not the
  sub-targets that stand in for it during a quick loop.
- The fiftieth round found a gap in the round-48 spill fix. `_spill` checked
  `_released` only after `_create_published_spill` returned, but that helper
  adopts the file and then re-raises the cancellation it recorded, so a cleanup
  that ran during the create closed nothing and the adopted handle had no owner.
  `_spill` now releases the provisional spill on its cancellation paths when —
  and only when — cleanup has already run; releasing unconditionally broke the
  two existing cases that pin the opposite contract, and that half was
  reverted. The new case coordinates the create on a thread event, cancels the
  absorb, releases the accumulator while the create is parked, then resumes,
  and fails without the guard. The guard also pushed `_spill` past ruff's
  complexity limit until it was extracted, and the read-back half of
  `cuprum/_capture_file.py` moved to `cuprum/_capture_file_finalize.py` to stay
  under the Pylint line cap. Three ADR references the same round found still
  said 0034 now say 0036. CodeScene then measured `_spill` at exactly its
  threshold of 9 even after the guard extraction, so the prefix write moved into
  `_write_prefix` and `_spill` reads as create, write, publish.
- The fifty-first step rebased onto `main` at `5500d7c65`, which had added the
  head-bounded capture policy. Two conflicts were real overlaps rather than
  textual ones. `pyproject.toml`: `main` widened the bounded-accumulator
  `cleanup` allow block and added a second whole-module block for the class
  skeleton, while this branch added the supervisor protocol's `__init__` to the
  first block; the resolution keeps all of `main`'s entries plus this branch's
  member. The wheel snapshot needed this branch's `_capture_file_finalize.py`
  interleaved with `main`'s three head-policy modules. `make lint` and
  `make markdownlint` both pass on the rebased head, which is the first time
  the full lint gate has been green since the round-49 rebase exposed the
  line-cap failure.
- The fifty-second round found one more ordering in the spill release.
  `SpillHandle.close` sets its ``closed`` flag before awaiting the file close,
  and the unlink follows that await, so a second cancellation landing inside
  the close skipped the unlink — while `_release_unadopted_spill` had already
  dropped both its references. The file survived, closed but unnamed. The
  close-and-unlink is now shielded, so the cancellation is re-raised only once
  both have finished, and a regression parks the real file close, cancels the
  release inside it, and fails when the shield is removed. This is the third
  defect on the same abandonment path, and the pattern is the same each time:
  an ownership reference dropped before the effect it guards has completed.
- The fifty-third step rebased onto `main` at `a9a3700dc`, which had taken
  ADR-035 for the worktree-environment policy — the second number in a row
  `main` claimed first. The rerere-replayed resolution from the earlier rebase
  kept this branch's `[adr-035]` entry *and* accepted `main`'s, so
  `docs/contents.md` had two definitions of one label and hosted "Lint
  Markdown" rejected it with MD053; local markdownlint could not see it,
  because the duplicate existed only in the merge of the two branches. The ADR
  is now 036, its heading records all three renumbers, and every reference
  follows it. The lesson is that a rerere-replayed resolution is a cached
  *answer*, not a re-derived one: after the second rebase the answer was wrong
  for the new base.
- Head `045eff85d` then settled fully green: 24 hosted checks success, 3
  skipped, 0 failures, with `lint-test` (including the Markdown pass that MD053
  had failed), CodeScene, coverage, benchmark-ratchet and all three Python
  matrices passing, and `mergeStateStatus` reading `CLEAN`. The two assessments
  and the formal review were re-requested against this head, since the earlier
  requests were bound to the pre-renumber base/head.
- The renumber pass itself was incomplete: it updated every *documentation*
  reference but missed four inline Python comments — two in
  `_subprocess_stream_deadline.py` and one each in the two drain tests — that
  still attributed the late-work rule to ADR-0035. An assessment caught them.
  The lesson is that a renumber is a repository-wide identifier change and must
  be swept by symbol, not by file type; `grep -rn "ADR-00NN"` over every
  tracked file is the check, and the plan's own doc-only sweep was not.
- Both assessments came back clear against `ea3471e44`: the ExecPlan one after
  the ADR-comment fix, and the original-issue one recording "no verified new
  `INHERIT` or `OWN_GROUP` regression" and retaining the earlier withdrawal of
  the legacy-expiry claim. The only remaining blocker CodeRabbit names is the
  *saved pre-merge assessment*, and `@coderabbitai run pre-merge checks` failed
  three times with "repository configuration was unavailable for this revision.
  Trigger a full review … then rerun pre-merge checks after the review
  completes." That is a service-side precondition, not something the branch can
  fix: the remedy is a full review, so one was queued through `comenq`, and the
  pre-merge check will be retried once it completes.
- A third rebase followed onto `main` at `ad74c78a6`, whose #847 made one run
  deadline the single budget source and replaced the exit wait's inline
  arithmetic with `_budget_for_exit_wait` and `_expire_exit_wait`. Three
  remnants of this branch's pre-#847 code conflicted and were resolved to the
  unified form: the exit wait keeps main's `_budget_for_exit_wait` call plus
  this branch's `_OwnershipFacts`; `_expire_exit_wait` builds its policy through
  `teardown_policy_for` so a supervised expiry still passes `supervised=True`;
  and `test_only_a_supervised_exit_wait_deducts_startup_time` is deleted,
  because #847 deducts startup for every policy and main's own
  `test_one_run_deadline` suites cover the unified behaviour. The `pyproject`
  type-guard family took main's count plus this branch's
  `_subprocess_stream_post_exit.py` member.

## Decision log

- 2026-12-07: Use `SUPERVISE_DESCENDANTS` as the public member name. It names
  the guarantee (a supervised descendant subtree), not a sandbox.
- 2026-12-07: Use a dedicated supervisor process rather than changing the
  host's process-wide subreaper state.
- 2026-12-07: Signal direct children only, not the command's process group.
  This is what makes "cannot signal a recycled identity" demonstrable.
- 2026-12-07: Stop surviving descendants on ordinary exit. Detached work must
  use `launch_detached()` instead; this is documented.
- 2026-12-07: Reject the policy on pipelines, line streams, owned handles, and
  detached launch. `run()`/`run_sync()` are the scoped surface.
- 2026-12-07: Split the supervisor into a stdlib-only executable shim, a
  protocol codec, a process runtime, a cleanup core, a host channel, a spawn
  module, and a process wrapper. The split is forced by the Pylint 400-line
  ceiling and keeps the shim from importing the Cuprum package initializer.
- 2026-12-07: Install the supervisor's signal handlers before spawning the
  command, so a signal during startup still requests cleanup instead of killing
  the supervisor and orphaning the command.
- 2026-12-07: The host sends a terminate request on the control channel for the
  graceful phase, then a forced request; only a supervisor that exhausts the
  allowance is SIGKILLed directly.
- 2026-12-08: Split the supervisor records from the wire codec, the spawn
  config from the spawn call, and the control-wait loop from the supervisor's
  main flow. The split is driven by CodeScene's complexity findings and keeps
  every production module inside the 400-line cap.
- 2026-12-08: Record the remaining parallel record shapes (result-construction
  payload and final supervision record; result fields and spawn config) as
  reasoned duplication exceptions rather than forcing a shared base across
  unrelated lifetimes.
- 2026-12-08: Report a supervisor that never recorded the command's status as a
  supervision failure instead of substituting the supervisor's own zero exit.
  Incomplete cleanup of a command whose status *was* recorded remains a
  documented diagnostic rather than an invented result, matching the issue's
  acceptance wording; the command's real status stays on the result.
- 2026-12-08: Split the payload validators (environment and usage) from the
  scalar validators after CodeScene's mean-complexity threshold, and split the
  control wait from the runtime after the module-size ceiling.
- 2026-12-07: The duplication gate paired the new validators, record shapes,
  and fd-close loop with existing families. Two were extracted (one typed-list
  validator and one ownership-facts/teardown-policy helper); four were recorded
  as reasoned location-keyed exceptions because they are the same idiom over
  different wire shapes or lifetimes.
- 2026-12-08: Honour a forced cleanup request on every round, not only before
  the loop opens. A forced request forfeits the remaining grace but never moves
  the overall forced deadline, so the total budget is unchanged.
- 2026-12-08: The startup-failure documentation now matches ADR-040: a
  supervisor can create the command before announcing it, so only failures
  before command creation promise that no command exists. The users' guide
  states that an early supervisor exit may have started the command.
- 2026-12-08: The `group_teardown` event and metric promise is scoped to the
  group-teardown records that actually publish it; the `cuprum.supervised_*`
  records are log-only.
- 2026-12-08: Close each descriptor acquired during supervisor startup as soon
  as its acquisition fails, including a socket `detach()` whose relocation
  raises, so a resource-exhaustion failure does not leak the memfd or socket.
  `above_standard` now takes ownership of its input in every outcome: it closes
  the descriptor when relocation fails as well as when it succeeds.
- 2026-12-08: Build the terminate request in one place, `encode_terminate`, and
  send it through one helper, `send_terminate_request`, rather than repeating
  the frame, timeout, and blocking-mode sequence in the spawn and process
  modules.
- 2026-12-08: Refuse a signal the control protocol cannot carry instead of
  mapping it onto termination. Forwarding arbitrary signals would widen the
  protocol for a caller the supervised policy does not expose.
- 2026-12-08: A failed supervised startup closes the delegate's stdin writer and
  output transports before propagating, so repeated startup failures cannot
  accumulate descriptors.
- 2026-12-08: Discover children from the kernel's per-task `children` list
  rather than by reading every `/proc/<pid>/stat` and comparing parents. The
  list names exactly this supervisor's children, works under `hidepid`, and
  removes the unrelated-process read and its `ESRCH` race. Availability is
  checked before the command is created; a kernel without the list is refused.
- 2026-12-08: Implement `_SupervisedProcess.communicate()` directly. The
  inherited asyncio method assumes the wrapper owns a transport, but the
  delegate does; the override reads the streams and settles through `wait()`,
  so captured handles cannot raise `AttributeError`.
- 2026-12-08: Retire a child's signal history when `wait4` reaps it. A live
  pid is not proof that it is the same child that was signalled; only an
  unreaped child's identifier is guaranteed not to have been recycled.
- 2026-12-08: Treat `OverflowError` from `float()` as `_ProtocolError` in the
  seconds validator, and validate the spawn request's `grace` through the same
  finite-number rule while keeping its historical zero clamp for negatives.
- 2026-12-08: When the child list cannot be read during cleanup, signal the
  command if it is still unreaped before propagating the failure. The
  supervision-failure handler then kills and reaps the command as a last
  resort, so a scan failure cannot leave it running unsupervised.
- 2026-12-08: Close piped stdin in `communicate()` in every case, feed it
  concurrently with the output reads, and report an early close as
  `cuprum.supervised_stdin_closed` instead of replacing the command's result.
- 2026-12-08: Move the host-side pipe helpers to
  `cuprum/_supervisor_pipes.py`; the added `communicate()` and release paths
  would otherwise push the wrapper past the 400-line module cap.
- 2026-12-08: Shield cleanup settlement in both the non-stream and stream
  paths, and keep settlement plus task reconciliation in one cancellation-safe
  scope so a cancellation cannot skip the writer, consumer, capture, or
  transport release.
- 2026-12-08: Apply the synthetic drain bound only when cleanup is incomplete;
  a complete cleanup keeps the normal collection deadline measured from the
  command's exit record. Non-supervised policies keep their previous full exit
  wait, and only supervised exit waits deduct startup time.
- 2026-12-08: Bound the interruptible supervisor spawn phase by the remaining
  run budget, leaving the synchronous OS spawn as the documented limit, and log
  host-side memfd/socketpair failures as `cuprum.supervisor_unavailable`.
- 2026-12-08: Treat an empty child scan as settlement only when `wait4` also
  reports no children; an omitted child keeps the cleanup retrying to its
  deadline and reports incomplete cleanup rather than success.
- 2026-12-08: Compare PID namespaces through the `NSpid` chain, because a
  numeric PID can coincide across nested namespaces; refuse any mount that
  reports more than one level.
- 2026-12-08: Measure the exit wait from the run's pre-spawn start and carry an
  absolute deadline into the handshake, so startup and execution share one
  budget; the fixed ten-second handshake cap remains a startup failure rather
  than a run timeout.
- 2026-12-08: Classify a supervised post-exit drain as a synthetic bound: its
  expiry preserves the command's result instead of raising `TimeoutExpired`.
- 2026-12-08: Emit `cuprum.supervisor_unavailable` for subreaper, procfs, and
  descriptor setup failures as well as the pre-spawn refusals.
- 2026-12-08: Publish an `exited` record before cleanup. The host awaits it
  under the execution deadline and settles cleanup afterwards, so a cleanup
  grace cannot displace a command that already finished.
- 2026-12-08: Compare `/proc/self` with `os.getpid()` before spawning and refuse
  a procfs mount rendered in another PID namespace, because its child numbers
  could name unrelated processes under `os.kill`.
- 2026-12-08: Give a child first discovered after the shared grace its own
  `SIGTERM` before `SIGKILL`, so late adoption does not deny a worker its
  graceful handler.
- 2026-12-08: Carry the run's remaining deadline through supervisor startup.
  A handshake that exhausts it is translated to the run's `TimeoutExpired`
  after reclaiming the supervisor, so startup cannot extend a short timeout.
- 2026-12-08: Bound the post-exit capture drain when the supervisor reports
  incomplete cleanup and the run has no configured timeout; keep the command's
  recorded result rather than waiting forever on a pipe a survivor holds.
- 2026-12-08: Clear `discovery_failed` after a successful scan, and retry
  discovery even when `wait4` reports no children, so a transient failure can
  recover instead of waiting out the forced deadline.
- 2026-12-08: Emit `cuprum.supervisor_unavailable` from the refusal path for
  unsupported platforms, missing memfd support, and unsupported entry points.
- 2026-12-08: Carry `escalated` in the supervisor's final record and expose it
  through `_SupervisedProcess.cleanup_escalated`. The teardown outcome combines
  that fact with the host-side allowance result, because settlement within the
  allowance does not imply that the command was not SIGKILLed during the
  supervisor's own graceful phase.
- 2026-12-08: Retry child-list discovery on failure until the forced deadline
  instead of propagating the error. An unreaped command is signalled on every
  failed attempt; if discovery never recovers, the final record reports an
  expired budget rather than a bare supervision failure.
- 2026-12-08: Launch the supervisor with `-I -S`. It needs no environment or
  site configuration, and isolation keeps interpreter startup output out of the
  command's inherited stderr.
- 2026-12-08: Bound the unframed spawn request at 8 MiB on both the host and
  supervisor sides, and require an integer protocol version.
- 2026-12-08: Split the cleanup round loop into
  `cuprum/_supervisor_cleanup_round.py` and the failure-record mapping into
  `cuprum/_supervisor_failures.py`; the added validation and isolation pushed
  the original modules past the 400-line cap. The structural docstrings on the
  private validators are retained because the DOC lint rules require the
  Returns and Raises sections even for private helpers.
- 2026-12-10: Cancel the reconciliation settlement and its consumers and await
  the settlement before propagating a caller's cancellation, so run-owned
  readers, capture files, and transports cannot outlive the hand-off. A
  settlement that was cancelled on its own is treated as an expired window
  rather than as caller cancellation.
- 2026-12-10: When the reconciliation window expires, decode the settled
  consumer results before reporting the timeout. A stream that already
  completed keeps its captured text, and a cancelled stream contributes the
  empty capture its policy owed, so the completed neighbour keeps its stream
  position.
- 2026-12-10: Keep the bounded reconciliation in
  `cuprum/_subprocess_stream_settlement.py`. Its first wait and its expiry path
  both absorb repeated caller cancellations until the shielded settlement
  finishes, so a second cancellation cannot return to the caller while
  run-owned readers, capture files, or transports remain active.
- 2026-12-10: Dispose the reconciliation timer with an await that re-raises a
  caller cancellation arriving during disposal. The timer's own cancellation is
  still swallowed, but a cancellation from the caller is never silently
  converted into a returned result.
- 2026-12-11: Classify a timer-disposal cancellation by the increase in the
  task's cancellation count across the await, so a previously handled
  cancellation cannot make the timer's own cancellation look like a new
  request. The production reconciliation case now uses a real pipe-holding
  child, real readers, a primed file-backed capture, and real transports.
- 2026-12-11: Split both added test suites into per-concern modules below the
  400-line rule. The real-process lifecycle cases now live in five
  `test_supervised_descendants_*` modules, and the review contracts in seven
  `test_*_contracts` modules. The shared doubles live in
  `_supervisor_review_support.py` and `_stream_contract_support.py`, and the
  socket-pair fixture moved to the unit-test conftest. The CodeScene overrides
  scoped to the former files were removed with them.
- 2026-12-11: Restore the POSIX marker on the review-contract suites; the
  split had changed it to a Linux-only marker and dropped the macOS coverage
  the former module had. Classify a settlement cancelled on its own as an
  expiry by comparing the caller's cancellation count across the wait, so an
  earlier handled cancellation cannot turn it into a caller cancellation. Split
  `test_supervisor_cleanup.py` and `test_supervisor_protocol.py` into
  per-concern modules as well, with the cleanup fakes in
  `_supervisor_cleanup_support.py`.
- 2026-12-12: Renumber the supervised-descendants ADR from 033 to 034. Main
  adopted ADR-033 for the owned-handle lifetime budget (#774), so the contents
  entry, its link target, and the design reference now name ADR-040.
- 2026-12-12: Publish the supervised cleanup outcomes through the same
  `group_teardown` execution event and `cuprum_group_teardowns_total` counter
  as the group teardowns, superseding the earlier log-only decision. The
  outcome values are closed and bounded, and the measured cleanup duration
  rides on the incomplete outcome.
- 2026-12-13: Route the supervised cleanup records through the documented
  `cuprum._group_teardown` logger, and assert the `LogRecord.name` in the
  incomplete-cleanup test. Add the split review-contract modules to the macOS
  lifecycle manifest and its pull-request path filter, deselecting the three
  Linux-only descriptor cases with the existing supervision reason.
- 2026-12-13: Extend the macOS workflow's path filter to the supervisor and
  signal-reporting production modules and cover them in the workflow contract
  test, so a change to those modules starts the advisory leg. Correct the
  developers' guide to distinguish the supervised reporter that emits the
  record from the `cuprum._group_teardown` logger name it uses.
- 2026-12-13: Document the signal-reporting module boundary, the remaining
  supervisor modules, `_OwnershipFacts`/`teardown_policy_for`, and
  `_LineActivity` in the developers' guide. Add generated-sequence properties
  for the unproven drain windows, the cleanup rounds, the record validators,
  and the spawn-grace clamp.
- 2026-12-13: Model the stdin writer's pending and completed transitions in the
  drain property and assert the active-work window's bound. Check every cleanup
  signal against the live scan at the moment of delivery and generate a child
  adopted after its parent leaves the table. Correct the design module boundary
  and the `_LineActivity` role in the developers' guide.
- 2026-12-13: Record every scan in the cleanup property, start with only the
  parents live, and assert each signal's target was in the preceding scan and
  that an adopted child appears only after its parent stops. A probe shows 82
  of 100 generated cases exercise adoption, and removing the adoption makes the
  property fail.
- 2026-12-13: Repair the formal review's fourteen threads, covered by the
  commit "Repair the formal review's supervised-lifecycle findings". The
  reclaim is now an observing wait, so a settlement that ignores cancellation
  cannot hold the run; the shielded settlement moved into the teardown module,
  and the drain wait and stdin hold became their own modules so every file
  stays under the source ceiling.
- 2026-12-13: Repair the four defects CodeRabbit named when it assessed
  `dd742cd64`: bound the consumer reconciliation and the payload read-back so a
  reader that suppresses cancellation cannot hold the run; bound the
  stdin-writer reclaim the same way; wake the pipe window on a callback start
  through `_LineActivity.started_event`; and record the payload writer's
  completion time and an already-done writer's cancellation state. New
  regressions cover the suppressed-cancellation wait and a producer that starts
  inside the pipe window.
- 2026-12-15: Repair the review of `ea3471e` and the failed pre-merge "Unit
  Architecture" check. The supervised wrapper is now two units:
  `cuprum._supervisor_process` is the process handle and
  `cuprum._supervisor_record` owns the records, the command's status and usage,
  and the cleanup bookkeeping, applying the repo's command/query split to a
  class that had both. `_supervisor_runtime.main` is sequencing only — signal
  installation moved into `_run_supervised` and the failure reclaim into
  `cuprum._supervisor_signals.reclaim_after_failure`. `_supervisor_teardown`
  replaced its `typ.cast` with a runtime-checkable `_SupervisedView` protocol
  and one explicit `supervised_view` boundary test, so no production call site
  casts a process it has not checked. A collection expiry on `INHERIT` or
  `OWN_GROUP` keeps its unbounded, preserving join; only the supervised policy
  bounds it, which is the #779 compatibility contract. A writer cancelled
  before the deadline no longer reads as on time, so it cannot receive the EOF
  allowance. The settled-payload recovery no longer opens a second two-second
  window; it reads what has already settled.
- 2026-12-15: Repair the full review of `6364cf7b6` and its two failed
  pre-merge checks (`Testing (Overall)` and `Unit Architecture`). The reclaim
  now reads the supervisor's final record within its existing budget and
  reports it, so a startup failure still names the survivors it observed. The
  record unit updates `cleanup_incomplete` and `escalated` before the report
  can fail on a logging handler. `main` exits non-zero when a spawn failure was
  already reported, and the unreachable delegate branch in
  `_spawn_attached_supervisor` is gone. The sync and byte entry points now
  prove supervision through a sessioned worker rather than through output
  alone; the validation properties carry assertion messages; the callbacks and
  line-work cases reap a survivor on failure; and new direct contracts cover
  `signal_or_publish_refusal`, `_force_requested`, and
  `supervised_spawn_config`. The two verification scripts share one
  inherited-descriptor redirect. A stale kernel FLOCK on this worktree's
  `.cache/cuprum-environment.lock`, attributed to a pid that no longer exists,
  blocks `make fmt`/`make lint`/`make typecheck`; the same checks were run
  directly with each recipe's own tools (Ruff, mdtablefix, ty 0.0.74, both
  Pylint passes, Skylos, duplication, the spelling gate) and all passed.
- 2026-12-15: Clear the two CodeScene findings and the df12 R9104 findings the
  `401ed7bbf` head raised. The reconciliation test's fixtures and its
  double-cancel drive moved to focused helpers, and the handshake's reap and
  record-drain each lost a nested branch, so both files score 10.00. The
  wrapper's observation and grace setters became one `configure` step with its
  own clamping, which is a real unit rather than a proxy. The stale lock was
  diagnosed: twenty-four orphaned `pylint` workers from this session's earlier
  `make lint` held this worktree's lock file; they were stopped and the
  Makefile targets run normally again. The three `[skip ci]` commits meant no
  CI had ever run on them, so `d1caea41b` was pushed without the marker and the
  required contexts finally dispatched.
- 2026-12-15: Reconcile the head `04b540f10`. `verify-wheel-install` on the
  earlier heads failed on `ModuleNotFoundError: No module named 'scripts'`,
  because the contract scripts were imported as a package while the workflow
  runs them by path from outside the checkout; a sibling import fixes it and
  both scripts were run end-to-end here. Both CodeRabbit assessments returned
  not clear on `896ce59c6` with two agreed findings: the wheel import, and a
  reclaim that stayed silent for a supervisor stopped without a final record
  while attributing a recovered record to the supervisor's pid. The reclaim now
  drains its channel once for the command's pid and the final record, reports a
  missing record, and has a regression that fails against the old behaviour.
  `_LineActivity` remains a field on `_SubprocessExecution`. It was moved off
  and the change reverted: the thread-through reaches the drain, post-exit, and
  line-stream paths plus fifteen test constructions, and an incomplete attempt
  failed twenty-four drain tests. It is recorded here as the one outstanding
  item rather than landed half-done.
- 2026-12-16: Answer the assessment follow-up. `_drain_records` decoded a frame
  outside the protocol-error guard, so a malformed record could escape and
  replace the startup error the reclaim is unwinding past; the decode now fails
  the same way a read failure does, and a malformed-frame regression fails
  against the old behaviour. The missing-final regression now gives the
  supervisor a distinct pid and asserts the supervisor's pid is never reported.
  CI on `c4f44fc7a` is fully green: all ten required contexts pass and
  `mergeStateStatus` is CLEAN. The remaining blocker is the stale CodeRabbit
  `CHANGES_REQUESTED`, whose review is paused.
- 2026-12-16: Reconcile the formal review of `7f9d6bb0b` and the two failed
  pre-merge rows. The reclaim no longer publishes a missing-record outcome for
  a startup failure that never let a command exist, and it receives the host
  facts as one `_ReclaimContext`. The settlement draws on what remains of the
  run's allowance instead of starting a second one. The `sh/execution.py`
  guarantee now states that a tracer-reparented descendant can survive
  unreported. The side-effecting recovery helper is renamed
  `_cancel_and_collect_settled_payloads`, matching what it does. Nine inline
  test findings are repaired, including a failing-then-retrieved cleanup task,
  a silence assertion for an absent signal target, settlement assertions moved
  before the gather that would settle them, fallback reaping for both entry
  points, Linux-only marks on the spawn-config cases, and inert signal-handler
  doubles so `main()` cannot leave the pytest process on `SIG_DFL`. A direct
  contract test now covers the `_supervise.py` shim.
- 2026-12-16: CodeRabbit withdrew the settlement-allowance recommendation once
  it saw the producer-contract measurements, and could not establish the
  interleaving it had asserted. The narrow first-branch bound stays as an
  improvement, not a required fix. The earlier pre-merge row's Testing asks are
  now met directly: `test_teardown_helper_contracts.py` covers
  `_run_shielded_step`, `_feed_stdin`/`_release_failed_startup`,
  `publish_group_outcome`, `_work_remaining`/`_work_active`, and
  `_watch_writer_completion`; the shim test now proves a pre-existing `cuprum`
  entry is kept and `argv` passes through; and the spawn-config cases build the
  real `_SubprocessExecution` instead of a `SimpleNamespace`.
- 2026-12-16: Work the ten threads the GitHub API still listed as unresolved.
  Seven were answered earlier and are only un-resolved in the UI; four were
  open, and three of those were real.
  - `_reclaim_supervisor` suppressed its missing-final report on
    `command_existed` alone. That flag is the *host's* knowledge and stays
    false whenever the handshake timed out or was cancelled — while the
    reclaim's own drain is what recovers the started record proving a command
    existed. The report is now suppressed only when neither the flag nor the
    recovered record names a command.
  - The forced-wait branch of `terminate_supervised_process` still handed the
    settlement a fresh allowance after the graceful wait had spent it. The
    earlier rebuttal covered only the graceful branch; the forced branch is
    reached *later*, so it now draws on the remainder too. The late-stdin
    producer contract re-runs clean.
  - The late-line worker printed its line on a release timeout, so a delayed
    host could satisfy the ordering assertion by accident. It now exits
    without printing.
  - `finish_cleanup` already recorded its cleanup state before reporting it;
    that ordering had no test, and now has one that makes the report raise.
  All four regressions were confirmed to fail against the pre-fix code by
  reverting each fix in turn.
- 2026-12-16: Two remaining threads need a decision rather than a repair.
  `run_sync()` hanging on a cancellation-suppressing `on_line` hook (the second
  half of the `_subprocess_stream_wait` finding) reproduces here in a
  standalone probe: the run emits `subprocess_timeout_expired`, the hook
  swallows the cancellation, and the process never exits. It reproduces
  identically against a `git archive` of `origin/main`, where
  `SUPERVISE_DESCENDANTS` does not exist at all, so it is pre-existing library
  behaviour outside this policy's surface and this change does not ship a
  half-fix for it. It is recorded here rather than silently dropped.
- 2026-12-16: Re-check the ten threads through the GitHub API and dispose of
  each on its own evidence. Six were already fixed and only un-resolved in the
  UI; they were answered with the code that fixes them rather than a repeated
  claim. `_reclaim_supervisor`'s suppression, the forced-wait allowance, the
  late-line worker, and the inherited-descriptor helper were real and are fixed
  above. Two dispositions are rebuttals backed by measurement: the pipe-window
  regression the reviewer asked for already exists and was timed at ~0.45 s
  against a 2.0 s EOF window, and the five "missing" layout rows belong to
  modules that predate this branch and were never in that table. The
  `_settle_consumers` bound and the `run_sync()` hang are one pre-existing
  defect outside this policy's surface, recorded rather than half-fixed.
- 2026-12-16: One rebuttal was wrong, and the reviewer's follow-up was right.
  An earlier reply claimed the allowance tests retrieve their abandoned
  workers. They await the outer coroutine, but `_reconcile_within_allowance`
  starts a separate `settle` task that outlives that frame, and a double
  raising after release left its `AssertionError` unretrieved. A probe
  reproduced it through the loop's exception handler. Three cases now retain
  the settlement through a patched `_start_settle` and assert it reached its
  own assertion. The lesson is that "the test awaits something" is not evidence
  it awaits the task whose outcome the case depends on.
- 2026-12-16: Replies named commits (`37887e41b`,
  `f885c50ef`) before pushing them, so CodeRabbit checked the old head and
  could not find the fixes it was asked to confirm. The dispositions were then
  re-posted against the head that actually contains them. Pushing before asking
  for confirmation is the rule this round reinforced.
- 2026-12-16: Rebased onto `main` at `d4b7b4e4a`. One conflict, in
  `docs/users-guide.md`: both sides added a section at the same point. Both are
  wanted and neither has a table, so both were kept — `main`'s "Choose between
  descendant reclamation and the terminal" and this branch's "Reclaim a
  descendant that leaves the group". The rebase also replayed a stale
  resolution from the shared rerere cache: `main` has since taken ADR-036 for
  the session-leadership decision, so this change's ADR was renumbered from 036
  to 037 — file, heading, the contents index (which briefly held two
  `[adr-036]` definitions), the design document, the developers' guide, and
  this plan. The references left at 036 all point at `main`'s decision. This is
  the second time a replayed rerere resolution has carried a stale number
  across a rebase; the fix is to re-check numbering collisions after every
  rebase rather than trusting a conflict-free replay.
- 2026-12-16: Worked the review of the rebased candidate. Two findings were
  observable behaviour and the rest were bounded-wait and state-retention
  repairs; each has a regression that was checked against the pre-fix code.
  - A supervised run on an unsupported platform emptied an owned
    `StdioTarget.path(...)` before refusing it, because the platform check ran
    after the `O_TRUNC` open. The check now runs first.
  - A failed pipe attachment left the raw wait4 supervisor unreaped: the shared
    teardown looks for the wrapper only a completed handshake builds, found
    none, and reported a delivered stop without waiting.
  - The reclaim discarded records its drain had already recovered when the
    shared deadline expired; the drain now fills a caller-owned record.
  - A recorded writer completion of `0.0` was replaced by the later callback
    clock; the check is now `is None` rather than truthiness.
  - A transient `/proc` scan omission forgot a live child's signal history and
    re-sent `SIGTERM`; the scan-based filter is gone and reap time retires it.
  - The wake-up pipe's write end leaked once per lifecycle; both ends are now
    released, with rollback if installation fails.
  - A proven drain classified its expiry differently depending on whether the
    deadline fell before or during a wait; the bound is re-decided before
    raising, which also re-anchors the pipe window for a callback that finished
    during the wait.
  - The expiry event reported the narrowed wait rather than the run's
    allowance, which on the forced branch read as `0.0 s`.
- 2026-12-16: Two gate slips, both worth recording. The inline expiry
  re-decision dropped `_await_consumers_bounded` to a 9.84 code-health score,
  so it was extracted; and the one-line trim of `sh/execution.py` introduced
  the -ise spelling of "unrecognized" in a file the spelling gate checks. The
  line cap also forced two real splits: the reclaim moved out of
  `_supervisor_handshake.py` into `_supervisor_reclaim.py`, and the docstrings
  `main` landed in `sh/execution.py` were tightened where they repeated the
  module's own guidance.

- 2026-12-16: The full review of `d55ec75db` returned two blocking pre-merge
  checks and about thirty inline findings. Worked so far, each verified:
  - **Testing (blocking):** the post-start supervision failure route had no
    test. `test_a_post_start_failure_reclaims_the_running_command` drives
    `_supervisor_runtime.main` with a real command that records its pid, then
    fails `_supervise`; it asserts exit 70 and that the pid is reaped, and it
    fails when `reclaim_after_failure` is removed, as the review required.
  - **Unit Architecture 1–2:** `settle_cleanup` and `_reclaim_supervisor` now
    return what they found (`_CleanupOutcome`, `_ReclaimResult`) and the caller
    reports it, so each query is assertable without a reporting double. The
    control-socket close moved to the record's own `release`.
  - **Unit Architecture 3–4:** `_raise_if_io_finished_late` is renamed
    `_finalize_captures_and_raise_if_io_finished_late`, and
    `publish_group_outcome` returns `_PublishOutcome` so a raising hook is
    `HOOK_FAILED` rather than indistinguishable from a delivered event.
  - **Unit Architecture 5 (partial):** the drain now reaches the line tracker
    through `_CollectionContext.activity` and `_DrainState.activity` rather
    than the frozen bundle. The field remains on `_SubprocessExecution` as the
    composition root, because four other modules compose callbacks against it
    and moving those is wider than this round. Recorded as partial, not done.
  - Six inline items are also repaired: the `awaital` typo, first-person plan
    prose, the inverted `expire_during_wait` flag, and a tautological
    assertion. The remaining inline items are listed in the review and are not
    yet worked.
- 2026-12-17: `scripts/verify_supervised_coverage_contract.py` fails its own
  timeout case on this host: `_check_timeout` reports "the timeout worker never
  started". The committed version fails the same way, so it is not a regression
  from this round's work, and the bash contract script — which runs the same
  two-second timeout, but without a fork — passes.
  - What was ruled out by measurement: the child does write its marker under
    `run_sync` with that exact environment (6/6 in isolation); supervisor
    startup takes about 0.1 s, so two seconds is ample; no earlier case leaves
    a live worker; and a deliberately planted orphan does not break it either.
  - It reproduces only when `_check_timeout` runs inside `main`, which narrows
    it to state the full sequence leaves and per-case probes did not
    reproduce. Raising the timeout to five seconds did not change it, so it is
    not a scheduling race.
  - A refactor of the two scripts' duplicated helpers was written, measured
    against this failure, and reverted rather than landed: shipping it would
    have made an unexplained failure harder to attribute.
  - This needs a focused diagnosis before the PR is mergeable, because the
    wheel workflows run the script and the `verify-wheel-install` context
    depends on it.
- 2026-12-17: **Diagnosed, and it was not the script.** `strace` showed the
  child being killed by `SIGTERM` while still importing modules — it never
  reached `signal.signal` or its `os.fork`, so no marker was ever written. The
  two-second run deadline is also the supervisor's startup budget, and Python
  startup was taking longer than that.
  - The cause was `/tmp`: it held 318,428 entries, because this session's
    probing created thousands of temp directories. Every temp-file operation
    on the host had become pathologically slow.
  - Run with a clean `TMPDIR`, the script passes twice in a row, and the bash
    contract script passes the same way. Both are unchanged from their
    committed state — the refactor of their duplicated helpers stays reverted,
    since the failure it was measured against was environmental.
  - Lesson: a failing check on a shared host is evidence about the host until
    proven otherwise, and probe scratch must be cleaned as it is made. The `8.0`
    and `5.0` timeout experiments were both wrong answers to the wrong question.
- 2026-12-17: With the host healthy, the review's remaining items were worked
  and the reverted refactor landed. Each was checked against a negative control
  where the item was about test strength:
  - **Final records now require all six cleanup fields.** Defaulting an absent
    one to empty or false reported a supervisor that published no cleanup
    outcome as clean. Parameterized over the keys; reverting one field to the
    optional decode fails it with `DID NOT RAISE`.
  - **Both ready-line callbacks must complete.** Both work-window cases asserted
    only that *some* callback finished — the first genuinely completed only
    `leader-ready` and would have passed a drain that cancelled the other.
  - **The contract scripts' duplicated helpers moved into their shared module**,
    and the two unreachable `_wait_dead` calls are gone. Both scripts run
    end-to-end.
  - **`_work_deadline_for_drain` reuses `_work_deadline`**, so the drain and the
    post-drain checks cannot disagree about when work was late.
  - **The required-field validators share one absence check**, which the
    duplication gate flagged when they were written out three times.
  - Two items were attempted and reverted: narrowing the expiry reconcile to
    `_DrainPair` (ruff then demanded the `return None` back), and retrieving a
    released reader's outcome (the doubles raise a designed sentinel there, so
    surfacing it fails cases that are correct).

## Outcomes & retrospective

Implementation and documentation are complete. The deterministic gates
(`check-fmt`, `markdownlint` including spelling, `python-lint` with Ruff,
interrogate, both Pylint passes, DF12 Pylint, Ambrleaks, Skylos and nose
duplication, and `typecheck`) pass for the published candidate, the targeted
policy/spawn/supervisor/lifecycle/teardown/review-contract suites pass, and the
CodeScene delta reports no issues. Ten CodeRabbit review rounds were
reconciled: the lifecycle, protocol, descriptor, and documentation defects they
found are repaired with regression tests. Two findings in the third round were
already fixed by the Linux-safe import changes (the guarded `fcntl` import and
the `os.wait4` shim), and the attachment-failure grace finding did not apply
because the supervised route already passes a two-second failure grace. The
fourth round tightened final-record validation, `/proc` scan failures, signal
semantics, terminate-frame construction, startup pipe release, descriptor
ownership, test portability, and the plan's startup-failure wording. The fifth
round replaced the stat scan with the kernel's per-task children list,
implemented `communicate()` for the wrapper, added the asyncio output fallback
after a failed startup, removed the timeout test's post-readiness liveness
race, guarded the Windows-incompatible test modules, and qualified the
ordinary-exit guarantee. The sixth round retired a reaped child's signal
history, reported an unreapable supervisor, validated the spawn request's grace
strictly, converted `OverflowError` to a protocol error, and asserted the
teardown's full escalation path in its test. The seventh round made a failed
scan stop the command before escaping, reworked `communicate()` to close and
feed stdin concurrently, and moved the pipe helpers into their own module. The
eighth round carried the supervisor's escalation fact into the teardown
outcome, qualified the ADR's pid attribution for the startup-reclamation log,
and moved the review-contract tests onto a socket-pair fixture. The ninth round
retried discovery after a scan failure, isolated the supervisor interpreter with
`-I -S`, bounded the spawn request, required an integer protocol version,
translated JSON parser limits, and split the round loop and failure mapping
into their own modules. The tenth round removed a quadratic membership rebuild,
retained fallback signal failures, chained the missing-status cause, corrected
the ADR's flags and diagnostic name, and moved the exited-sibling test onto an
unwatched `Popen` child. The ExecPlan assessment's first round added the
startup deadline, the incomplete-cleanup drain bound, discovery recovery, the
`cuprum.supervisor_unavailable` record, and byte/`wait_for` verification tests.
Its later rounds tightened PID-namespace identity, cancellation-safe settlement
and reconciliation, drain classification, policy-scoped deadlines, bounded
supervisor startup, host-side setup diagnostics, and installed-wheel evidence.
The third round's findings are repaired with tests for the settled collection
deadline and for the direct policies retaining their full exit wait, and the
users' guide now names the synchronous startup calls that cannot be interrupted
mid-call. The fourth round's cancellation, unproven-cleanup, and run-deadline
gaps are repaired with public-boundary and wrapper-level regressions, and the
macOS lifecycle deselection keeps that leg's guard intact. The fifth round's
timing-sensitive drain rules are covered by callback-activity regressions, the
public lost-final-record case, and the extended installed-wheel fixture. The
sixth round's timing edges, including the late stdin producer, are repaired and
pinned, and the duplication gate records the post-exit module in its reasoned
import-declaration family. The seventh round's post-drain recheck and expired
unproven-deadline case are covered by a public unterminated-line regression and
a unit case, and the fixture caller now exercises stale removal and
missing/empty rejection. The eighth round's synthetic-expiry ordering,
on-time-unproven result, and capture-finalization cases are repaired and
pinned, and the wheel jobs run an allowlisted bash coverage command. The ninth
round's cancellation and active-callback-budget cases are repaired and pinned.
The tenth round's no-timeout settlement and EOF-bound split are repaired with
public regressions, and the eleventh round's dynamic work/EOF transitions and
synthetic work-window reporting are repaired and pinned. The twelfth round's
idle-wake and bounded-reconciliation cases are repaired with public
regressions. The thirteenth round's cancellation-finalization and
drain-preservation cases are repaired and pinned: a cancellation while
reconciliation is parked finalizes its settlement and consumers before it
propagates, and an expired reconciliation reports the text of a stream that
already settled rather than discarding it. The fourteenth round's
repeated-cancellation gap is repaired with a coordinated double-cancel test
against a real shielded settlement, the bounded reconciliation now lives in its
own module, and the review-contract suite records an exact-file override for
its function count. The fifteenth round's timer-disposal suppression is
repaired and pinned with a coordinated disposal test, and the production
reconciliation is exercised directly: a twice-cancelled run settles its readers
and releases its transports before the cancellation returns. The late-line case
records the drain's first pipe-window selection and asserts the callback starts
after it. The sixteenth round's timer classification is repaired and pinned,
and the production reconciliation case checks real readers, a real capture
spill, and real transports at return. The seventeenth round's file-size
requirement is met by splitting both added test suites into per-concern
modules, each below 400 lines, with the shared doubles and conftest fixture
carried alongside. The eighteenth round splits the remaining two oversized
suites, restores the POSIX scope the split had narrowed, and pins the
independently cancelled settlement as an expiry after an earlier handled
cancellation. The pre-merge checks' warnings are also repaired: the migration
guide signposts the policy, the developers' guide documents the supervisor
internals, the frame decoder and its size bound have Hypothesis properties, and
the supervised cleanup outcomes publish through the `group_teardown` event and
`cuprum_group_teardowns_total` counter. The twentieth round routes the
supervised records through the documented teardown logger and extends the macOS
lifecycle manifest and its path filter to the split contract modules. The
twenty-first round extends that filter to the supervisor production modules and
corrects the developer guide's logger wording. The twenty-second round
completes the developer documentation's module boundaries and adds generated
properties for the drain transitions, cleanup rounds, validators, and grace
clamp. The twenty-third round models the writer's transitions and the per-scan
signal check with generated adoption, and corrects the module-boundary
documentation. The twenty-fourth round records every cleanup scan and asserts
each signal belongs to the scan that preceded it, with adoption verified for 82
of 100 generated cases. The pre-merge checks on the twenty-sixth head added two
warnings and one error, all repaired here: the caller-cancellation wait in the
reconciliation is now bounded by the cleanup window, so a settlement that
suppresses cancellation cannot hold a run's cancellation, and it is pinned by a
self-bounding regression that fails rather than hangs without the bound; the
supervised wrapper takes its clock from the attached observation instead of
calling `time.monotonic` directly; and the developers' guide now describes the
new internal boundaries — `_subprocess_stream_wait.py`,
`_subprocess_stdin_hold.py`, `settle_cleanup` and `settle_supervised_cleanup` in
`_supervisor_teardown.py`, `_LineActivity`'s started event, and
`mark_cleanup` — in the developers' guide's module-boundary and supervised
internals sections, with the design document's drain description. The
twenty-sixth assessment's two remaining defects are repaired: an expired
reconciliation now cancels and observes each consumer independently, so a
stream parked past the cleanup window contributes its own empty capture instead
of discarding its neighbour's completed one; and the pipe window's start
notification is pinned by a drain-level regression that fails if the round
never wakes on a callback starting inside the EOF window.

The formal review's remaining unresolved threads named five defects, all
repaired on `4f2fe88c3` and each pinned by a regression checked against a
deliberately wrong implementation:

1. An unproven supervised run swallowed a producer that failed after the
   command exited; the drain now reads the held writer's outcome and raises it
   before handing back the streams.
2. A teardown that escalated to the last-resort kill left the wrapper's
   allowance unspent, so the execution finalizer could start a second one; the
   outer expiry now records the wrapper incomplete with its allowance spent.
3. The bounded-reconciliation fallback is pinned per stream, so a parked reader
   no longer discards its settled neighbour's capture, and a failed reader no
   longer replaces the caller's `TimeoutExpired`.
4. The `late-worker-line` fixture is released by the test once the drain records
   its pipe window, replacing a fixed delay that raced the selection.
5. `wait_dead` asks the scheduler state through the shared exit probe, so an
   unreaped zombie of a worker the test does not own no longer reads as
   running, and an unobservable host skips instead of failing.

The bounded-join thread's follow-up named one further defect: a settlement
abandoned at the cleanup window never reaches its own teardown, so the run's
spill files and parent-side output pipes stayed open. `_release_abandoned_run`
now closes both in the abandonment path, and
`test_an_abandoned_settlement_releases_captures_and_transports` in
`test_stream_abandonment_contracts.py` checks the real spill file and the real
transports with the reader parked throughout. Neither half of the release is
load-bearing on its own: removing either makes that case fail on its own
assertion.

The round-29 assessments named three further defects, all now settled:

1. The direct routes are bounded too. `_reconcile_shielded` and the post-exit
   cancellation route now call `_reconcile_within_allowance`, which gives a
   shielded reconciliation the same cleanup window and abandons it — closing
   the run's capture sinks — so a callback that suppresses cancellation cannot
   hold the caller.
   `test_the_exit_route_abandons_a_reconciliation_that_never_finishes` fails
   with "must return within the allowance" when the bound is removed. The bound
   must keep the shield as well: the first form replaced it with a plain
   observing wait, and
   `test_a_second_cancel_during_teardown_still_reconciles_the_consumers` caught
   the second cancellation ending the helper before the drain. The wait now
   absorbs cancellation, hands it back, and the helper settles or abandons and
   releases before re-raising it.
2. The initial-cancellation branch does not need a separate release: the
   cancellation reaches the reconcile coroutine, whose shielded `finally`
   closes the captures and transports before it settles. That is pinned by
   `test_an_initial_cancellation_releases_through_the_teardown`, which drives
   the cancellation branch with a real spill and real pipes. Only a settlement
   abandoned while still *running* outlives its own teardown, and that is the
   expiry branch's release.
3. `_release_abandoned_run` no longer suppresses a caller cancellation: each
   step is attempted, an ordinary failure is logged and deferred, and the first
   cancellation is re-raised once both steps have run.
   `test_a_cancellation_during_release_still_propagates` fails with
   `DID NOT RAISE CancelledError` when the suppression returns.

A nineteenth lesson: a regression that awaits a cancellation which may never
arrive hangs the suite instead of failing it. The caller-cancellation and
settlement regressions observe their task with `asyncio.wait` under a timeout,
and the reconciliation cancellation probe is bounded by the cleanup window, so
a regression reports its assertion in a second or two. The failed-reader case
on the timeout route also pins that a consumer's own exception must not replace
the `TimeoutExpired` the caller is owed.

Delivery state as of `0d303c16a`: the implementation, tests, and documentation
are complete, every local gate passes (`make check-fmt`, `make markdownlint`,
`make typecheck`, `make github-actions-lint`, `make python-lint`), all fifteen
directly impacted test modules pass (95 tests, 1 skipped), and hosted CI runs
the full suite for that head. What remains is external: the CodeRabbit
original-issue and ExecPlan assessments for this base/head, the formal review
pass through `comenq`, and the squash merge. The prepared assessment requests
are round-32 (`cuprum-779-original-issue-2026-12-08-32` and
`cuprum-779-execplan-2026-12-08-32`) on plan blob
`a421ead51f6c3f6c6696aa8f8c5646e4e9a604fa`.

The round-32 assessment named five further defects and one scope violation. The
scope violation was the important one: the new allowance applied to every
policy, and issue #779 requires `INHERIT` and `OWN_GROUP` to stay unchanged.
The allowance is now gated on `supervises_descendants`, with
`_reconcile_unbounded` keeping the historical shield for every other policy and
for `lines()`, pipelines, and owned handles;
`test_an_unsupervised_run_keeps_its_unbounded_reconcile` fails when the gate is
removed.

The other repairs:

1. `_release_captures` re-raises the cancellation that `_run_release` reports,
   so a cancellation arriving during the capture close is preserved.
2. A settlement that finishes while the caller's cancellation is outstanding is
   retrieved with `_retrieve_outcome` rather than re-raised, so its failure
   cannot replace the cancellation the caller is owed.
3. The exit route reads each settled stream through
   `_settled_consumer_results` when its reconciliation is abandoned, so a
   stream that finished before the allowance keeps the text its
   `TimeoutExpired` will carry.
   `test_an_abandoned_exit_reconcile_keeps_the_settled_stream` drives
   `_reconcile_shielded` and fails when the fallback returns an empty pair.

The allowance cases moved to
`cuprum/unittests/test_stream_allowance_contracts.py` to keep both modules
under the source ceiling and at a 10.00 code-health score; both are registered
in the macOS lifecycle manifest and workflow filter.

The round-34 assessments named three further cleanup defects and the wheel
snapshot omission. The snapshot was fixed first, in `613fae5ba`. Of the three:

1. An abandoned supervised reconciliation releases the child's output
   transports. The reconciler closes them from inside shielded work, which a
   parked reader can outlive, so `_reconcile_within_allowance` now calls
   `_release_transports` on its abandonment path. That keeps the run module
   under the source ceiling and gives both direct routes the release rather
   than only the post-exit one; closing is idempotent, so a route that also
   releases its own pipes is unaffected.
2. A cancellation recorded while the work is then abandoned is re-raised after
   the release, rather than being replaced by the task's own error.
   `test_a_cancelled_abandonment_still_raises_the_cancellation` fails without
   it.
3. `test_the_post_exit_route_releases_transports_when_it_abandons` drives
   `_collect_stream_output`'s cancellation path and fails when the branch's
   release is removed. The first form of that case re-implemented the context
   instead of calling the route and passed under the mutant; it was replaced
   rather than kept as evidence.

The assessment's first finding — releasing on the initial-cancellation branch —
was disputed at the time. That dispute was **wrong**: the finding stands, and
the round-36 correction below explains why that rebuttal was unsound. The
record is kept rather than rewritten, because the reasoning that made the wrong
answer look convincing is the useful part.

Round 36 produced one confirmed defect and one disproved premise.

The confirmed defect is the capture close: a spill handle sets `closed` before
it awaits `file.close`, so a cancellation landing inside that await skipped the
unlink and left a file whose retry was already a no-op. Measured directly —
cancelling `_release_abandoned_run` during the close left `tmp0ub22te9` behind
without the shield and nothing with it. The close is now shielded and
`test_cancelling_during_the_close_still_removes_the_spill` fails when it is not.

The initial-cancellation release was first reported unreachable and removed.
That was wrong, and the third assessment round named the interleaving the
rebuttal missed: the reconciliation runs under a shield that waits for its
inner task *without a bound*, so a reader that suppresses cancellation keeps
that task in the consumer gather and it never reaches capture finalization. The
probe had used a plain coroutine as the reconcile, which has no shield, so it
always settled — the test was measuring the wrong thing. Re-probed with the
production reconciliation, a real spill and real pipes: the spill survived and
the stdout transport was still open at return. The cancellation branch releases
the run once the allowance expires with the settlement still running, and
`test_a_cancelled_production_reconcile_releases_the_run` fails without it.

The lesson is recorded because it cost two rounds: a probe must exercise the
production object, not a stand-in that omits the very mechanism under test.

Four tests also patched the cleanup-window binding of the wrong module; each
now patches the binding its wait reads, and the abandonment cases' reconcile
parks past the window itself rather than behind the reader, which had been
masking which branch ran.

Round 39 named the last cleanup gap: stdin. The writer's close lives in the
frame that finishes the write, so a producer parked inside `__anext__` never
reaches it, and `_cancel_stdin_writer` stops waiting when its budget expires.
The abandonment release now closes stdin too — skipping a stream that is
already closing, so the writer's own close is not reported as a pipe error — and
`test_an_abandoned_run_closes_stdin` checks a real pipe belonging to a spawned
child; the producer itself is not simulated, because what that case tests is
the release step, not the reclamation. The documented cleanup contract in the
users' guide, which promises stdin is closed on every exit path, is what makes
this a defect rather than a preference.

Round 40 found the remaining stdin gap. Closing stdin on abandonment only
covers a settlement that never finishes: when the consumers settle and the
reconciliation completes, `_reconcile_bounded` returns without abandoning, and
the writer — whose reclaim budget is shorter than the reconciliation window —
is still parked. A surviving descendant then keeps the parent-side pipe open.
`_release_parked_stdin` closes stdin for the supervised policy only, and
`test_a_finished_reconcile_closes_a_parked_writers_stdin` drives it with a real
pipe and a parked task, failing when the release is removed.

Round 41 then showed the release belonged in neither of those two places
individually. Every completed-reconciliation route can finish while the writer
is parked — the first bounded wait, a settlement that finishes during the
cleanup window, and the direct routes' allowance — so the release moved into
`_release_after_drain`, which wraps the reconciliation coroutine and runs in a
`finally`. The same round found that the release swallowed a cancellation
arriving during the close; it now re-raises it, and
`test_a_cancellation_during_the_stdin_close_is_not_swallowed` fails without
that.

Round 42 found the race the wrapper introduced. The close is shielded, so it
can still be waiting for buffered bytes when the allowance expires — and the
abandonment path then found a stream already marked `is_closing()` and skipped
it, leaving the descriptor to a frame that might not run again. A stream in
that state is now forced with `_abort_stdin_transport` rather than skipped. The
first regression for it recorded the abort against a transport double, which
showed only that the method was called; round 43 rejected that as evidence, and
it was replaced with
`test_an_in_progress_stdin_close_releases_the_real_descriptor`, which holds the
read end with a grandchild that never drains, so the graceful close cannot
flush, and then reads the transport's real pipe.

Round 44 closed the review with two corrections. The first corrected a claim
posted in the review replies: the shared consumer settle was said to be
bounded, and it was not. `_settle_consumers` awaited an unbounded
`asyncio.gather`, so a reader that suppresses cancellation held the drain and
the caller with it; only the expiry paths were bounded. The gather now settles
inside `_READER_SETTLE_S`, half of `_INCOMPLETE_CLEANUP_DRAIN_S` so the outer
allowance always outlasts the gather it wraps. A reader still pending when the
window closes is abandoned, reported on the drain channel as
`ConsumerAbandoned`, and every reader that did finish keeps its own capture —
an abandoned gather is not a failed drain. The window lives in
`_cleanup_windows`, a leaf module, because the drain and the post-exit path
cannot import one another; `_consumer_awaitable` and the abandonment rules
moved to `_stream_drain_finish` to stay inside the size cap.

The second was a test fix taken too literally. The reconciliation case was
given its release in a `finally`, but the guard started *after* the call that
can raise, so the negative control — a `_cancel_twice` that raises — still
hung. It now starts before, and the same control fails in under a second.

Round 45 closed the remaining review findings. The wake-up pipe recorded its
relocated endpoints only after both relocations returned, so a failure of the
write-end relocation leaked the relocated read end; each relocation is now
stored before the next can fail, with a regression for that path. The
raw-supervisor attachment cleanup now runs under the shared shield, so a
cancellation during settlement cannot abandon a stalled supervisor, pinned by a
cancelled-cleanup case. A writer that finished before the completion watch
began now tests its recorded stamp against `None` rather than truth, keeping a
legitimate `0.0` completion. Reclaim reporting now separates a confirmed
pre-command failure from an unknown startup outcome: only a failure record from
a pre-command stage suppresses `supervised_record_missing`, so a silent exit
after a command may have been created is reported as unproven cleanup.

Round 46 cleared the hosted CodeScene findings and the remaining review
contracts. The six flagged test modules were split or had helpers extracted so
every touched Python file measures 10.00 locally: the supervisor descriptor
contracts became descriptor, process, raw-cleanup, and reclaim-report modules;
the pipe-window contracts became pipe-window, work-window, and late-EOF
modules; and the large reconciliation, abandonment, allowance, and startup
cases delegate to focused helpers. The maturin wheel snapshot now lists the
five new package modules. The macOS lifecycle manifest and workflow paths cover
the split modules and their transitive support helpers, including
`tests/helpers/pipe_holding_child_support.py`. The five omitted process-group
ownership rows return to the repository-layout module table, whose captions are
renumbered. `install_signal_handlers` now relocates each wake-up descriptor
separately so a failed write-end relocation closes the relocated read end once
without closing a stale descriptor twice; its regression records `os.close`
calls. The async fallback worker cleanup now waits best-effort so it cannot
replace an active failure, and the developer guide describes the manifest's
Linux-only deselections.

Round 47 rebased onto main and repaired the macOS advisory leg. The rebase
adopted main's `TimeoutExpired.stdout` wording while keeping the branch's
line-cap trims; that conflict was the only range-diff change. The macOS leg
then failed because `test_the_supervised_policy_spawns_no_new_session`
monkeypatches `sys.platform` but still needs `os.memfd_create`; the case is now
marked Linux-only and deselected with the other supervised cases, which the
manifest gathers through `_supervision_deselections`, and the developer guide
counts six Linux-only deselections.

Round 48 closed the remaining follow-up threads. The bounded settlement now
reports its own abandonment on both outer paths — a caller-cancellation
allowance that expires and an expired reclaim window — through one shared
reporter that the direct route also uses, with regressions that keep the inner
settlement pending while asserting the warning and patch `_READER_SETTLE_S`
where `_stream_drain_bound` reads it. The exit reconciliation gained a
production-path parked-reader case that checks the inner drain's
`ConsumerAbandoned` report without forcing the outer warning. Reclaim reporting
gained production-path tests through `spawn_supervised_process` for a confirmed
pre-command failure, a silent startup exit, and a recovered started record
without a final record. The worker-readiness fixtures in the two supervised
contract scripts now bound their parent waits, treat EOF as a failure, and have
regression tests for readiness, a stalled worker, and an early-exiting worker.
The supervised-descendant test helpers now skip explicit exit assertions on an
unobservable host, treat unreadable, empty, malformed, unobservable, or
unsignallable cleanup as an error rather than success, and report that error
beside an active test failure in both fallback contexts; direct cleanup callers
now use those contexts. The reclaim grace and forced waits share one deadline,
`above_standard` and the spawn builders document descriptor ownership, and the
forced-wait remainder is asserted exactly.

Round 49 addressed the findings then open. Timeout translation now preserves
the child exit timestamp already recorded by the wait instead of reading the
clock after cleanup, and post-exit collection and late-I/O timeouts report the
expiry through the timeout event and log channels so the normal translator
counts it once. Cleanup-settlement warnings use the shared fail-open logging
boundary with a traceback, without sharing cancellation suppression or
replacing the run outcome. The held stdin writer watches consumer tasks so the
first consumer failure surfaces while the writer is still pending, and the
supervisor control socket closes its descriptor before logging a failure.
Deterministic tests replace clock races with controlled clocks and bounded
observations, release gates in `finally` blocks, and assert exact remaining
windows; the documentation now qualifies complete-subtree claims as bounded
attempts, and the workflow contract follows `from cuprum import name` aliases.
Local formatting, lint, typecheck, Markdown, diagram, and test gates pass.

The stacked follow-up in [PR #882](https://github.com/leynos/cuprum/pull/882)
preserves partial captures and bounds default executor shutdown, including the
await before the join on Python 3.12.0 to 3.12.2. The isolated probe reproduced
the hang on Python 3.12.2 before the fix and passed afterwards.

Further review separated record reading from state publication and signal
routing from the process handle. Supervised teardown preserves a published
writer failure and retrieves the outcome of an abandoned settlement. The drain
tests now verify that their observation double receives an actual abandonment
event before relying on negative checks. Fixture cleanup retains worker handles
because PID reuse within a clock tick can defeat a start-time check. The
combined changes passed all six local gates. Renewed assessments are pending.

The issue and plan assessments of `649c78b5c` identified two compatibility
regressions and a gap in the installed-wheel probes. Six focused cases failed
before the repairs. Both stdin payload records again expose `cuprum_pid` and
`cuprum_stdin_bytes`. The group-wait histogram keeps its existing labels. The
new `cuprum_supervised_cleanup_seconds` series separates the supervisor's
elapsed time from a capped group wait. All 23 focused compatibility cases
passed after the repairs.

The Bash timeout probe now uses separate inherited descriptors, checks a fresh
report and requires the sessioned worker to have stopped at return. The Python
timeout case retains capture coverage. The split test modules follow their
original platform selection. Hosted wheel validation and fresh assessments will
establish whether the revised implementation meets the whole plan and the
original issue.

Review of `243eb073c` found gaps in the macOS path filter and in tests for
readiness, cancellation, and recovery after a lost final record. The current
repair also separates settlement scheduling from record publication, retains
failed waits for the cleanup report, and distinguishes unconfirmed reaping from
the supervision error that triggered recovery. Stream timeout callers supply
their exit timestamps explicitly. See the signal reporting addendum to
ADR-0021. The revised head `462bf6fd6b803485ecaafd643601bb740ed0bfcc` passed
all local and required hosted validation. Formal review and merge remain open.

The Developer Documentation finding on the 462bf6fd6 review is resolved in this
revision. The ten commits omitted from the earlier plan entry are recorded
below in order. Each row gives the resulting head, the repair, and its direct
test evidence. The six local gates, ten required hosted checks, CodeScene, 408
macOS lifecycle cases, and six installed-wheel probes passed cumulatively at
`462bf6fd6b803485ecaafd643601bb740ed0bfcc`.

| Resulting head                             | Repair                                                                                                                                                        | Direct test evidence                                                                                                            |
| ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `891f3bfef2f85369a4449e5790b2f68baa6236df` | Carry supervisor descriptor-release failures through terminal records without losing command or spawn errors.                                                 | Cleanup-result, protocol-record, and startup-reclaim contracts cover publication and failure outcomes.                          |
| `81afcf9f239bf24599bb647576df9bf47d987ef9` | Publish signal setup stage and errno to the host before command spawn.                                                                                        | Framed failure response is checked and the test verifies the command never starts.                                              |
| `376f6231932781fa97348e5095285c8c5c64b9cb` | Preserve host environment, ignored signals, and input errors; separate setup, supervision, and pipe handling; publish cleanup events before warning handlers. | Startup, cleanup, and macOS lifecycle contracts were extended; the cumulative repository test gate passed at the recorded head. |
| `f0b763f30e37776725687ca3165b174a9fd15e04` | Extract wake-pipe relocation and spawn-error mapping, and isolate worker capability and cleanup fixtures.                                                     | Startup reclaim contracts exercise error mapping and child-specific cleanup.                                                    |
| `658a0a0a313f59297f8800e8f0fcc9ad8e57bbb5` | Clarify supervisor publication and record failures, signal refusal publication, captured environment, and cleanup ownership.                                  | Signal-reporting and supervisor-startup contracts were updated; cumulative six gates passed at the recorded head.               |
| `a82e9ef1d80687024180055de292c4d27a2488ba` | Separate hook settlement from line dispatch and distinguish absent exit status from unreadable cleanup records.                                               | Exit-publication contracts cover both cases through the process waiter.                                                         |
| `22fc482332cec6c1e3bf1402118f4d3ce95da8c9` | Apply drain expiry decisions to every callback-notification round and return immutable transitions.                                                           | Repeated-notification tests cover bounded and unbounded consumers.                                                              |
| `5296604a152b9d1c7f83387977bef7283a7d5a80` | Include synthetic deadline cases in the macOS lifecycle manifest and workflow trigger.                                                                        | Manifest and workflow contract tests cover the added module selection.                                                          |
| `e037e42ef51038b8de4d547ee30c68da763202bc` | Preserve stream decode and startup failures at expiry, pass explicit exit timestamps, and add portable regression modules to macOS selection.                 | Stream reconciliation, settlement, subprocess-timeout, startup-timeout, and lifecycle selection tests cover these paths.        |
| `462bf6fd6b803485ecaafd643601bb740ed0bfcc` | Disarm the startup timer after pipe attachment failure while preserving shielded cleanup and later caller cancellation.                                       | Startup-reclaim and startup-timeout identity tests cover both outcomes across the original deadline.                            |

The guide's current signal contract names `signal_or_publish_refusal` in
`_signal_reporting.py`, returns `SignalDelivery`, and delegates the refusal log
and event to `report_group_teardown` in `_group_teardown.py`. Both guide
references name the same helper module. Its supervised internals section names
`_supervisor_runtime.py`, `_supervisor_pipes.py`, `_supervisor_channel.py`, and
`_supervisor_failures.py`. ADR-0021 records the signal-reporting change in a
dated addendum. The design and guide describe the startup failure reporting and
callback-notification deadlines implemented through these ten commits.

### Attachment recovery follow-up on 29 December 2026

| Resulting head | Repair                                                                                                           | Direct test evidence                                                                                                                                                                                                                              |
| -------------- | ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `b1e793181`    | Recover supervisor cleanup after partial pipe attachment.                                                        | `test_partial_attachment_releases_retained_stdout_and_reports_incomplete` checks the public error and cancellation paths; `test_raw_settlement_recovers_final_record_within_shared_budget` retains a known final record when the peer stays open. |
| `7ee95e0ea`    | Set the control socket non-blocking before spawning, so attachment recovery cannot block on a silent supervisor. | `test_silent_attachment_cleanup_returns_under_an_independent_watchdog` passes for both error and cancellation. `test_partial_attachment_releases_retained_stdout_and_reports_incomplete` passes with asyncio debug enabled in both modes.         |

At `7ee95e0ea844985738f034361eca3e661668a924`, all six local gates, ten
required hosted checks and CodeScene passed. The macOS lifecycle leg passed 444
cases and the installed wheels passed all six probes. The independent watchdog
failed in both modes before the non-blocking fix and passes in both modes on
this head.

### Review 6522772233 on 27 December 2026

Count a decoded line throughout observer backpressure and hook settlement.
Exercise observer-only streams, cancellation before and during the wait, and
late completion. Report both expired allowance and failed reclaim within
shielded pipe-attachment recovery. Check that the attachment error or caller
cancellation still reaches the caller.

Separate failure reclaim and standard-stream release from signal handling. Pass
the loop clock into reclaim and escalation decisions and read the stdin task
through its declared type. Include the new modules in the wheel inventory. The
developer guide and design now describe signal setup failures and the expiry
check on each callback notification. Record subsequent gate and review results
against the published commit in the PR review index.

### Assessment follow-up on 28 December 2026

Commit `4397eeb6b` implemented the 27 December repairs. Review confirmed the
deferred wait count, module boundaries, explicit clocks and documentation.
Follow-up testing covers a cancelled synchronous reader handing its final line
to a fresh task and a warning handler raising while the supervisor remains
unreaped.

Exercise the partial attachment path with stdout attached and stderr attachment
failing. Verify that the host releases stdout while another writer remains open
and preserves a known incomplete cleanup report within the original allowance.
Keep the primary exception or cancellation visible. Repeat the local gates,
hosted wheel probes and both assessments before merge.

### Missing terminal record on 28 December 2026

Commit `b1e793181` closed partially attached pipes, recovered known incomplete
records and preserved cancellation across deferred delivery. Commit `7ee95e0ea`
sets non-blocking mode at `cuprum/_supervisor_spawn.py:165` before the
supervisor spawn, so a silent supervisor cannot defeat the deadline. The public
regression
`test_silent_attachment_cleanup_returns_under_an_independent_watchdog` passes
under its independent watchdog for both error and cancellation.
`test_partial_attachment_releases_retained_stdout_and_reports_incomplete` also
passes with asyncio debug enabled in both modes. The separate
`test_raw_settlement_recovers_final_record_within_shared_budget` verifies that
a known final record survives a retained peer.
