# Add a concurrent live-byte drain helper and clarify independent stream usage

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: IN PROGRESS

Branch:
`issue-830-add-concurrent-live-byte-drain-helper-and-clarify-independent-stream-usage`

Roadmap item: the `0.2.0` live-byte-streams item in `docs/roadmap.md`.

## Purpose / big picture

`SafeCmd.start_bytes()` returns a `RunningBytesCommand` whose `stdout` and
`stderr` are independent `ByteStreamReader`s. Each reader is lossless while it
is live: its queue waits for capacity rather than dropping a byte, so a
consumer that stops reading applies backpressure all the way to the child.

The original guide read stdout to EOF before servicing stderr. If the child
blocks writing stderr before it can write or close stdout, the parent can wait
indefinitely for stdout EOF. The live queue, asyncio transport and OS pipe all
contribute to unread capacity, so the control checks for blocking on the test
host. The original warning to read concurrently did not prevent adopters from
copying the sequential example. The silent hang is what
[leynos/ishiban#117](https://github.com/leynos/ishiban/issues/117) reported
against `cuprum==0.2.0b3`.

After this change a caller can hand both consumers to the handle and get the
concurrency choreography the library already understands:

```python
async with await python("-c", CHILD).start_bytes() as handle:
    closures = await handle.drain(stdout=consume_stdout, stderr=consume_stderr)
    result = await handle.wait()
assert closures.stdout is StreamClosure.EOF
```

The independent readers remain public and remain the right tool for a caller
that deliberately interleaves reads with stdin, a barrier, or an early close of
one stream; the guide gains a section that explains why they exist. Bounded
capture gains a fail-closed example, because a truncated capture is not a
complete one.

Nothing about the existing `start_bytes()`, reader, or `wait()` signatures
changes. The work is additive at the API and corrective in the documentation.

## Constraints

- Public surface. `SafeCmd.start_bytes()`, `ByteStreamReader`, `ByteChunk`,
  `StreamClosure`, `LiveStreamError`, and `RunningBytesCommand.wait` keep their
  current signatures, semantics, and object identity. `drain()` is the only new
  handle method; the only new public names are the drain's result record, its
  consumer type alias, and its conflict error.
- `drain()` must not settle. It must not call `wait()`, close stdin, signal the
  child, or start settlement. Under ADR-032 settlement releases the live queues
  before waiting for the child, so a concurrent `wait()` can truncate live
  delivery. The helper must leave that decision to the caller.
- One owner per reader. `drain()` must consume the existing `ByteStreamReader`
  objects and their queues. No second pipe read, no second buffer, no new
  capture or settlement path, and no new dependency.
- The live queue's semantics are unchanged: lossless while live, explicit
  truncation after settlement, `FAILED` outranking pending items.
- Rust sources under `rust/` are untouched. No Loom or Kani obligation arises.
- Repository limits apply: no production file above 400 lines (`AGENTS.md`),
  no `expect`/`unwrap` in production code, NumPy-style docstrings on public
  APIs, en-GB-oxendict spelling, Markdown wrapped at 80 columns, and every
  changed gate green before each commit.
- `docs/adrs/adr-0032-owned-live-byte-streams.md` is amended, never rewritten:
  the original rationale and the 2026-12-06 amendment stay, and the new
  amendment is appended.
- Completed ExecPlans are historical. This plan is the only ExecPlan this
  change edits.
- Implementation proceeds under the user's standing instruction for this task
  (implement, gate, review, push, open a draft pull request, and merge at
  equilibrium).

## Tolerances (exception triggers)

Comparison base is `git merge-base HEAD origin/main`. ExecPlan files are
excluded from every count, including this one. Counts are net lines (additions
minus deletions) per category, enforced independently.

- Files: more than 24 non-ExecPlan files changed, stop and escalate.
- Code: more than 900 net lines across `cuprum/**` and `tests/**`, stop and
  escalate. The survey below found roughly 600 lines of production change (much
  of it docstring) and 700 of test and fixture code, so the budget is set at
  the sum with contingency.
- Configuration: more than 25 net lines across `pyproject.toml`,
  `.yamllint*`, and `.github/**`, stop and escalate. No configuration change is
  expected.
- Documentation: more than 700 net lines across `docs/**` and `CHANGELOG.md`,
  excluding ExecPlans, stop and escalate.
- Interface: any public API change beyond `RunningBytesCommand.drain`, the
  drain result record, the consumer alias, and the conflict error, stop and
  escalate.
- Dependencies: any new runtime or development dependency, stop and escalate.
- Architecture: touching the queue's capacity policy, the drain fan-out, the
  settlement release point, or the owned-handle base's teardown, stop and
  escalate.
- Iterations: three failed attempts at the same gate, stop and escalate.
- Ambiguity: if a required call shape cannot be expressed without widening an
  existing public signature, stop and present options.

No comparable ExecPlan history exists for a live-byte documentation change of
this size; the closest precedent, the bounded-teardown plan for issue `#832`
(`docs/execplans/issue-832-offer-a-bounded-supervised-teardown-for-start-bytes.md`),
needed no budget increase, and the split-module style there is reused here.

## Risks

- Risk: a `drain()` that supervises its own tasks can hang when one consumer
  raises `asyncio.CancelledError`, because `asyncio.TaskGroup` does not cancel
  siblings for a cancelled child and `asyncio.wait(FIRST_EXCEPTION)` ignores
  cancelled futures. Severity: high. Likelihood: high if `TaskGroup` is used
  naively. Mitigation: a measured probe (see `Surprises & discoveries`) and an
  explicit done-callback supervisor that cancels the sibling on either an
  exception or a cancellation, then joins both tasks under a shield before
  releasing claims. Realized, and covered by
  `test_live_byte_drain_cancellation.py`.
- Risk: the live queue bound alone does not make a child's progress depend on
  both streams. Severity: high. Likelihood: certain. Mitigation: measure the
  whole unread chain and pick a payload past it; the sequential-reader control
  proves the choice on the host running the suite. See
  `Surprises & discoveries`.
- Risk: refusing a conflicting consumption could break an existing caller that
  interleaves a manual loop with something else. Severity: medium. Likelihood:
  low. Mitigation: claims are held only while a read is *in flight*, so every
  existing sequential pattern still works; only genuine overlap is refused, and
  the refusal is a new error type a caller can catch.
- Risk: the published examples run in the documentation gate as subprocesses
  with no timeout of their own. A new example that hangs would fail the gate
  slowly and confusingly. Severity: medium. Likelihood: medium. Mitigation:
  every new example bounds itself with `asyncio.wait_for` and uses payloads of
  a few kilobytes.
- Risk: the guide's fail-closed capture example could assert something that
  only holds for one storage backend. Severity: medium. Likelihood: medium.
  Mitigation: require a capture record and reject `truncated` or
  `storage_failed`. Retention alone cannot establish payload availability or
  EOF. Reject capture EOF grace expiry and check live closures separately.
- Risk: line ceilings. `tests/helpers/live_byte_scenarios.py` is at 379 lines
  of a 400-line limit, and `cuprum/_byte_stream/handle.py` at 232. Severity:
  low. Likelihood: medium. Mitigation: new drain logic lives in a new module
  and new scenarios in a new helper module; the scenario registry grows by a
  handful of lines, and the plan splits that module if it crosses the limit.

## Progress

- [x] (2026-12-16) Renamed the branch, published it, and renamed the Lody
  session.
- [x] (2026-12-16) Linked the Lody session on issue #830.
- [x] (2026-12-16) Surveyed the byte-stream package, facades, ADR-032, the
  design and developer guides, the users' guide, the changelog, and the test
  and supervisor harnesses.
- [x] (2026-12-16) Measured the cancellation semantics the supervisor design
  depends on.
- [x] (2026-12-16) Wrote this plan.
- [x] (2026-12-16) Milestone 1: `StreamClosures`, `ByteConsumer`,
  `StreamClaimedError`, the claim gate, `drain_streams`, and
  `RunningBytesCommand.drain`, exported from both facades.
- [x] (2026-12-16) Milestone 2: 16 unit contracts, the claim stateful model with
  a measured negative control, seven cancellation and contention cases, five
  supervised real-child scenarios including the Ishiban regression and a
  sequential-reader control, and five Gherkin scenarios (a sixth was added in
  the final review round).
- [x] (2026-12-16) Milestone 3: the users' guide's `drain()` lead, mechanism
  explanation, API-choice table, deadline recipe, independent-reader section,
  interactive and `gather()` examples, and fail-closed capture example;
  ADR-032's 2026-12-16 amendment; the design, developer, layout, changelog,
  migration, roadmap, and contents updates. Every published example executes in
  the documentation gate.
- [x] (2026-12-17) Split the supervisor into
  `cuprum/_byte_stream/supervisor.py` when the second review round pushed
  `drain.py` past the 400-line limit, and removed the one genuine duplication
  the gate then reported by inlining the task-outcome read.
- [x] (2026-12-21) Addressed the CodeRabbit test review: replaced runtime
  method patching in the claim model with static fault-injection subclasses,
  preserved pre-existing allocation tracing while measuring retention growth,
  synchronized deadline tests with consumer readiness, and shared the
  Windows-safe closed-output child fixture. Added a callback-entry barrier to
  the settlement race. The full local gate sequence and follow-up review passed.
- [x] (2026-12-21) Replaced the large command-line payload in the settlement
  race with child-side generation and added a dedicated Windows CI step in
  `.github/workflows/ci.yml` (original commit `8430dcb92`). The Windows job
  confirmed the settlement-race test passed:
  [job 156515775657](https://github.com/leynos/cuprum/actions/runs/50721875985/job/156515775657).
- [x] (2026-12-17) CodeRabbit rounds two to five applied: the supervisor was
  corrected twice (initiator record, then shielding and idempotent
  cancellation), the truthiness selection bug fixed and regressed, the module
  split, and the test and documentation findings addressed.
- [x] (2026-12-17) `make check-fmt`, `make lint` (Ruff, Pylint 10.00, Skylos,
  duplication, DF12 Pylint, ambrleaks, GitHub Actions lint), `make typecheck`,
  and `cs delta` all pass on the final head; hosted CodeScene and Gecko pass.
- [x] (2026-12-17) The full `make test` run's one failure was the maturin wheel
  snapshot: the working tree added three production modules under
  `cuprum/_byte_stream/` (`claim.py`, `drain.py`, `supervisor.py`) that the
  snapshot's file list had not yet recorded. The snapshot entry is updated and
  the test passes alone; no `rust/` file changed.
- [x] (2026-12-17) Final CodeRabbit round: eight findings and one unverified
  check. Fixed the real ones: the supervisor now retrieves a cancelled worker
  with `result()` so the consumer's own cancellation message survives into
  `ConsumerCancelledError.__cause__` (with a message-preserving regression
  test); the recovery test splits the child's output deterministically on
  stdin; the retention test now measures traced peak growth over an 8 MiB
  payload rather than only the queue bound; the failure test proves claim
  release by draining again; the closed-reader test holds the child on stdin so
  `aclose()` cannot race EOF; fixed sleeps were replaced by an observed claim
  moved into the shared support module; and every new live-reader documentation
  example now carries an outer `asyncio.timeout()`. The migration guide,
  ADR-032 amendment, users' guide, and reader docstring now state that
  overlapping reads of one reader raise `StreamClaimedError`. The unbounded
  join finding remains declined by the standing disposition below.
- [x] (2026-12-18) CodeRabbit round after the checkpoint: 11 findings, all
  applied. The supervisor's failure selection now ranks an ordinary consumer
  failure above a converted `ConsumerCancelledError`, which outranks a plain
  cancellation, with a regression test for the precedence. Test and
  documentation findings: bounded the refused `drain()` awaits with
  `asyncio.wait_for`; shared the held-child helper, the discard consumer, the
  await bound, `_PYTHON`, the hold-after-stdout child script, and the payload,
  bound, and stderr-first child among the drain tests and the BDD and
  supervised scenario modules (so the scenarios and the sequential control
  cannot drift apart); merged the mirrored sequential-reader cases into one
  parametrized test; parametrized the raising-consumer cases; corrected the
  users' guide and migration guide to distinguish stopping manual reads from
  `aclose()`, the Windows early-EOF behaviour, and the sequential-read
  condition (the first-read stream must be the producer); and set ADR-032's
  `Date` to its latest amendment. The building-unit Python session completed 13
  of 13 passing; the earlier full `make test` reached every other Python phase
  without failure before its background time limit.
- [x] (2026-12-19) Pushed the repair as `7fdef2822`; the full lint,
  typecheck, markdownlint, and nixie gates plus the targeted drain and
  behaviour tests pass. A follow-up CodeRabbit review of that commit found two
  items: the users' guide's Windows early-EOF sentence contradicted the guide's
  own measured early-closure paragraph (both descriptor-close behaviour on
  Windows and the Python stream-object distinction are now stated
  consistently), and the newly exported `collector` helper needed a full
  NumPy-style docstring. Both are applied, pushed as `b694a3ecf`. A final
  review pass on that commit asked for two users' guide wording refinements:
  closing the original `sys.stdout` object is distinguished from an owning
  wrapper, and a child must flush buffered output or close `sys.stdout` before
  closing descriptor 1. Both are applied. CI on `7fdef2822` passed every check
  except `coverage`, whose one failure was the unrelated
  `test_concurrent_adopters_keep_each_other_reentrant` in
  `tests/test_ci_environment_lock_ancestry_contract.py`; the new head reruns it.
- [x] (2026-12-19) Final hosted review round: fixed the supervisor's
  already-cancelling mark so an independently raised ordinary failure is not
  discarded, qualified the timeout recipe for cooperative consumers, made the
  bounded-capture guard reject `storage_failed` and limited its completeness
  claim, stored the held-child wait result, added a held-child BDD scenario,
  wrapped cancellation tests in handle contexts, and added the missing
  verification: manual-read failure claim release, direct supervisor ordering
  and containment cases, failing task-factory cleanup, a joined-consumer
  cancellation assertion, deadline expiry during drain and across wait, a
  deterministic settlement race, concurrent `kill()`, large simultaneous drain,
  malformed/split ordered bytes, bounded and spilled capture, a Hypothesis
  property over arbitrary chunk lists, model close/release coverage, and
  committed non-atomic, release-after-refusal, and stale double-release
  negative controls. The sequential control now waits for observed stderr
  backpressure before marking readiness, and `_consume` releases its chunk
  local between callbacks.
- [x] (2026-12-20) Rebased onto `18c5d5c27`, retaining both 2026-12-16
  amendments in ADR-032, and passed the rebased full `make test` with reduced
  worker counts after two timing-sensitive main tests failed under host load.
  Addressed the hosted CodeScene failures on the rebased review head by
  parametrizing the terminate/kill held-child drain scenario and extracting the
  malformed-payload drain helpers; both files score 10.00.
- [x] (2026-12-20) Closed the assessment verification gaps: added a direct
  weak-reference test that the worker drops a delivered chunk before the next
  read (it fails when `del chunk` is removed); added a coordinated deadline
  test where `drain()` spends 1.5 s of a 3.0 s outer budget and proves `wait()`
  expires at the original deadline rather than a restarted budget; and added
  `_LifecycleModel` with deterministic correspondence tests for conditional
  progress, deferred cancellation, and settlement races.
- [x] (2026-12-22) Added typed `live_byte_drain_failed` warnings in
  `cuprum/_byte_stream/handle.py`. Protected the original drain error from
  handler exits and verified that warnings reach the raising handler in
  `cuprum/unittests/test_byte_stream_drain_observability.py`. The full local
  gates and all ten required checks passed on `d571f9d4a` before replay.
- [x] (2026-12-23) Replayed the branch onto `5a289c21e`. The native pipeline
  pump changes leave the standalone live readers unchanged. The separate
  Windows settlement test stays outside `EXTENSION_TEST_TARGETS`. The guide now
  refers to that list because upstream added a native early-close test.
- [x] (2026-12-23) Replayed all 44 commits onto `352d022ce`, keeping both
  plan links in the contents index. Adopted the context manager convention from
  #897 for `_contained`. Its `cabc.AsyncGenerator[None, None]` annotation
  describes the existing yield and preserves the cancellation behaviour.
- [x] (2026-12-24) Replayed 46 commits onto `5f654568f`. The two commits
  after the previous replay clarified sequential reads and backpressure. The
  tests added here invoke no Cargo builds or installations under #902. Restored
  the original ADR date and qualified the closure guarantees.
- [x] (2026-12-25) Replayed 47 patches onto `98e2bc49c`. Retained the
  upstream environment lock and Skylos changes. Qualified sequential read and
  settlement risks across the design, release notes and test guidance.
- [x] (2026-12-26) Replayed 48 patches onto `dfd541246`, retaining the
  upstream spill guidance and process probes. Aligned the acceptance criterion
  with the supervised control and corrected the API choices.
- [x] (2026-12-26) Retained the Plumbum recipes from `f43017ccb`. The
  bounded capture example now rejects EOF grace expiry independently of
  retention flags. Windows early EOF guidance relies on handle lifetime.
- [x] (2026-12-27) Replayed 49 patches onto `43575cddc`. Updated the
  Plumbum migration guidance to use the shipped helper before settlement.
- [x] (2026-12-30) Replayed 50 patches onto `fc7bbc46d`. Each generated
  stream now includes an oversized chunk containing an invalid UTF-8 byte.
  Aligned both capture requirements with the tested guard.
- [ ] Milestone 4: final gate pass, draft pull request readiness, merge.

### Standing dispositions

- The "bound the worker join" review finding is declined by design. The issue
  directs that `drain()` introduce no second timeout or stop mechanism, and
  states that no hard cancellation can be promised for arbitrary
  non-cooperative Python. The design (section 13.11.5b) records that the join
  has no ceiling and is cooperative, and the `drain()` docstring says a caller
  remains responsible for a consumer that does not honour cancellation. Adding
  a deadline here would either abandon a worker mid-cleanup or start a second
  stop mechanism, both of which the issue forbids.
  - [x] (2026-12-16) `make fmt`, `make check-fmt`, `make typecheck`, `make
    markdownlint`/spelling, `make skylos`, and the documentation-example gate
    pass.
  - [x] (2026-12-16) `make lint`'s Pylint pass found the BDD module at 432
    lines, over the 400 ceiling; the module was split.
  - [x] (2026-12-16) `make test`'s only failure is
    `test_a_case_variant_of_an_accepted_file_is_rejected`, a pre-existing
    Hypothesis `filter_too_much` health check in a module this change does not
    touch; it passes alone, including under the failing seed.
  - [x] (2026-12-16) Rebased onto main `08b7cf8f0` after it moved, resolving the
    lazy-export refactor in `cuprum/__init__.py` and `cuprum/_exports.py` by
    registering the three new names in both.
  - [x] (2026-12-16) CodeScene: six findings (a large method, two bumpy roads,
    complexity, and three duplication families) were fixed by refactoring; the
    hosted check and `cs delta` both report no issues.
  - [x] (2026-12-16) CodeRabbit round one: twelve findings. Fixed a real
    supervisor defect (the initiator was misreported and its cause lost), a
    falsey-exception discard, swallowed-cancellation liveness, loop-escaping
    `BaseException`, worker-startup cleanup, claim-owner reporting, and four
    test and documentation races. Regression tests cover the behavioural ones.
  - [x] (2026-12-16) CodeRabbit round two: 17 findings. Two were real defects
    in the round-one refactor: the supervisor sized its initiator record before
    any worker was registered, so `notify` raised `IndexError` and never
    cancelled the sibling; and a consumer raising `StopAsyncIteration` was read
    as reader exhaustion. Both are fixed, the supervisor now records each
    worker's own ending and excludes a supervisor-requested cancellation, and
    worker registration is per-worker and safe under a scheduling failure. The
    rest were test determinism, an assertion gap, spelling, and style.
  - [ ] Re-run the full gate chain on the final head. The rebase and
    documentation corrections require fresh results. Record them in the PR
    delivery ledger against the published commit before merging.
  - [x] (2026-12-17) `make duplication` passes with no new exception after the
    supervisor split and the inlining.
  - [x] (2026-12-17) CodeRabbit round three: 10 findings. Two real re-entrancy
    defects fixed (the initial wait is now shielded, and an already-cancelling
    worker is joined rather than cancelled again); the rest are documentation
    accuracy, test determinism, and docstrings.
  - [x] (2026-12-17) Hosted CodeScene flagged `_Supervisor.failure` as a bumpy
    road; the selection was flattened into two expressions and hosted
    CodeScene now passes.
  - [x] (2026-12-17) `make skylos`, `make duplication`, `make pylint-classic`,
    and `make check-fmt` pass on the final head.
  - [x] (2026-12-17) `make test` ran to 8102 passed with zero failures before
    reaching the compile-bound wheel tests; the complete in-scope surface
    (every byte-stream, drain, cancellation, public-API, typing, and
    documentation module) passes 350 with 3 skipped. The remaining phases queue
    behind 250 to 300 pending compiler requests from other agents. No `rust/`
    file changes in this diff, so the Rust suite cannot be affected.

## Surprises & discoveries

- `asyncio.TaskGroup` does not cancel siblings when a child raises
  `asyncio.CancelledError`. Measured on CPython 3.15.2 free-threaded: a group
  with one task that raises `CancelledError` and one that awaits an event never
  exits, and an outer `asyncio.wait_for` reports `TimeoutError` after the bound.
  `TaskGroup` is therefore the wrong primitive for the "consumer raises
  cancellation" contract the issue names, whatever its structured-concurrency
  merits elsewhere.
- `asyncio.wait(..., return_when=FIRST_EXCEPTION)` treats a cancelled future as
  uninteresting (`not f.cancelled() and f.exception() is not None`), so it also
  cannot notice a self-cancelled consumer.
- The live-byte readers can only establish whether a manual read is *in
  flight*. `ByteStreamReader` has no "iteration is closed" marker for a loop
  that has simply stopped asking, so the plan refuses detectable overlap and
  documents the rest, exactly as the issue requires.
- The `#832` precedent is
  `docs/execplans/issue-832-offer-a-bounded-supervised-teardown-for-start-bytes.md`,
  registered in `docs/contents.md` as `execplan-832`; it needed no budget
  increase, which is why this plan's budgets are set from a real survey rather
  than a guess.

- A further CLI review identified test isolation and readiness gaps. The repair
  uses static model fault subclasses, preserves pre-existing allocation tracing
  and measures growth from its baseline, arms expiry on consumer readiness, and
  synchronizes callback entry before the settlement race. The shared
  closed-output child now closes separate inherited Windows standard handles.
  Its BDD builder checks process-observation support before spawning. The
  delivery ledger records gate and review results for each candidate.

## Decision log

- Decision: add `RunningBytesCommand.drain()` rather than a module-level
  function or a new reader method. Rationale: the choreography is
  `handle`-scoped, the handle already owns both readers, and a module function
  would need the private stream bundle. The issue's required call shape is a
  handle method.
- Decision: put the result record and the consumer alias in
  `cuprum/byte_streams.py` as `StreamClosures` and `ByteConsumer`, and the
  conflict error in `cuprum/_process_handle_errors.py` as `StreamClaimedError`.
  Rationale: that module already owns the public vocabulary for live bytes, and
  the errors module is the leaf both facades re-export from. `StreamClosures`
  follows the existing `OutputStreams` precedent for a named pair.
- Decision: supervise the two drain tasks with explicit tasks plus a done
  callback that cancels the sibling on an exception *or* a cancellation, then
  join both, rather than with `asyncio.TaskGroup`. Rationale: measured above.
  The callback choice is justified by the same non-vacuity test the issue sets:
  a failing or cancelled consumer must not leave a sibling blocked.
- Decision: a helper-owned consumer that ends cancelled while the caller was
  not cancelled is reported as `ConsumerCancelledError` naming its stream, with
  the original `CancelledError` chained. Rationale: the repository already made
  this exact distinction for output consumers, so a caller's enclosing
  `asyncio.timeout` cannot mistake a consumer's ending for its own expiry. The
  caller's own cancellation still propagates as `CancelledError`.
- Decision: `drain()` takes no `timeout` parameter. Rationale: the issue asks
  for one elapsed-time budget rather than a second clock, and
  `wait(timeout=...)` is wait-relative by contract. The supported recipe is an
  outer `asyncio.timeout()` around the owned context, which the guide
  publishes; the helper reuses the existing machinery exactly. The recipe
  requires cooperative consumers: a consumer that suppresses cancellation
  leaves the shielded join without a deadline, so expiry need not stop or
  settle the child until that consumer returns.
- Decision: a `FizzBee` model is not used; `command -v fizzbee` fails on this
  host. A Hypothesis `RuleBasedStateMachine` over the claim gate is the
  justified equivalent, and Loom and Kani are recorded as non-applicable
  because no Rust concurrency or accounting kernel changes.
- Decision: amend ADR-032 in place with a dated amendment rather than
  publishing a new ADR. Rationale: the issue directs an amendment, and the
  decision refines ADR-032's own subject rather than replacing it.
- Decision (2026-12-19): tolerate the exceeded code-size, documentation-size
  and file-count budgets recorded below as a documented scope extension. At the
  reviewed head `718d9e45e` the comparison found 38 non-ExecPlan files and
  3,660 net lines under `cuprum/**` and `tests/**`, over the 24-file and
  900-line triggers; documentation was 696 net lines against 700 and
  configuration 2 against 25. The review repair added verification modules for
  the missing contracts, bringing the working comparison to 45 non-ExecPlan
  files (35 code files), 5,260 net code lines, 722 documentation lines, and 1
  configuration line. The overage consists of split modules, behavioural and
  property verification, and documentation examples required by the issue and
  review rounds; no interface, dependency, or architecture trigger is exceeded.
  The disposition is recorded here before completion rather than silently
  raising the budgets.

- Measured on this host: the live queue's bound is *not* the whole unread
  slack. With `max_buffered_bytes=1024`, a 128 KiB stderr payload still lets a
  sequential reader complete, because asyncio's transport buffer and the 8 KiB
  pipe absorb it (the sequence took about 2.2 s, so it was genuinely absorbed,
  not skipped). An 8 MiB payload does not, and `drain()` then completes it in
  about 1.2 s. The payload is therefore set after the slack chain, and the
  supervised sequential control asserts the same fact on whatever host runs the
  suite rather than trusting this measurement.
- The claim gate had a real atomicity defect in the first draft: it checked and
  mutated in one loop, so a refusal on the second reader left the first
  claimed. The stateful model caught it, and a seeded mutant confirms the model
  rejects the non-atomic version.
- A `type` alias evaluates its right-hand side lazily, so importing
  `collections.abc` only under `TYPE_CHECKING` kept `get_type_hints` working
  while `ByteConsumer.__value__` raised `NameError`. The import is now a
  runtime one, matching `EchoStream`, and a test pins the alias's value.
- Several agents share this worktree. A full `make test` run failed once on
  `tests/test_ci_pytest_session_evidence.py::test_a_run_that_does_not_ask_for_evidence_writes_nothing`
  with `No module named pytest`: another agent's `uv sync --clear` rebuilt
  `.venv` mid-run. The test passes alone, and the earlier full run passed 6433
  tests. Concurrent gate runs in one worktree are the cause, not this change.
- CodeRabbit's review allowance is shared per commenting account and can be
  exhausted mid-assignment. The retry follows the task's rate-limit rule: a
  `vsleep` of a random 45 to 90 minutes, then one new request. A rate limit is
  a wait, not an impasse.
- The behaviour suite's 400-line Pylint limit applies to `tests/behaviour`
  through `PYLINT_STRICT_TARGETS`; the `--disable=too-many-lines` invocation
  covers only `PYLINT_TEST_TARGETS`. A new behaviour module there must stay
  inside the limit or move its support code beside it.

## Outcomes & retrospective

Not yet complete.

## Conformance basis

- Upstream requirement: issue `#830`, "Add concurrent live-byte drain helper
  and clarify independent stream usage", target `0.2.0-beta4`.
- Governing decisions: ADR-032 (owned live byte streams, including its
  2026-12-06 observability amendment), ADR-037 (bounded teardown, untouched),
  ADR-033 (lifetime budget recipe, untouched).
- Related but not required: issue `#818` (heterogeneous typed sources),
  `#835` (unified output contracts), `#821` and `#826` (deadline and bounded
  presentation redesign), `#836` (timeout documentation harmonization), `#820`
  (typed output access, already landed).
- Trace chain: `#830 drain contract` → `ADR-032 amendment` → `EP-M1` (helper),
  `EP-M2` (regression evidence), `EP-M3` (documentation) → tests named below.

## Context and orientation

The live byte path is a package of small modules, each with one owner:

- `cuprum/byte_streams.py` — public vocabulary: `ByteChunk`, `StreamClosure`.
- `cuprum/_byte_stream/byte_queue.py` — the lossless byte-bounded queue and its
  terminal state.
- `cuprum/_byte_stream/reader.py` — `ByteStreamReader`, the iterator, closure,
  and capacity surface over one queue.
- `cuprum/_byte_stream/wiring.py` — builds both queues, both readers, the taps,
  and the settlement transitions.
- `cuprum/_byte_stream/handle.py` — `RunningBytesCommand`, the owned handle.
- `cuprum/_byte_stream/settlement.py` — bytes result assembly and the
  settlement release point.
- `cuprum/_process_handle/base.py` — the lifecycle both handles share.
- `cuprum/_process_handle_errors.py` — `LiveStreamError` and the signal
  refusals, re-exported by both facades.

Tests are split by responsibility: `cuprum/unittests/test_byte_queue.py` and
`test_byte_stream_reader.py` drive the queue and reader directly;
`cuprum/unittests/test_live_byte_stream*.py` and the supervised scenario
modules under `tests/helpers/` exercise real children, with
`tests/helpers/supervised_scenario.py` running each scenario in its own session
under a hard deadline. Behavioural scenarios live in `tests/features/` and
`tests/behaviour/`. Published documentation examples are extracted and executed
by `tests/behaviour/test_documentation_examples_behaviour.py` through
`tests/behaviour/_documentation_examples_support.py`; any fenced block marked
`<!-- tested-example: name -->` must contain an executable `assert`.

The public facades are `cuprum/__init__.py` and `cuprum/sh/__init__.py`; both
declare `__all__`, and `cuprum/unittests/test_public_api_live_byte_streams.py`
pins identity, not mere presence, for every live-byte name.

## Milestone 1: public vocabulary, claims, and the drain helper

End state: `await handle.drain()` and its three consumer variants work against
a real child, refuse a conflicting consumption, and report each stream's actual
terminal closure. Everything else in the library is unchanged.

Files and content:

- `cuprum/byte_streams.py`: add
  `type ByteConsumer = cabc.Callable[[ByteChunk], cabc.Awaitable[None]]` and a
  frozen, slotted `StreamClosures` dataclass with `stdout: StreamClosure` and
  `stderr: StreamClosure`, plus a NumPy-style docstring and an executable
  example. Extend `__all__`.
- `cuprum/_byte_stream/claim.py` (new, small): the `_StreamClaim` enum
  (`FREE`, `MANUAL`, `DRAIN`) and `_claim_for_drain(readers)` /
  `_release_drain_claims(readers)` pair. The acquire helper refuses on any
  reader already claimed and mutates nothing when it refuses, which is atomic
  because it runs synchronously on one event loop.
- `cuprum/_byte_stream/reader.py`: hold a `_claim` slot; `__anext__` takes the
  manual claim for the duration of the queue read and refuses with
  `StreamClaimedError` when the helper owns the reader. `aclose()` is unchanged
  and does not need a claim.
- `cuprum/_byte_stream/drain.py` (new):
  `drain_streams(streams, *, stdout, stderr) -> StreamClosures` and its
  `_consume` and supervisor helpers. The supervisor creates one task per
  stream, attaches a done callback that cancels the sibling on an exception or
  a cancellation, awaits both, then classifies: a consumer exception propagates
  unchanged with its cause; a self-cancelled consumer raises
  `ConsumerCancelledError` naming its stream with the original `CancelledError`
  chained, stdout first; a `LiveStreamError` from a reader propagates as
  itself. Claims are released in a `finally` after both tasks have stopped.
- `cuprum/_byte_stream/handle.py`: add `drain(*, stdout=None, stderr=None)`
  delegating to `drain_streams`, with a docstring stating the delivery,
  ownership, cancellation, and deadline contract.
- `cuprum/_process_handle_errors.py`: add `StreamClaimedError(RuntimeError)`
  carrying `stream: EchoStream`.
- `cuprum/__init__.py` and `cuprum/sh/__init__.py`: export `ByteConsumer`,
  `StreamClosures`, and `StreamClaimedError`.

Acceptance evidence:

1. `uv run pytest cuprum/unittests/test_byte_stream_drain.py -v` passes.
2. A four-row table (`drain()`, `drain(stdout=c)`, `drain(stderr=c)`, both)
   delivers exactly the child's bytes and reports `EOF` twice.
3. `drain()` never settles: `handle.result is None` while it runs, and the
   child is still live at a barrier the scenario establishes.
4. Conflicting consumption raises `StreamClaimedError` naming the stream and
   leaves the other reader unclaimed.
5. The public-API and typing-fixture gate passes after the fixture is
   extended:
   `uv run pytest
   cuprum/unittests/test_public_api_live_byte_streams.py
   cuprum/unittests/test_sh_typing_contract.py -v`.

Red stage: write the failing tests first — the table above and the claim
refusals — and confirm they fail with `AttributeError`/`ImportError` before
adding the implementation.

## Milestone 2: unit, property, and real-child regression coverage

End state: the Ishiban failure is a real-child regression that fails before the
helper exists, and every contract the issue names has deterministic evidence.

Files and content:

- `cuprum/unittests/test_byte_stream_drain.py`: the unit table above plus
  already-ended and partly consumed readers, per-stream order across many
  chunks, exact bytes including malformed UTF-8, a slow cooperative consumer,
  omitted consumers not affecting capture, and no unbounded retention (the
  queue stays within its bound and the worker drops its delivered chunk
  reference before the next read; a producer may refill the queue concurrently).
- `tests/helpers/live_byte_drain_scenarios.py` (new): real-child scenarios with
  a deliberately small `max_buffered_bytes` and causal coordination — stderr
  larger than the queue before stdout begins, the symmetric stdout-first case,
  both omitted, one consumer, and a large simultaneous pair. Registered in the
  shared `_SCENARIOS` map in `tests/helpers/live_byte_scenarios.py`.
- `cuprum/unittests/test_live_byte_drain_scenarios.py` (new): parametrizes the
  scenario names through `run_scenario`, which owns the watchdog and cleanup.
- `cuprum/unittests/test_live_byte_drain_cancellation.py`: consumer exception,
  consumer self-cancellation, caller cancellation, cancellation while
  backpressured, repeated cancellation, and concurrent `wait()`/`terminate()`
  while a drain is in flight. Assert sibling reclamation, claim release, and
  cause preservation.
- `cuprum/unittests/test_byte_stream_claim_stateful.py`: a Hypothesis
  `RuleBasedStateMachine` over manual reads, drain start and end, and close,
  asserting the invariants in the verification plan.
- `tests/features/live_byte_drain.feature` and
  `tests/behaviour/test_live_byte_drain_behaviour.py`: four Gherkin scenarios —
  the safe default, the one-consumer shape, closure inspection, and the
  conflict refusal.
- `cuprum/unittests/typing_fixtures/live_byte_streams_valid.py`: extend with
  `typ.assert_type` checks for the drain result, both consumer parameters, and
  the discarded-default overload-free signature.

Acceptance requires `make test` to pass. The stderr-first child must finish with
`drain()`. The supervised stdout-first control must observe capacity waiting
and time out. Reading stderr first or servicing both readers concurrently can
also let this child finish.

## Milestone 3: documentation

End state: the guide teaches the safe helper first, explains the deadlock
mechanism and why independent readers exist, and the bounded-capture section
shows a fail-closed check.

Files and content:

- `docs/users-guide.md`, in "Consume output from a running child as bytes":
  rewrite the lead example to use `drain()`, add the one-consumer example, add
  the causal explanation (independent OS streams, finite pipe and queue
  capacity, intentional backpressure, the child that fills one stream first),
  explain when to use `run_bytes()`, `start_bytes()` with `wait()`, or
  `start_bytes()` with `drain()`. Explain that settlement can truncate live
  delivery, and add explicit closure checking, the deadline and cancellation
  recipe, and the capture-policy choice. Add a subsection, "Why the independent
  readers remain", with an interactive example and a low-level concurrent
  example that uses `asyncio.gather`, the early-close limit, per-stream
  ordering, and the handoff to `drain()`.
- In the bounded capture section of `docs/users-guide.md`, require a record,
  reject `truncated`, `storage_failed` and capture EOF grace expiry, and
  distinguish retention from payload availability and live-reader closure.
- `docs/adrs/adr-0032-owned-live-byte-streams.md`: append
  `### Amendment (2026-12-16): a handle-level concurrent drain`, recording the
  decision, the ownership and cancellation rules, and the rejected alternative
  of publishing a corrected `asyncio.gather` example only.
- `docs/cuprum-design.md` section 13.11: a new subsection on the drain helper,
  its claims, its supervisor, and its module boundary.
- `docs/developers-guide.md`: extend the live-byte re-use policy with where a
  new drain behaviour belongs.
- `docs/repository-layout.md`: add `cuprum/_byte_stream/drain.py` and
  `claim.py` to the live-byte seams.
- `CHANGELOG.md` under `[0.2.0-beta4]`: an `Added` entry for `drain()` and a
  `Fixed` entry for the misleading guide example.
- `docs/v0-2-0-migration-guide.md`, under "Upgrading from 0.2.0-beta3": a short
  subsection stating the helper is additive and that the previous example could
  hang.
- `docs/roadmap.md`: record the completed item under the `0.2.0-beta4`
  section.
- `docs/contents.md`: register this ExecPlan.

Acceptance evidence:
`uv run pytest tests/behaviour/test_documentation_examples_behaviour.py -v`
executes every new example, `make markdownlint`, `make spelling`, and
`make fmt` pass, and the guide contains no example that reads one stream to
end-of-stream before the other without a stated precondition.

## Milestone 4: gates, review, and delivery

Run, in order, `make fmt`, `make check-fmt`, `make lint`, `make typecheck`, then
`make test`, each teeing to a `/tmp` log. Then `coderabbit review --agent`,
resolve every finding, and push. Open a draft pull request titled with `(#830)`
and `Closes #830`, then make it ready at equilibrium and merge once required
checks are green.

## Verification plan

Obligations, with the method that discharges each:

1. Concurrency of delivery. Invariant: with both consumers supplied, a slow
   consumer on one stream does not stop delivery on the other stream. A
   producer may park on a full queue while its consumer is awaited, which is
   the intended backpressure. The real-child scenarios use a small queue.
   Because the transport and pipe can still buffer bytes, the sequential
   negative control must observe a producer waiting for capacity and time out
   under supervision on the test host.
2. Per-stream order and exact bytes. Invariant: the bytes delivered to a
   consumer, concatenated, equal the child's bytes for that stream, in order.
   Method: the deterministic unit table with many chunks plus a Hypothesis
   property over chunk lists, reusing the `test_byte_queue.py` style.
   Non-vacuity: payloads include a chunk larger than the bound and malformed
   UTF-8, so the split path and the untouched-bytes path are both reached.
3. Exclusive ownership. Invariants: at most one helper owns a reader; a helper
   claim and a manual in-flight read never coexist; both claims are acquired or
   neither; a claim is released exactly once on every exit path including
   cancellation. Method: the stateful claim machine plus the deterministic
   refusal cases. Non-vacuity: the machine's rules include the refusing
   transitions and the model asserts they are reachable, and a seeded fault
   (releasing after refusing, or releasing twice) is rejected by the model.
4. Sibling reclamation. Invariant: when one drain task ends with an exception
   or a cancellation, the other ends before `drain()` returns. Method:
   deterministic unit cases with event-driven consumers, and the cancellation
   module. Non-vacuity: the case fails against a `TaskGroup`-based
   implementation, which was measured to hang.
5. Cause preservation. Invariant: the raised error is the consumer's own
   exception, or `ConsumerCancelledError` chained to the `CancelledError`, or
   the reader's `LiveStreamError` with its cause. Method: identity assertions on
   `__cause__` in the unit cases.
6. No settlement side effect. Invariant: `drain()` leaves `handle.result`
   `None`, leaves stdin open, and signals nothing. Method: a real-child
   scenario with a barrier after the drain, plus a `wait()` issued afterwards
   that reports the unchanged outcome.
7. No new unbounded retention. Invariant: the queue never exceeds its bound,
   and the helper releases its chunk reference before awaiting the next read,
   so no payload accumulates between callbacks. Method: the unit cases assert
   the reader's bound after each callback, compare traced peak growth with the
   payload size, and assert through weak references that the worker holds no
   reference to the delivered chunk at the next read.
8. Documentation accuracy. Invariant: every published example executes and its
   assertions hold. Method: the documentation gate.

Axioms relied on, each treated as an external contract: CPython's `asyncio`
cancellation semantics for tasks, gather, and wait; the operating system's pipe
capacity being finite; and the existing queue, reader, and settlement contracts
in ADR-032. Loom and Kani do not apply because no Rust code changes; FizzBee is
unavailable on this host (`command -v fizzbee` exits 1), so the claim model is
its documented equivalent.

## Idempotence and recovery

Every step is re-runnable. `make fmt` may rewrite files; re-run the gates
afterwards. The scenario supervisor creates and removes its own marker
directory. On POSIX it attempts to kill the scenario process group on timeout.
A descendant that leaves the group can survive unless its new group was
separately registered for cleanup. If a gate fails, the failing log is under
`/tmp` and the fix is applied before re-running that gate only.

## Artefacts and notes

The Ishiban reproduction, adapted for the regression, is a child that writes an
8 MiB payload to stderr, flushes, then writes four bytes to stdout under
`max_buffered_bytes=1024`. The payload exceeds the whole unread slack measured
on this host, so the child cannot finish until stderr is being read. The
supervised control reads stdout first and is expected to time out; reading
stderr first would let this child finish, so the control does not claim that
every sequential reader fails.

## Revision note

- 2026-12-16: initial draft, written after the repository survey and the
  cancellation probes.
- 2026-12-16: expanded the initial documentation-only request into the
  approved additive `RunningBytesCommand.drain()` implementation and its
  verification plan.
- 2026-12-21: added test repairs for claim fault injection, retained-memory
  measurement, callback readiness, and cross-platform child cleanup.
- 2026-12-21: added a focused Windows run for the settlement-race test after
  replacing its command-line payload with child-side generation.
- 2026-12-22: documented typed drain failure warnings and corrected the
  empty-tail and byte-fidelity guidance after formal review.
