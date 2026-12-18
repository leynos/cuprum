# Debugging plan: cancellation suite wedge depends on execution order

## Observed failure

`cuprum/unittests/test_pipeline_streams_cancellation.py` passed when run alone
and failed whenever another module ran first in the same pytest process. The
symptom was reported as the pump worker never starting:

```text
AssertionError: the pump worker did not start within the deadline, so
cancellation would not be mid-transfer
```

A second, earlier symptom appeared in the same pairing: the hop reached the
real loader and failed with

```text
TypeError: the installed Rust extension has no pipeline pump entry point
```

The worker-start symptom survived three prior repairs — isolating the pump
runtime per test, adding the pipeline entry point to the module's local fake,
and probing capability after descriptor extraction — so the earlier diagnosis
was incomplete. Most recent evidence: `/tmp/pysuite.out`.

## Current claim to be tested

Commit `609f0c47a` asserts this cause: `cuprum._pipeline_pump_entry` bound
`cuprum._streams_rs` at module import and reused that object, so a test that
substituted `sys.modules["cuprum._streams_rs"]` was ignored once the entry
module had been imported by any earlier test. The lookup now resolves the
module through the import system on each call (`_live_shim`), and the
cancellation suite's fake shim declares `_load_native`.

On the rebased tree the pairing `test_pipeline_streams_handoff_schedule.py` +
`test_pipeline_streams_cancellation.py` plus
`test_pipeline_streams_handoff_faults.py` passes (12 passed). That is
consistent with the claim but does not falsify the alternatives below, because
a passing run can have several causes.

The planning agent is **not** the execution agent. Falsification is delegated to
`alchemist`, which must run only the minimal experiment supplied here and
return `falsified`, `not-falsified`, or `inconclusive` with the exact log.

## Hypotheses, ordered by cost

### H1 — stale module binding in the entry module (the current claim)

**Specific mechanism.** `_pipeline_pump_entry` held a module-level reference to
`cuprum._streams_rs`. After any earlier test imported the entry module, a later
`monkeypatch.setitem(sys.modules, ...)` replaced the entry in `sys.modules` but
not the bound reference, so `load_pipeline_pump` read the real module, found no
`rust_pump_pipeline_stream`, and raised. The hop declined instead of submitting
a worker, so the worker-start event was never set.

**Prediction.** Reverting only `_live_shim` (binding the module at import
again) restores the failure for the same module pair, and the failure is the
`TypeError`, or a timeout that follows from it.

**Falsification test.** In a scratch copy of the worktree, apply the inverse of
`609f0c47a` to `cuprum/_pipeline_pump_entry.py` only (restore the module-level
`from cuprum import _streams_rs` binding and use it in both lookups). Run:

```bash
uv run pytest \
  cuprum/unittests/test_pipeline_streams_handoff_schedule.py \
  cuprum/unittests/test_pipeline_streams_cancellation.py \
  -q --timeout=90
```

**Expected negative result.** If the pair still passes with the stale binding
restored, H1 is falsified. If it fails, H1 survives (not-falsified).

**Tooling.** `git show 609f0c47a -- cuprum/_pipeline_pump_entry.py`, a scratch
worktree, and the single pytest invocation above. No production edits, no full
gates, no test edits.

**Confidence impact.** Decisive for the import-binding half. It does not
address whether the *ordering* dependency is truly gone or merely masked.

### H2 — retained worker blocked in an earlier test's wait

**Specific mechanism.** The native pump executor retains up to four idle worker
threads. A cancelled hop's worker keeps running until its double's `release`
event fires. If a worker returns to the idle pool while still inside that wait,
a later test's submission is handed to a thread that will not read its inbox
until the earlier wait ends, so the later worker-start event is never set
within the deadline.

**Prediction.** With the current code, running a module that leaves a blocked
worker *before* the cancellation module produces the 5-second/deadline timeout,
not the `TypeError`.

**Falsification test.** Run the cancellation module after a module known to
drive a blocked worker, with the current fix in place, and inspect whether the
failure is a timeout (H2 survives) or absent (H2 falsified):

```bash
uv run pytest \
  cuprum/unittests/test_pipeline_streams_handoff_faults.py \
  cuprum/unittests/test_pipeline_streams_cancellation.py \
  -q --timeout=90
```

Then repeat with `-p no:randomly` fixed ordering and confirm the same result.

