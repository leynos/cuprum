# Pytest layout fidelity evidence (issue 607)

Status: evidence record, 14 December 2026. The decision itself is recorded in
[ADR-0030](adrs/adr-0030-pytest-session-layout-is-deferred.md); the method and
milestones are in the
[residual ExecPlan](execplans/issue-607-pytest-layout-evidence-and-decision.md).

This appendix records the fidelity comparison ADR-0030 names as pending: did
the adopted `pytest-xdist` layout collect, run, skip and xfail exactly the
nodes the serial layout did? It also records the two instrument defects that
made the comparison unrecordable before this change, so a later reader can tell
what was fixed from what was merely measured.

## Toolchain and baseline

- Implementation revision: `215b99bd1` (2026-12-14), plus this branch's
  evidence-instrument fix.
- Interpreter: CPython 3.15.2 (`pytest` 9.2.0, `pytest-xdist` 3.8.0).
- Execution host: a shared six-core Linux host. **No CPU affinity or cgroup
  limit was applied** to the measured runs, so they did not emulate the
  two-vCPU Ubicloud runner the Python lanes are billed for; the node-inventory
  comparisons do not depend on core count, but the timings would, which is why
  no timing saving is reported. The host was also shared with other work, at
  one point runnable-load averages of 100-180 on six cores, which the limits
  section addresses.
- `PYTEST_PURE_WORKERS` / `PYTEST_PURE_DIST`: `4` / `loadfile`, the shipped
  defaults.

## The instrument defects this change fixes

Both made the fidelity comparison report a difference the run never made.

### Controller duplication under xdist

Under `--dist loadfile` every worker collects the whole suite, and the
controller receives each worker's collection through
`pytest_xdist_node_collection_finished`. The plugin appended that report to one
list per worker, so a controller record held every node once per worker. Two
modules with 20 distinct nodes produced a record with 40 `collected` entries:

```json
{"collected_len": 40, "distinct": 20, "duplicated": 20}
```

Each worker also wrote its own record, because `pytest_configure` fires in
every process. One invocation produced four records for a two-module suite. The
record now retains one worker's collection with its multiplicity, and only the
controller writes.

### Nested-invocation pollution

A pytest process started inside a running test inherits
`CUPRUM_PYTEST_EVIDENCE_DIR`. The recipe contract
`test_a_failing_driver_reaches_make_with_a_nonzero_status` runs `make`, whose
`test-selection` prerequisite runs
`pytest tests/test_ci_test_selection_contract.py`; that child wrote a second
record with 111 nodes into the parent lane. A run that finds
`PYTEST_CURRENT_TEST` already set is now not recorded.

## Fidelity results

Each row compares one serial run against one `-n 4 --dist loadfile` run of the
same selection, on the same tree, through
`scripts/pytest_layout_evidence_cli.py fidelity`. `identical` is true only when
the collected multisets, outcomes, skip reasons and xfail reasons all agree.

| Batch                        | Serial nodes | xdist nodes | Only serial | Only xdist | Outcomes agree | identical  |
| ---------------------------- | ------------ | ----------- | ----------- | ---------- | -------------- | ---------- |
| `tests/test_ci_*.py`         | 1120         | 1120        | 0           | 0          | yes            | **true**   |
| `tests/behaviour/*`          | 353          | 353         | 0           | 0          | yes            | **true**   |
| `cuprum/unittests/test_*.py` | 5986         | 5986        | 0           | 0          | collect-only   | local only |

The `tests/test_ci_*` and `tests/behaviour` rows are full runs: every collected
node has a recorded outcome, and the outcome, skip and xfail maps are equal, so
they establish serial-versus-worker fidelity.

The unit batch row is **not** evidence of worker-collection fidelity. It is a
`--collect-only` comparison, and `--collect-only` does not start xdist's
distributed session: measured on `pytest-xdist` 3.8.0,
`-n 4 --dist loadfile --collect-only` produced one process and zero worker
collections, against four workers for the same selection without
`--collect-only`. Both unit inventories therefore came from local collection,
and their equality only shows the two local collections agree. Worker
collection fidelity for the unit batch is unresolved.

Read the machine summaries under `docs/evidence/pytest-layout-fidelity/`
carefully. A collect-only run records no outcomes, so its `identical` field is
`false` even when every node matches; the tool refuses to call a suite
identical when it cannot see results. Those summaries carry
`"outcome_comparison": "not made: collect-only run records no outcomes"` and a
`null` `outcome_maps_equal`, because two empty maps being equal is not
evidence. The `run-ci` and `run-beh` summaries are the full-run ones, and they
are `identical: true`.

