"""Check the public capture contract independently of presentation admission."""

from __future__ import annotations

import asyncio
import io

from pytest_bdd import given, parsers, scenario, then, when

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


@scenario(
    "../features/bounded_delivery.feature",
    "Presentation refusal leaves a complete result",
)
def test_independent_stream_capture() -> None:
    """Check capture at each route's own completion boundary."""


@when(
    parsers.parse("I consume a longer line through a {route}"), target_fixture="result"
)
def _capture_route(options: RunOutputOptions, route: str) -> CommandResult:
    """Read the final stage, exhaust iteration or await the owned handle."""
    build = python_builder()
    command = build("-c", "print('retained')")
    context = ExecutionContext(stdout_sink=io.StringIO())
    if route == "pipeline":
        pipeline = build("-c", "pass") | command
        return pipeline.run_sync(output=options, context=context).stages[-1]

    async def consume() -> CommandResult:
        """Keep each live object on the event loop where it started."""
        if route == "handle":
            handle = await command.start(output=options, context=context)
            return await handle.wait()
        async with command.lines(output=options, context=context) as stream:
            lines = [line.text async for line in stream]
        assert lines == ["retained"], "presentation refusal must not lose lines"
        assert stream.result is not None, "exhaustion must settle the result"
        return stream.result

    return asyncio.run(consume())
