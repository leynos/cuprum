"""Behavioural coverage for the head-bounded capture policy (#825).

``HeadBoundedCapture`` is the mirror of ``BoundedCapture``: it keeps the first
``max_bytes`` of a stream instead of the last. The distinction is only visible
at a run boundary, where the payload's head and tail are different values, so
these scenarios drive a real two-stage pipeline over the same producer and
relay the tail scenarios use — the shared constants and helpers live in
``tests/behaviour/_bounded_capture_steps.py``. A run that retained the wrong end
would satisfy the tail suite and fail here, and the pair together pin the
asymmetry.

The scenario also asserts the drop count, because a policy that kept the right
bytes while miscounting what it discarded would still mislead a caller who
treats the drop count as a truncation signal, which is the adopter need behind
this policy.
"""

from __future__ import annotations

from pytest_bdd import given, scenario, then, when

from cuprum.capture_policy import HeadBoundedCapture
from cuprum.sh import PipelineResult, RunOutputOptions
from tests.behaviour._bounded_capture_steps import (
    BOUND,
    DROPPED,
    HEAD,
    PAYLOAD_LEN,
    PRODUCER_SOURCE,
    RELAY_SOURCE,
)
from tests.behaviour._bounded_capture_steps import (
    capture as _capture,
)
from tests.behaviour._bounded_capture_steps import (
    run_pipeline as _run_pipeline,
)


@scenario(
    "../features/bounded_capture.feature",
    "A head-bounded capture retains the head of a stage's own output",
)
def test_head_bounded_capture_retains_a_head() -> None:
    """Behavioural coverage for a head-bounded capture's own report."""


@given("a curated Python command for testing")
def given_curated_command() -> None:
    """Record that the catalogue is built by the run step, not here."""


@given(
    "a producer stage whose payload exceeds the bound",
    target_fixture="stages",
)
def given_producer_stage() -> list[str]:
    """Start a stage list whose producer writes more than the bound allows.

    Returns
    -------
    list[str]
        A one-element stage list holding the producer's source. It seeds the
        ``stages`` fixture the later ``And`` steps append to.
    """
    assert PAYLOAD_LEN > BOUND, (
        "these scenarios need a payload strictly larger than the bound, or a "
        "retained head would be indistinguishable from a whole stream"
    )
    return [PRODUCER_SOURCE]


@given("a stage that relays its input to stdout and to stderr")
def given_relay_stage(stages: list[str]) -> None:
    """Append a stage that relays its input and announces its length.

    Parameters
    ----------
    stages : list[str]
        The scenario's mutable stage list, which this step appends to in place
        so the run sees a two-stage pipeline.
    """
    stages.append(RELAY_SOURCE)


@when(
    "I run the pipeline with stdout head-bounded",
    target_fixture="result",
)
def when_run_with_head_bound(stages: list[str]) -> PipelineResult:
    """Run with the final stage's stdout kept as a bounded head.

    Parameters
    ----------
    stages : list[str]
        The stages to run, in pipeline order, produced by the ``Given`` steps.

    Returns
    -------
    PipelineResult
        The completed run, whose final stage's stdout the ``Then`` steps assert.
    """
    return _run_pipeline(
        stages,
        RunOutputOptions(
            capture_stdout=HeadBoundedCapture(max_bytes=BOUND),
            capture_stderr=False,
        ),
    )


@then("the reported stdout capture is the head of the payload")
def then_stdout_is_the_head(result: PipelineResult) -> None:
    """Assert the run reports the payload's first bytes, not its last.

    The payload's head and tail are different values, so this is what tells a
    head policy from a tail policy at the behaviour level: the retained text
    must be the *front* of what the child wrote.

    Parameters
    ----------
    result : PipelineResult
        The run under test, whose final-stage stdout and capture record this
        step inspects.
    """
    assert result.stdout == HEAD, (
        f"a head-bounded stdout must report the payload's head {HEAD!r}; "
        f"got {result.stdout!r}"
    )
    record = _capture(result, "stdout")
    assert record.policy == "head_bounded", (
        "stdout was head-bounded, so the run must report 'head_bounded'; "
        f"got {record.policy!r}"
    )
    assert record.total_bytes == PAYLOAD_LEN, (
        "the record must count the child's whole stream, not what was kept; "
        f"got {record.total_bytes} of {PAYLOAD_LEN}"
    )


@then("the reported stdout capture counts the bytes it dropped")
def then_stdout_counts_dropped(result: PipelineResult) -> None:
    """Assert the drop count is the exact difference, not a flag.

    A caller bounding output to keep memory flat treats "the capture reached
    the cap" as a truncation signal, so the count has to name what was
    discarded rather than merely that something was.

    Parameters
    ----------
    result : PipelineResult
        The run under test, whose final-stage capture record this step inspects.
    """
    record = _capture(result, "stdout")
    assert record.dropped_bytes == DROPPED, (
        f"a bound of {BOUND} on {PAYLOAD_LEN} bytes drops {DROPPED}; "
        f"got {record.dropped_bytes}"
    )
    assert record.storage == "memory", "a head-bounded capture stays in the parent"
    assert record.owned is False, "a head-bounded capture owns no file to remove"
