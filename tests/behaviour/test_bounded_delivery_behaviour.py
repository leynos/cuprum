"""Check the public capture contract independently of presentation admission."""

from __future__ import annotations

import io

from pytest_bdd import given, scenario, then, when

from cuprum import RelayFallback
from cuprum.echo_events import EchoErrorCategory, EchoStream
from cuprum.sh import BoundedDelivery, CommandResult, ExecutionContext, RunOutputOptions
from tests.helpers.catalogue import python_builder


@scenario(
    "../features/bounded_delivery.feature",
    "A command produces more than the presentation queue can hold",
)
def test_independent_capture() -> None:
    """Show that dropping echoed bytes does not truncate capture."""


@given("a command with a one-byte presentation queue", target_fixture="options")
def _options() -> RunOutputOptions:
    """Select a finite delivery queue independently of capture."""
    return RunOutputOptions(
        capture=True, echo_stdout=True, delivery=BoundedDelivery(max_queued_bytes=1)
    )


@when("I capture and echo a longer line", target_fixture="result")
def _capture(options: RunOutputOptions) -> CommandResult:
    """Run a real child with a single write exceeding the queue capacity."""
    command = python_builder()("-c", "print('retained')")
    return command.run_sync(
        output=options, context=ExecutionContext(stdout_sink=io.StringIO())
    )


@then("capture retains the whole line and the result reports presentation loss")
def _check_capture(result: CommandResult) -> None:
    """Check capture and coalesced presentation diagnostics together."""
    assert result.stdout == "retained\n", "the captured line must be complete"
    assert result.relay_fallbacks == (
        RelayFallback(
            stream=EchoStream.STDOUT, error_category=EchoErrorCategory.DROPPED
        ),
    ), "the refusal must produce one categorical stdout diagnostic"