**Expected negative result.** A pass in both orderings falsifies H2 for the
current tree. A timeout with a stale worker thread survives H2 and means the
per-test runtime isolation is load-bearing, not incidental.

**Tooling.** The two pytest invocations. Optionally `py-spy dump` on the hung
process is *not* permitted here (extra process, non-deterministic); rely on the
pytest failure text and timing only.

**Confidence impact.** If both H1 and H2 survive, they are not mutually
exclusive: H1 explains the `TypeError` path and H2 explains a residual timeout.
The plan must then name both in the repair.

### H3 — the deadline is too short for a loaded host, not a wedge

**Specific mechanism.** The worker is submitted to a real thread pool. Under a
busy host the thread may not be scheduled within the test's deadline even
though nothing is wedged. The reported "never starts" is then contention, not a
logic defect.

**Prediction.** With a substantially widened deadline the pairing passes and no
worker is left blocked.

**Falsification test.** Raise `_WORKER_DEADLINE_S` to a large value *in the
scratch copy only* and run the same pairing that previously failed.

**Expected negative result.** If the pairing still fails with a large deadline,
H3 is falsified and the cause is a genuine wedge. If it passes, H3 survives and
the earlier "it still wedges" observation was contention.

**Tooling.** Scratch-copy edit of one constant plus the single pytest
invocation. `build-limits-status` output recorded alongside, so host load is
attributable.

**Confidence impact.** This hypothesis exists because several earlier failures
were observed while the compile pool was saturated by other agents, so
contention is a live alternative.

## Success criteria

Stop when one hypothesis is `not-falsified` and the others are either falsified
or demonstrably non-exclusive. The repair must then be the smallest change that
makes the failing ordering pass **and** keeps the previously failing
`TypeError` path covered. A pass alone is not the criterion; the executed
experiment must distinguish the hypotheses.

## Boundaries

- Do not edit tracked files outside the scratch copy.
- Do not run `make lint`, `make test`, or any full gate.
- Do not widen deadlines in the real tree as a "fix" without H3 surviving.
- Report the exact command, log path, and verdict per hypothesis, then stop.

## Experiment results

Executed by `alchemist` at `e39043aa4` in detached scratch worktrees, using the
main worktree's `pytest` with `CUPRUM_REQUIRE_RUST_EXTENSION=` (empty). Host
load at the start: `capacity 4, held 4, healthy, caching through sccache`, max
compile wait 21.1 s.

### H1 — not-falsified, high confidence

Restoring the module-level binding reproduced the failure:
`4 failed, 1 passed in 240.96 s` (`/tmp/alchemist-h1-stale-binding.log`), with
four occurrences of
`TypeError: the installed Rust extension has no pipeline pump entry point` at
`_pipeline_pump_entry.py:68`, surfacing in the test as "the pump worker did not
start within the deadline". The missing submission, not a late worker, is the
mechanism.

Two controls widened the finding beyond the plan's framing:

- The cancellation module **alone** fails on that tree (`3 failed, 1 passed`,
  `/tmp/alchemist-h1-stale-binding-control-alone.log`) once two of its tests
  share a process. A cross-module pairing is not required to expose it.
- A single cancellation test passes on the same tree
  (`/tmp/alchemist-h1-singletest.log`), confirming the binding — not the code
  path — is the discriminator.

### H2 — inconclusive; precondition never met

Both specified runs passed (`11 passed` each, including a reverse-order run).
The verdict is not "falsified" because the chosen preceding module installs no
pump double and leaves no blocked worker, so it cannot create H2's
precondition. Settling H2 needs a purpose-built preceding module whose double
blocks on an event.

### H3 — disconfirmed as the cause

The specified pairing passes unmodified in ~0.5 s, so a wide deadline cannot
discriminate. The decisive variant — the failing H1 tree with
`_WORKER_DEADLINE_S = 600.0` — still fails, as a 90 s pytest timeout
(`/tmp/alchemist-h3-decisive-600s.log`). The timed-out thread is parked at
`_pipeline_native_pump_runtime.py:131` in `job = worker.inbox.get()`, idle
because no job was submitted: H1's signature, not contention.

### Consequence for the repair

Reading the shim live is necessary and sufficient for the observed failure, and
the regression coverage must run at least two cancellation tests in one
session, since that alone reproduces the stale-binding symptom.
