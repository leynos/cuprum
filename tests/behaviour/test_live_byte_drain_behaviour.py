"""Behavioural scenarios for the concurrent live-byte drain helper.

A ``Given`` step supplies the child; each ``When`` step chooses the drain
shape, so the same child can be read two ways without the steps guessing which
scenario they are inside. The stories and their observation record live in
:mod:`tests.behaviour._live_byte_drain_support`, which keeps this binding
module inside the module-length limit.
"""

from __future__ import annotations

import asyncio

from pytest_bdd import given, scenario, then, when

from cuprum import StreamClaimedError, StreamClosure
from tests.behaviour._live_byte_drain_stories import (
    closed_then_drained,
    competing_drains,
    drain_closed_outputs_while_held,
    drain_held_while_observing,
)
from tests.behaviour._live_byte_drain_support import (
    PAYLOAD,
    Child,
    Observation,
    child_both_short,
    child_held,
    child_held_closed_outputs,
    child_stderr_first,
    drain_both,
    drain_stdout_only,
)


@given(
    "a child that fills stderr before it writes stdout",
    target_fixture="child",
)
def given_stderr_first() -> Child:
    """Return the child that fills stderr first."""
    return child_stderr_first()


@given(
    "a child that writes one byte and then waits to be stopped",
    target_fixture="child",
)
def given_held() -> Child:
    """Return the child that stays live on its own stdin."""
    return child_held()


@given(
    "a child that writes to stdout and stderr and exits",
    target_fixture="child",
)
def given_both_short() -> Child:
    """Return the child that writes both streams and exits at once."""
    return child_both_short()


@given(
    "a child that closes both streams and keeps waiting for input",
    target_fixture="child",
)
def given_held_closed_outputs() -> Child:
    """Return the child whose streams end while stdin stays open."""
    return child_held_closed_outputs()


@when(
    "the caller drains both streams with one consumer each",
    target_fixture="observation",
)
def when_drain_both(child: Child) -> Observation:
    """Drain both streams with one consumer each."""
    return asyncio.run(drain_both(child))


@when(
    "the caller drains stdout with a consumer and omits stderr",
    target_fixture="observation",
)
def when_drain_stdout_only(child: Child) -> Observation:
    """Drain stdout with a consumer and omit stderr."""
    return asyncio.run(drain_stdout_only(child))


@when("the caller drains both streams", target_fixture="observation")
def when_drain_held(child: Child) -> Observation:
    """Drain a held child's streams, recording the state while it runs."""
    return asyncio.run(drain_held_while_observing(child))


@when(
    "the caller starts a drain and then attempts another",
    target_fixture="observation",
)
def when_competing_drains(child: Child) -> Observation:
    """Race a second drain against the first."""
    return asyncio.run(competing_drains(child))


@when(
    "the caller closes stdout and then drains both streams",
    target_fixture="observation",
)
def when_closed_then_drained(child: Child) -> Observation:
    """Close stdout, then drain both streams."""
    return asyncio.run(closed_then_drained(child))


@when(
    "the caller drains before releasing the child's input",
    target_fixture="observation",
)
def when_drain_closed_outputs(child: Child) -> Observation:
    """Drain the closed-output child while its stdin remains held."""
    return asyncio.run(drain_closed_outputs_while_held(child))


@then("both streams report EOF")
def then_both_report_eof(observation: Observation) -> None:
    """Assert both streams reached their own clean end."""
    assert observation.stdout_closure is StreamClosure.EOF, (
        f"stdout ended as {observation.stdout_closure!r}"
    )
    assert observation.stderr_closure is StreamClosure.EOF, (
        f"stderr ended as {observation.stderr_closure!r}"
    )


@then("each consumer received exactly its stream's bytes")
def then_bytes_match(observation: Observation) -> None:
    """Assert each consumer received exactly what its stream carried."""
    assert observation.out == b"done", f"stdout consumer received {observation.out!r}"
    assert observation.err == b"e" * PAYLOAD, (
        f"stderr consumer received {len(observation.err)} bytes, "
        "and they must be the child's own"
    )


@then("the settled byte result still carries both streams")
def then_capture_matches(observation: Observation) -> None:
    """Assert the capture is independent of the live consumers."""
    assert observation.result is not None, "the run must have settled"
    assert observation.result.stdout == b"done", "capture lost the stdout bytes"
    captured_err = observation.result.stderr
    assert captured_err is not None, "capture has no stderr payload"
    assert captured_err == b"e" * PAYLOAD, (
        f"capture kept {len(captured_err)} of {PAYLOAD} stderr bytes, "
        "and they must be the child's own"
    )


