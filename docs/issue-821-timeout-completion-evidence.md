# Timeout-completion evidence for #821

This document records raw measurements taken while correcting the
one-execution-deadline accounting described in
[#821](https://github.com/leynos/cuprum/issues/821). It is evidence, not a
specification, and it deliberately does **not** claim a hard return deadline.
The last section states what remains unexplained.

## Environment

All samples were taken in this worktree on the host below, while other work was
running: the 15-minute load average was above 100 on 24 cores, so absolute
numbers are inflated by contention and only within-run phase ratios are stable.

| Property       | Value                                                   |
| -------------- | ------------------------------------------------------- |
| Cuprum         | 0.2.0b3 (this branch)                                   |
| Python         | 3.15.2, free-threaded build (`_is_gil_enabled()` false) |
| Platform       | Linux 6.12.0-211.62.1.el10_2.x86_64                     |
| Stream backend | `python`                                                |
| Timeout        | 1.0 s                                                   |
| Capture, echo  | `capture=True`, `echo=False`                            |

The tool that produced the samples is `scripts/bench_timeout_completion.py`,
run as `uv run --group dev python scripts/bench_timeout_completion.py ...`.
Each run's whole `run_sync()` duration is measured around the call; the phase
stamps come from a hook registered with the public `sh.observe()` API, whose
`ExecEvent.timestamp` is wall-clock. Subtracting those within one run places
the phases on one timeline. The current tool also records the opening interval
from the call start to the child's `start` event (`call_to_start_s`), and gives
a run that did not time out a single `start`-to-`exit` interval
(`start_to_exit_s`) where a timed-out run has the split deadline pair, so a
fresh run's applicable intervals partition `whole_call_s` in both cases; the
records below predate those fields and carry the opening cost inside their
`whole_call_s`-minus-sum residual.

## The accounting defect, measured directly

A probe built a real `_SubprocessExecution` with `timeout=1.0` and a
`started_at` set a chosen distance in the past, then called
`_wait_for_exit_code_within_timeout` against a child that sleeps for 5 s.

Before the correction:

```plaintext
elapsed=0.0 remaining=+0.99 exit_wait=1.012s expected_if_one_budget=0.993s
elapsed=0.9 remaining=+0.06 exit_wait=1.010s expected_if_one_budget=0.065s
```

The second row is the defect: the remainder function had 0.06 s left, and the
exit wait spent a fresh 1.010 s anyway. After the correction:

```plaintext
elapsed=0.0 remaining=+1.00 exit_wait=1.003s expected_if_one_budget=0.999s
elapsed=0.9 remaining=+0.10 exit_wait=0.102s expected_if_one_budget=0.099s
```

The control row is unchanged, which is what shows the probe located the reset
rather than a general slowness.

## Phase-resolved completion, SIGTERM-immune child

A child that ignores `SIGTERM` and sleeps for 30 s, so the escalation to
`SIGKILL` must fire. Five repetitions per policy; the summary is the mean over
five, and the individual records follow.

`inherit` (default process-group policy):

```plaintext
whole_call_s           n=5 mean=1.619 min=1.539 max=1.767
budget_to_timeout_s    n=5 mean=1.529 min=1.329 max=1.724
timeout_to_exit_s      n=5 mean=0.002 min=0.000 max=0.005
exit_to_settled_s      n=5 mean=0.001 min=0.000 max=0.004
settled_to_return_s    n=5 mean=0.031 min=0.021 max=0.044
```

`owned` (`ProcessGroupPolicy.OWN_GROUP`):

```plaintext
whole_call_s           n=5 mean=1.549 min=1.131 max=1.765
budget_to_timeout_s    n=5 mean=1.458 min=1.091 max=1.713
timeout_to_exit_s      n=5 mean=0.010 min=0.000 max=0.048
exit_to_settled_s      n=5 mean=0.000 min=0.000 max=0.000
settled_to_return_s    n=5 mean=0.039 min=0.004 max=0.117
```

Individual `inherit` records, showing how little varies once the escalation is
done:

```plaintext
whole=1.554 budget_to_timeout=1.329 ->exit=0.001 ->settled=0.002 ->return=0.032
whole=1.580 budget_to_timeout=1.529 ->exit=0.005 ->settled=0.000 ->return=0.038
whole=1.539 budget_to_timeout=1.498 ->exit=0.000 ->settled=0.000 ->return=0.021
whole=1.655 budget_to_timeout=1.564 ->exit=0.005 ->settled=0.004 ->return=0.044
whole=1.767 budget_to_timeout=1.724 ->exit=0.000 ->settled=0.000 ->return=0.021
```

## What the numbers say

Read the sum, not the whole-call figure alone. The phases account for the whole
call once the *opening* interval is included. The individual records below were
produced by an earlier revision of the tool that did not record the interval
from the wall-clock call start to the child's `start` event; that interval —
the spawn and announcement — is the 0.15–0.19 s that separates the
`whole_call_s` column from the sum of the listed intervals. The current tool
records it as `call_to_start_s`, so a fresh run's intervals partition
`whole_call_s` with no residual. There is no hidden 0.4 s penalty either way;
the gap was an unrecorded phase, not a mystery.

The dominant term is `budget_to_timeout`, about 1.5 s for a 1.0 s timeout. That
is not the accounting defect — the budget reset was fixed and measured above —
and it is **not** a fresh full timeout being granted. It is the escalation
allowance plus the deliver-before-exit window: the run spends `cancel_grace`
(0.5 s default) waiting for the child to take `SIGTERM`, then compels it with
`SIGKILL`, and only then emits the `timeout` event. The gap between the nominal
deadline and the `timeout` phase is exactly that work, which is why a child
that ignores the signal shows ~1.5 s and a cooperative one does not.

Everything after the child is gone is small and bounded. `timeout_to_exit`,
`exit_to_settled` and `settled_to_return` are each in the tens of milliseconds
at most, so the post-exit draining, group settlement and loop shutdown are not
where a caller's time goes. A correction aimed at those segments would be
optimizing the noise.

## Remaining, unexplained delay

The excess over the configured timeout for an `immune` child is, to within the
noise of a loaded host, the escalation allowance. This evidence does **not**
establish that 1.5 s is a bound any caller can rely on, and it cannot: a
cooperative child returns near the deadline, an `immune` one near the deadline
plus grace, and the actual figure moves with child start-up, scheduler lag and
how long the kernel takes to reap. Reporting the maximum of five samples as a
guarantee would be the mistake the issue warns against.

A smaller residual is real and named: the `timeout` event is emitted after the
child has been terminated rather than at the instant expiry was first handled.
The stamp therefore includes the teardown, and no single event locates the
first-handled instant. Splitting that would need a new event, which is a public
surfaces change belonging with the presentation work in
[#826](https://github.com/leynos/cuprum/issues/826) rather than here.

## Reproduction

```shell
uv run --group dev python scripts/bench_timeout_completion.py --help
uv run --group dev python scripts/bench_timeout_completion.py \
    --timeout 1.0 --repetitions 5 --scenario immune --group inherit \
    --output /tmp/after-immune.json
```

The JSON record carries the environment, the settings, and every raw sample, so
a reader can recompute the summary rather than trust it. For a comparison
across implementations, run the reference workload (a coarse `subprocess.run`
with the same timeout and child) interleaved with the Cuprum runs; an
immediate-kill reference is a different workload, and explaining that
difference is part of the comparison rather than a footnote to it.