### Unit batch outcomes are not recorded here

A full serial unit run was attempted three times and did not complete usefully.
The host this experiment ran on is shared with other agents; at the time of the
attempts the one-minute load average was between 45 and 70 on six cores, and
the serial unit session stalled near 18 per cent for tens of minutes. Two runs
were stopped by the shell's background time limit and one was stopped
deliberately once the load was seen to be the cause.

Reporting a unit outcome comparison from that host would be dishonest: the
serial side would be measured under severe contention and the xdist side under
a different, also-contended, load. The unit batch's *node inventory* is
load-independent and is recorded above. Its outcome comparison is left open and
belongs in CI, where the batch already runs; it is not claimed here.

This is the same host-starvation effect the native-pipeline test below
self-diagnoses, and it is why no wall-clock saving is reported anywhere in this
document.

## A difference investigated and explained

The first behaviour run differed: serial `351 passed, 2 skipped`, xdist
`350 passed, 3 skipped`. The extra skip was
`test_auto_backend_repeated_native_pipeline_hand_off`, whose reason was
`AUTO native pipeline hand-off stalled without observable progress` with
`verdict=HOST_STARVATION`.

This was investigated rather than dismissed, and it is **not** an xdist defect:

- Re-running that single node alone reproduced a skip at `-n 1` as well
  (`-n 4` and `-n 2` passed once each; serial runs produced skip, skip, then a
  failure across three attempts).
- The skip is a documented escape hatch: `_native_pipeline_hand_off` calls
  `pytest.skip()` when `_classify_stall` returns `HOST_STARVATION`, and
  `pytest.fail()` only for `HUNG_HANDOFF`. It fires when the host cannot
  schedule the child processes within the liveness bound, in either layout.
- A second full behaviour run in both layouts agreed exactly
  (`351 passed, 2 skipped`, `identical: true`).

So the first pair is a host-load artefact of running the experiment on a shared
machine, recorded here rather than averaged away. A comparison that pools it
would attribute a scheduler effect to the layout.

## Wiring the plugin at step level would double-count one module

`make test-python` depends on `test-selection`, which runs
`pytest tests/test_ci_test_selection_contract.py` as its own session. That
module is also matched by the `tests/test_ci_*.py` batch. Measured here:
`test-selection` collects 112 nodes, the CI batch collects 1120, and all 112 of
the former are inside the latter.

So a CI step that exports `CUPRUM_PYTEST_EVIDENCE_DIR` and then runs
`make test-python` writes two records whose node sets overlap, and a reader who
sums the directory would count those 112 nodes twice. The comparisons in this
document avoid it by running `pytest` directly with an explicit selection
rather than through `make`, and by treating one pytest invocation as one lane.
Anyone wiring the plugin into CI should either scope it to the batch invocation
or accept that the lane is "the make step", not "the default suite".

## Reproduction

```sh
# Serial and xdist collection of one batch, writing session evidence.
CUPRUM_PYTEST_EVIDENCE_DIR=/tmp/fid/serial \
  .venv/bin/python -m pytest -q -p no:randomly tests/test_ci_*.py
CUPRUM_PYTEST_EVIDENCE_DIR=/tmp/fid/xdist \
  .venv/bin/python -m pytest -q -p no:randomly -n 4 --dist loadfile tests/test_ci_*.py

# Compare the two lanes.
.venv/bin/python scripts/pytest_layout_evidence_cli.py fidelity \
  --control /tmp/fid/serial --candidate /tmp/fid/xdist \
  --python-version 3.15 --cache-state warm --output /tmp/fid/out
```

## Limits

- The host is shared with other agents, so per-run wall times are not
  comparable and are not reported here as a saving. **Node inventories** are
  load-independent: a collection does not depend on how busy the CPU is.
  **Outcomes are not**: the native-pipeline test skips itself as
  `HOST_STARVATION` under contention, as the investigated pair below shows. The
  full-run comparisons are therefore evidence that the two layouts agree on
  this host, not a claim that outcomes are invariant under load.
- The five matched warm pairs per interpreter that ADR-0030 requires for the
  *timing* decision are not produced here. The serial arm no longer runs in
  ordinary CI, so those pairs cannot be gathered from ordinary activity, and
  issue #607 forbids manufacturing paid runs. The timing decision therefore
  remains `inconclusive` on its own terms, independently of this fidelity
  evidence.
- The unit batch's outcome comparison was not completed. It still needs a run
  on the required CI interpreters, without pooling interpreters, and on a host
  that can run the batch serially in bounded time. Nothing here claims it.