@then("the stderr consumer received nothing")
def then_omitted_consumer_is_empty(observation: Observation) -> None:
    """Assert an omitted consumer receives no chunk at all."""
    assert observation.err == b"", (
        f"an omitted consumer must receive nothing, got {len(observation.err)} bytes"
    )


@then("the stdout consumer received the child's four bytes")
def then_stdout_consumer_received_four(observation: Observation) -> None:
    """Assert the delivered stdout is the child's own four bytes."""
    assert observation.out == b"done", f"stdout consumer received {observation.out!r}"


@then("the run has not settled")
def then_not_settled(observation: Observation) -> None:
    """Assert a drain does not settle the run, during or after it."""
    assert not observation.settled_at_drain, (
        "a drain must not settle the run while it is still reading"
    )
    assert not observation.settled_after_drain, (
        "a drain must not settle the run even once both streams have ended"
    )


@then("the child is still running")
def then_child_running(observation: Observation) -> None:
    """Assert the drain was still in flight and the run had not settled."""
    assert observation.drain_was_pending, (
        "the drain must still have been running when the child was observed live"
    )
    assert not observation.settled_at_drain, (
        "the run must not have settled while the drain was still running"
    )


@then("the child is still running when the drain returns")
def then_child_running_after_drain(observation: Observation) -> None:
    """Assert the child was alive once the drain returned, before input release."""
    assert observation.running_after_drain, (
        "the child must still be running when drain() returns"
    )
    assert not observation.settled_after_drain, (
        "the run must remain unsettled while the child still waits for input"
    )


@then("the drain ends cleanly once the child is released")
def then_drain_ends_cleanly(observation: Observation) -> None:
    """Assert both streams ended cleanly after the held child was released."""
    assert observation.first_clean, (
        "both streams must reach a clean end once the child is released"
    )


@then("the second drain raises StreamClaimedError")
def then_second_drain_is_refused(observation: Observation) -> None:
    """Assert the competing drain is refused rather than silently sharing."""
    assert isinstance(observation.refusal, StreamClaimedError), (
        f"expected StreamClaimedError, got {observation.refusal!r}"
    )


@then("the first drain still reaches a clean end")
def then_first_drain_finishes(observation: Observation) -> None:
    """Assert the winning drain is unaffected by the refusal."""
    assert observation.first_clean, "the winning drain must reach a clean end"


@then("stdout reports READER_CLOSED")
def then_stdout_closed(observation: Observation) -> None:
    """Assert a reader closed before the drain keeps that closure."""
    assert observation.stdout_closure is StreamClosure.READER_CLOSED, (
        f"stdout ended as {observation.stdout_closure!r}"
    )


@then("stderr reports EOF")
def then_stderr_eof(observation: Observation) -> None:
    """Assert the still-live stream drains to its own clean end."""
    assert observation.stderr_closure is StreamClosure.EOF, (
        f"stderr ended as {observation.stderr_closure!r}"
    )
    assert observation.err == b"err", f"stderr received {observation.err!r}"


@then("the child exited successfully")
def then_child_exited_successfully(observation: Observation) -> None:
    """Assert the child settled successfully, not merely that the streams did."""
    assert observation.result is not None, "the run must have settled"
    assert observation.result.ok, f"the child exited {observation.result.exit_code}"


@scenario(
    "../features/live_byte_drain.feature",
    "The safe default drains both streams to their ends",
)
def test_safe_default_drains_both() -> None:
    """Declare and gate the two-consumer scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "A one-consumer drain still services the unwanted stream",
)
def test_one_consumer_drain() -> None:
    """Declare and gate the single-consumer scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "Draining leaves the child running",
)
def test_draining_leaves_the_child_running() -> None:
    """Declare and gate the no-settlement scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "A second drain is refused while one owns the readers",
)
def test_second_drain_is_refused() -> None:
    """Declare and gate the competing-drain scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "Draining reports a stream that was already closed",
)
def test_draining_reports_a_closed_stream() -> None:
    """Declare and gate the closed-stream scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "Draining returns while the child waits for input",
)
def test_draining_returns_while_child_waits() -> None:
    """Declare and gate the live-child-after-drain scenario."""
