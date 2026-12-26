# Bound presentation across the sink lifecycle before v0.2.0

Status: Milestones complete. PR review and release verification remain open.
Approved revision `45c20909d`.

[Issue #826](https://github.com/leynos/cuprum/issues/826) supersedes the
documentation-only proposal. [Lody session][session].

## Purpose and big picture

A sleeping presentation sink must leave the event loop free to time out a
command. Demonstrate that the entire synchronous call returns while the sink
remains blocked, that capture survives presentation loss and that repeating
this experiment cannot accumulate unlimited stranded workers. Promote bounded
delivery during the beta once the evidence below supports it.

## Constraints

Keep Python fully functional without the optional extension. Preserve explicit
bounded customization and synchronous inline thread affinity, immediate errors
and broken-pipe policy for explicit `RunOutputOptions(delivery=None)`. Never
close caller destinations. Keep capture, observation, process cleanup and
native pumping independent. No release, version bump, external repository edit
or general timeout guide.

## Context and orientation

Start at [contents](../contents.md), [layout](../repository-layout.md) and
[design](../cuprum-design.md). In cuprum/, _command_execution_config.py and
_pipeline_config_setup.py create workers. _bounded_delivery.py queues data,
_sink_lifecycle.py owns sessions and sh/line_options.py also opens sessions.
Trace both entry routes and the handle and stream cleanup guards before
editing. Inspect sinks/github_actions.py for frames and retained fragments. The
fourteen bounded-delivery test and support files already span 2,859 lines. The
plan for #821 sets a deadline precedent. No comparable repeated size increases
were identified for this lifecycle.

## Conformance basis

Freeze baseline `fd24f4730` and the [issue plan][issue-plan]. Preserve
[ADR-0025](../adrs/adr-0025-bounded-output-delivery.md) as history. Follow the
[ADR process](../documentation-style-guide.md#architectural-decision-records-adrs).
Use #821 for execution, #825 for optional capture migration and #836 for
coordinated documentation. Record each milestone's tests against its commit.

## Tolerances (exception triggers)

Keep each implementation module below 400 lines. Review scope before exceeding
6,000 added code lines (roughly one existing suite for new tests plus the same
allowance for implementation, model, benchmark and contingency), 300
configuration lines for verification jobs and pins, or 1,500 documentation
lines across this plan, decision and guides. Count additions by purpose from
the baseline. Escalate new runtime dependencies, changed native ownership,
unbounded adapter state, missing proof coverage or a failed migration before
promotion. Keep #826 open if release evidence requires a maintainer decision.

Scope review on 23 December 2026. The review head already adds 5,708 Python
lines and 266 model lines. Accept the additional focused regression tests and
repairs crossing the 6,000-line estimate. An unread pipe reproduced a CPython
shutdown abort (signal 6), and stage one sampled wall time after opening
despite charging opening to its duration. Keep the repairs within the existing
standard stream and stage clock boundaries. Both full-pipe exit tests and the
paired clock test passed locally after the repairs.

## Risks

A daemon can outlive its loop. Retain immutable run metadata and destination
references, detach loop notifications on shutdown and require callers to keep
destinations usable through eventual close. A stuck operation can consume a
slot forever. Avoid joining on the event loop or using its default executor.
User callbacks, spill I/O, native code holding the interpreter lock, scheduling
and operating-system reaping remain outside hard timing guarantees.

## Progress

- [x] 2026-12-16. Inspected baseline, deadline and adopter.
- [x] 2026-12-16. Baseline passed 69 focused tests. Reproduced missing
  admission and exercised the first worker changes in 21 focused cases.
- [x] M1. Establish admission, accounting and measurement.
  At `33a8ba382`, 143 focused tests, the delivery benchmark, formatting, lint,
  type checking, the full test suite, Markdown and Mermaid checks passed.
  CodeRabbit requested an amendment index and status link for ADR-0013. Added
  both in the documentation follow-up.
- [x] M2. Transfer lifecycle ownership and verify races.
  At `a40967dd6`, 176 focused tests and all repository gates passed. For the
  CodeRabbit question, injected expiry at the second opening budget check on
  command and pipeline text and byte runs, both handles and line streams. All
  seven prevented spawn, finalized once and released the worker.
- [x] M3. Add model, correspondence and negative controls to CI.
  On 2026-12-21, split the lifecycle and admission projections to keep the
  cyclic state graph tractable. FizzBee 0.5.4 explored 387 admission and 13,796
  distinct lifecycle states. Both mutants failed as intended. Five CrossHair
  contracts, four real ownership traces and a capture scenario passed locally.
  See the [model evidence](../../verification/delivery/README.md) for bounds,
  assumptions and counterexamples. Hosted model checks passed on `3221b4e2f`.
- [x] M4. Select defaults, migrate and verify adoption.
  At `3221b4e2f` the local gates, CodeRabbit follow-up and ten required checks
  on [PR #881](https://github.com/leynos/cuprum/pull/881) passed. On
  2026-12-21, the expanded five-trial benchmark swept 10, 50 and 250 ms on
  public commands too. At 256 KiB no burst lost output in fifteen trials. At 64
  KiB one 50 ms trial lost 8 KiB. At 256 KiB blocked writes and flushes with 50
  ms grace settled within 50.49 ms in this sample. Choose four full 64 KiB
  reads and the smallest tested allowance covering the earlier 31 ms successful
  public call. On CPython 3.14.7, imported Lading `03efff6` from its unmodified
  source archive with the candidate first on the import path. Held all 16
  presentation permits, then invoked `invoke_via_subprocess` with
  `CommandContext(max_capture_chars=8193, echo_stdout=False,
  echo_stderr=False, timeout=10)`.
  A Python child wrote 262,144 repeats of `ABCD` and `dcba` respectively. The
  facade returned exit zero and the exact first 8,193 characters on each
  stream. The installed wheel check below followed this source test.

- [x] 2026-12-17. Validated shared admission, payload bounds, diagnostics
  and the benchmark. The full suite passed with one Python worker and a
  dedicated scratch directory. Review identified a missing backend error
  contract. The corrected benchmark passed in the subsequent gate run.

- [x] `71df5bb29` preserved subclass routing and deferred descriptor access.
  `864d02b4f` integrated the native pump test changes from main. All local
  gates and the Lading source check passed on the combined tree.
- [x] Typed admission outcomes and opening coordination passed the lifecycle
  traces, 191 focused tests and repository gates. Local review requested that
  module responsibilities stay in the repository layout.

- [x] 2026-12-22. Validated `5e987adce` against `f09b86aac`. Formatting,
  lint, type checking, Python and Rust tests, documentation checks, benchmark,
  both model targets, CrossHair, trace and behavioural checks passed. The local
  CodeRabbit pass returned no findings. Hosted CI, coverage and CodeScene
  passed with the extended job skipped. A separate local act probe still
  expects the extension job to save tools. Change #817 removed that step.
  Neither that workflow nor its probe changed here. Excluding upstream changes,
  the diff added 4,937 code and test lines, 119 configuration and build lines
  and 1,116 documentation lines.
- [x] Built `cuprum-0.2.0b3-py3-none-any.whl` from `5e987adce` with
  `uv build --wheel`. The SHA-256 digest was
  `8aa4f1d168c33aae3891d2721d69452f29abf35cbece667b608fe0d00e024f2a`. Installed
  the wheel into an isolated CPython 3.14.7 environment outside the checkout.
  Verified the version and site-packages import, then repeated the Lading
  `03efff6` saturation trial above with exact prefixes and exit zero.
  Separately ran a command printing `complete` with echo enabled, omitted
  delivery, a two-second timeout and a writer held until return. The
  synchronous call took 62 ms, captured the complete line and reported
  `UNDELIVERED`. This was a local beta build. No version changed and no package
  was published. The release owner must verify the distributed artefact before
  final release.

- [x] 2026-12-22. The evidence and guide repairs in `6ffd02d` and
  `a8b2c93` passed `make check-fmt`, `make markdownlint` and `make nixie`. The
  ownership repair in `c1de8c6` passed those commands, `make lint`,
  `make typecheck`, `make test`, `make delivery-bench`, `make delivery-model`,
  `make delivery-model-negative`, the CrossHair contracts, behavioural tests
  and trace checks. Local CodeRabbit returned zero findings on each commit.
  Hosted CI and CodeScene passed at `c1de8c6`. Repeated the isolated CPython
  3.14.7 trial using the wheel built from that tree. Its SHA-256 digest was
  `300de720a4064cacecb265ef4ab1b935458173b4b59b37ccf41351c9b86a3401`. Lading
  `03efff6` returned exit zero and both exact 8,193-character prefixes with 16
  permits occupied. The default blocked-write probe took 62 ms and reported
  undelivered output with complete capture.

- [x] 2026-12-22. Following `020438f22`, `53cdf02d0` unified reservation and
  registration. `4edba12a3` tested binary routing and live occupancy,
  `64370a626` documented the boundaries and `76d9b2921` recovered interrupted
  CPython registration.
- [x] 2026-12-23. `92d406be4` integrated both line clocks. `b11e4b88b`
  excluded idle retirement from loss reports and `4935a8d4c` recorded the
  opening claim before callback return. `5d257ee26`, `dfe14e08d`, `ec2f40197`
  and `640db6ea7` separated policy, registry rollback, FIFO reporting and
  session routing from worker ownership.
- [x] 2026-12-24. `77bcf1a02` paired the first pipeline clocks before opening.
  The delivery writer and GitHub Actions frames use `_delivery_standard.py` to
  avoid holding standard buffer locks at interpreter exit. `85b920f83`
  installed a `NullHandler` in `_delivery_report.py` after an unconfigured exit
  warning blocked on full stderr. Configured handlers still receive it.
  `1186af863` and `d9bfc45bc` documented the stream stack and reducer checks.
- [x] 2026-12-25. `0d04a0e60` clarified caller flush ordering. After a
  coverage timeout, `aa55c9274` split five parity witness searches into
  independent tests with unchanged strategies and budgets. All commands in
  [Concrete steps and acceptance](#concrete-steps-and-acceptance) passed,
  including both model targets and 191 focused tests. The eight parity tests
  passed. Local review returned zero findings. All ten required jobs passed in
  [CI](https://github.com/leynos/cuprum/actions/runs/51765357834). Repeated
  `uv build --wheel` and the isolated CPython 3.14.7 trial above. The installed
  beta wheel had SHA-256
  `a57e522613076c4d635be2964671d117c5cde4f962074a6ff2c12ee66f78deba`. Lading
  `03efff6` retained both exact prefixes with 16 slots occupied. Blocked
  default echo returned in 62 ms with full capture and `UNDELIVERED`.
- [x] 2026-12-26. Reviewed scope at 1,499 added documentation lines. Keep
  the additional review history here and limit code changes to tests. A Linux
  pipe forced a short write and a second case forced no progress. Removing
  retry admission or the progress guard in separate in-memory copies failed the
  corresponding probe. The benchmark test now exercises the watchdog expiry
  path.

- 2026-12-26. All ten required checks passed for `5ef899233`. The plan and
  issue assessments found that the installation examples permit published
  beta3. Verified its inline default against tag `v0.2.0-beta3` and qualified
  both guides for the beta4 candidate. No package version change.

## Surprises and discoveries

The shared GitHub Actions lease can retain deferred annotations across
successive runs behind one open group. ADR-0013 guarantees one annotation per
failed run. The original worker now retains its existing charge through
deferred publication or failed retirement. This preserves that guarantee
without adding a second admission policy.

The #821 clock now starts ahead of bounded opening and continues through spawn.
Lading at `03efff6` already selects explicit inline delivery in
[its facade capture path][lading]. The installed beta check exercised that path.

- 2026-12-21. Adapter audit found bounded partial-line prefixes and at most
  threefold workflow escaping expansion. Added production-adapter measurements
  to the benchmark and three long-line regression cases. Decoder pending input,
  caller-sized metadata and redaction remain upstream of queue admission and
  need separate lifecycle accounting. The new focused benchmark tests passed
  (19 tests). The subsequent repository gates passed.

- 2026-12-21. Reproduced counter growth and retained UTF-7 shift sequences.
  Saturate source counters and stop a bounded mirror beyond one pending read.
  The focused diagnostics and truncation tests passed (37 cases).

- 2026-12-21. M2 focused regression suite passed 95 tests, including public
  synchronous opening expiry for commands and pipelines, late retirement,
  cancellation and routing-property failure. Opening and stream routing are
  performed by the original worker. Preparation remains synchronous by
  recording a pending opening and deferring its admitted start to spawn. M2
  subsequently passed the full milestone gates.

## Decision log

- 2026-12-21. Bring the worker-to-bracket handoff forward from M2 to M1.
  Otherwise a completed worker could free a permit while its deferred
  annotation remained live. Wait only after releasing the holder share and
  coordinator locks. Keep pre-spawn opening and lazy admission in M2.

- 2026-12-16. Adapt the existing ordered queue and use one interpreter-wide
  `threading.BoundedSemaphore` for all loops and runs sharing the module.
  Nonblocking refusal is atomic across threads. Awaiter cancellation cannot
  return a permit. An asyncio semaphore lacks that ownership boundary. The same
  worker finalizes, so no additional queue or permit is necessary. Inject a
  small pool for tests. This uses standard-library synchronization with no
  runtime installation cost. Reviewed Cuprum #757, Wireframe #987 and #988 and
  Netsuke #1205 and #1207. Adapt their failure-atomic retained-byte admission
  to the existing Python condition. A byte collector cannot observe worker exit
  or enforce the settlement deadline. No native integration currently justifies
  bridging bytebudget, qubit-budget or budget-context. Reuse #821 arithmetic.
  No native package was added or auditioned.

- 2026-12-16. Select 16 shared slots, the largest tested concurrency
  keeping traced Python worker allocations under 4 MiB and virtual growth below
  3 GiB in both cold and warm sweeps. Linux x86-64, free-threaded CPython
  3.15.2, Python backend, `make delivery-bench`, three trials. Sixteen blocked
  workers added 2,658,355 traced bytes and 4,706,304 resident bytes. At 32 the
  traced cost reached 5,277,935 bytes. Allocator reuse affects resident and
  virtual deltas. Budget separately for queued and active payloads and object
  overhead. The 1 MiB command lost 64 to 96 KiB at 64 KiB capacity and nothing
  at 256 KiB or 1 MiB. Repeat before M4 because lifecycle work changes this
  workload.

## Verification plan

### Abstract model and correspondence

Model two slots, three competing runs, two streams, two queued byte units, one
active item per worker, a small saturating counter and two settlement ticks
initially. Include repeated admission by recycling terminated runs, with
generation separation for late completions. Map reserve, start failure, open,
publish, enqueue, take, enter operation, settle, abandon, return, close and
exit to production transitions. Compare deterministic traces at these
boundaries using barriers and observable sink operations. Include declined
sessions, partial initialization and a permanently stuck call.

### Invariants and progress

Available plus reserved plus live charges equals capacity. Only failed startup
or confirmed exit restores credit once. Each generation opens and finalizes at
most once. Refusal preserves all existing work. Transfer debits queued bytes
and charges active bytes atomically. Abandonment forbids new data calls,
including a flush following a late write. Close follows the last entered
operation. A fixed expiry yields a non-increasing remainder even on repeated
cancellation. Diagnostics have fixed keys and saturate without wrap.

Use [FizzBee fairness][fairness] for advancing time and continuously enabled
Cuprum actions. Require eventual abandonment for pending settlement at expiry
even with a non-returning sink. Require eventual exit only when outstanding
calls return. Never apply fairness to sink return. Check cycles across
admissions. Inject early credit return and double close separately and require
the corresponding invariant violation and retained trace for each.

CrossHair checks deterministic production reducers for refusal, transfer,
release, time and diagnostic bounds. Real threads and asyncio establish
correspondence under the assumptions of monotonic time and runnable task
progress. Neither technique proves scheduler latency. Compare the
[Loom model](../design-loom-native-pump-model.md) and
`cuprum/unittests/test_loom_model_conformance.py`. Python-only changes leave
Loom and Kani unchanged. For changed native transitions or kernels extend their
harnesses and run `make loom` or `make boundary-kani` respectively.

## Plan of work and milestones

### M1. Admission and accounting

First reproduce excess workers, unbounded diagnostics and failed-start leaks in
focused tests. Add a reproducible `make delivery-bench` reporting chunk
distribution, queued and active peaks, adapter retention, memory, thread
counts, loss and settlement latency percentiles by backend, burst, concurrency
and blocking phase. Include capture-only and inline controls. Record host,
versions, trials and cold and warm runs. Sweep capacities and graces. Choose a
cap from measured per-worker cost, concurrent demand and a documented memory
envelope before enabling it.

Acquire before retaining presentation work or starting a daemon. Refuse
exhaustion deterministically with a documented capacity error before spawn for
required setup, and categorical loss for optional late data. Track started
threads in a bounded registry and reclaim on confirmed termination during
admission, including starts racing reclamation. Roll back failed starts. Keep
locks clear of callbacks, I/O and joins.

Preserve source-byte queue semantics. Under one lock also check retained
payload size and item count, including zero-source generated work. Bound active
payload separately and release after dropping references. Bound partial lines
and expansion in adapters. State encoding, allocation slack and excluded object
overhead. Aggregate loss and errors by stream and category with saturating
counts and payload-free events. Test exact limits, oversize refusal, concurrent
transfers and repeated drops.

### M2. Lifecycle

Write failing event-controlled tests for each phase before adapting the
bracket. Snapshot routing and session start before dispatch. Start lazily on
required open, framing, annotation, idle output or first echo. A capture
without presentation uses no permit. Move the #821 monotonic start just ahead
of bounded opening after unrelated preparation and propagate it through spawn
and collection using _subprocess_deadline.py. Preserve distinct pipeline,
streaming and handle lifetime rules. Propagate opening errors before spawn.
Recheck cancellation and expiry before committing spawn. Late success belongs
exclusively to the abandoned worker. Adapters unwind partial setup before
ownership transfer. Never redirect failed output.

Serialize opening frames, shared stdout and stderr admission order, writes,
flushes and closing frames on the worker. At the first terminal transition
store one absolute settlement expiry. Drain and close spend its remainder,
including error and cancellation paths. Process cleanup retains its own policy
and cannot restart settlement. At zero remainder record outstanding loss,
discard queued data and leave eventual close with the worker. Report entered
work separately from known drops. Test close failure and cancellation during
every phase, with no second close or spawn.

### M3. Verification

Implement the model and reducer checks above. Pin the checker in supported CI,
run positive and negative targets and retain bounds, versions, explored states,
assumptions, traces and results. Fail on missing tools, analysis timeouts or
inconclusive results. Test commands, pipelines, streams and handles with pytest
and pytest-bdd. Use an outer subprocess watchdog, barriers, finally-block
release and confirmed exit. Verify full run_sync() including loop shutdown
while a writer remains blocked.

### M4. Default and migration

Select the smallest measured queue and settlement allowance meeting recorded
burst and latency goals. Keep defaults in one location. Test omitted options,
omitted delivery, explicit None and custom policies across command and pipeline
APIs, irrespective of terminal, capture, timeout or destination. Exercise
Lading's capped prefix against a local candidate with saturated echo and
compare exact bytes. Require maintainer prerelease results before final
release. Keep publication outside this work.

Supersede ADR-0025, update indexes, design, NumPy docstrings, user and
migration guides and changelog. Explain queued versus delivered and dropped,
deferred errors, worker callbacks, destination lifetime and inline migration.
Supply #836 with values, measurements, limits and adopter evidence.

## Concrete steps and acceptance

From the repository root run the first command before and after each runtime
change, the benchmark in M1 and M4 and the remaining checks from M3.

```sh
uv run pytest -q cuprum/unittests/test_bounded_delivery*.py \
  cuprum/unittests/test_sinks_github_actions_bounded_delivery.py \
  cuprum/unittests/test_echo_metrics_bounded_delivery.py
make delivery-bench
uv run pytest -q -rs cuprum/unittests/test_delivery_reducers_crosshair.py \
  cuprum/unittests/test_delivery_model_conformance.py
make delivery-model
make delivery-model-negative
```

Have the scrutineer run applicable gates sequentially with logs under /tmp. Run
`make check-fmt`, `make lint`, `make typecheck`, `make test`,
`make markdownlint` and `make nixie` for each implementation milestone. Require
passing checks before `coderabbit review --agent`. Resolve findings before
advancing. Commit and push gated checkpoints. Open the draft after
implementation and follow PR babysitting through assessments and merge.

## Idempotence and recovery

Use a fresh subprocess for blocked-run trials. Retain failed traces and replay
them before changing the model. Revert a failed promotion separately while
preserving explicit bounded fixes. Never reclaim a live permit to make a retry
succeed.

## Outcomes and retrospective

The candidate uses bounded presentation by default. The model and negative
controls passed locally in M3. The first M4 suite exposed functional echo
consumers in the parity harness and live error scenarios. These now explicitly
select inline delivery, including through the new keyword-only option on
`ConcurrentConfig`. PR assessment exposed a second pipeline budget at
collection. The revised collector debits the first stage timestamp recorded
before opening. Echo-only commands also reject an expired budget before spawn.
The worker checks for abandonment after resolving each method descriptor. The
post-repair gates and installed wheel check are recorded above. The
delivery-specific handoff to #836 is recorded in ADR-0040.

The second pre-merge review separated FIFO admission and close reporting from
worker execution. The spawn adapter owns stage timing. The delivery factory
selects presentation and the options module resolves omission. Scrape-time
gauges expose occupancy without observer calls under locks. Warnings run on the
original daemon to keep logging off the event loop.

After the 5912c50 review, admission and finalizer scheduling are explicit
operations. Queue admission and settlement hand-off now belong to separate
collaborators. The status tests cover lazy, blocked and abandoned workers. The
production and benchmark module documentation names the callers and
dependencies. The refreshed PR assessments followed validation of `5e987adce`.

The 7e42451 review isolated the metrics sampler and made opening admission
explicit. One public integration test still saturates the production pool.
Gauge assertions use a separate injected pool with no unrelated owners.

The 9592a16 review exposed a subclass gap in default stderr pinning. Bounded
opening now takes the stream from the bracket and uses inherited adapter
routing. Tests distinguish plain destinations, fallback and worker-only
descriptor resolution. The post-adoption budget guard remains after transfer so
failure always has an owner.

At `c1de8c6`, command and pipeline boundaries inject stderr and the complete
policy into the bracket. Queue admission updates decoder reservations only
after all limits succeed. A close waiter requires a pre-existing expiry.

## Revision note

2026-12-22. Recorded the second installed beta trial and review repairs. The
delivery factory now passes its resource bundle to the worker. A constructor
failure test exercises that path without starting a thread.

2026-12-16. Recorded approval and initial worker measurements for M1.

Initial draft replaces the earlier documentation-only scope on 2026-12-16.

[session]: https://lody.ai/leynos/sessions/2818dd7e-beb3-470c-aa5d-a135735eb4c0
[issue-plan]: https://github.com/leynos/cuprum/issues/826#issuecomment-7705430578
[lading]: https://github.com/leynos/lading/blob/03efff6/lading/runtime/subprocess_runner.py
[fairness]: https://fizzbee.io/design/tutorials/liveness/

On 2026-12-22, formal review of PR #881 prompted corrections to interrupted
launch accounting, unavailable binary views and echo-only handle deadlines. The
worker now delegates FIFO delivery to a writer, and tests inject a recording
queue. The revised candidate passed the checks recorded below.

At `9892e5c97` all gates passed and the installed beta retained both Lading
prefixes at saturation. Review exposed a bootstrap interval where the thread
identifier or liveness sample can still be absent. Require target entry before
reclamation and exercise both windows under a controlled launch.

On 2026-12-22, `020438f22` passed the sequential local gates, both models and
negative controls, 13 formal and behavioural checks, 148 focused tests, five
bootstrap tests, local review and required hosted checks. The installed 0.2.0b3
Python wheel preserved both 8,193-character Lading prefixes at full saturation
and returned from a blocked write in 62 ms with complete capture. Review then
identified an interruption between construction and registration. Replace the
original separate semaphore and counter with one launch set under the pool
lock. Membership reserves capacity before construction, and one exception guard
covers reservation through launch. Test interruption on the first caller line
after either factory or launcher return.

The `64370a626` assessments cleared the interrupted construction path. They
identified a stale admission mapping and CPython's pending-registration window.
The updated table distinguishes confirmed refusal from possibly live work. An
isolated trace probe on CPython 3.12.13, 3.13.13, 3.14.7 and 3.15.0b2 observed
the registered thread before native launch and verified removal of that
attempt's pending entry. The one-slot regression checks replacement in a child
interpreter. No private interpreter state is touched on normal starts.
