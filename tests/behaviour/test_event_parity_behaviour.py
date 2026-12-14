"""Behavioural coverage of event parity through the public API.

The matrix and property tests reach the emission path through a private seam.
These scenarios go through the public API only — no injected clock and no
monkeypatching — and check the same semantics a caller can observe: the lines
each hook receives, the metadata on every line event, and the identity two hook
shapes share. They reuse ``workload`` for the child scripts and nothing else
from the harness, so the feature is an independent witness of the same
contract.
"""

from __future__ import annotations

import asyncio
import typing as typ
from collections import Counter

import pytest
from pytest_bdd import given, parsers, scenario, then, when

from cuprum import ScopeConfig, scoped, sh
from cuprum.sh import ExecutionContext, RunOutputOptions
from tests.helpers.catalogue import build_python_catalogue_env
from tests.helpers.event_parity import workload

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from cuprum.events import ExecEvent, ExecHook


@scenario(
    "../features/event_parity.feature",
    "A hook sees the same line events in every output mode",
)
def test_a_hook_sees_the_same_lines_in_every_mode() -> None:
    """Behavioural coverage for parity across hook kinds and output modes."""


@scenario(
    "../features/event_parity.feature",
    "A run that reads no output reports its lifecycle and no lines",
)
def test_a_silent_run_reports_lifecycle_and_no_lines() -> None:
    """Behavioural coverage for the silent mode."""


@scenario(
    "../features/event_parity.feature",
    "Synchronous and asynchronous hooks receive the same events",
)
def test_sync_and_async_hooks_receive_the_same_events() -> None:
    """Behavioural coverage for the two hook shapes sharing one event object."""


class _Retention(typ.TypedDict, total=False):
    """Per-scenario state carried between steps."""

    workdir: pathlib.Path
    hook: ExecHook
    events: list[ExecEvent]
    sync_events: list[ExecEvent]
    sync_hook: ExecHook
    async_events: list[ExecEvent]
    async_hook: ExecHook
    mode: str
    result: object


@pytest.fixture
def parity_state() -> _Retention:
    """Return an empty per-scenario state mapping."""
    return typ.cast("_Retention", {})


def _record_sync(events: list[ExecEvent]) -> ExecHook:
    """Return a synchronous hook retaining every event."""

    def hook(event: ExecEvent) -> None:
        """Retain the event synchronously."""
        events.append(event)

    return hook


def _record_async(events: list[ExecEvent]) -> ExecHook:
    """Return an asynchronous hook retaining every event."""

    async def hook(event: ExecEvent) -> None:
        """Retain the event from a coroutine."""
        await asyncio.sleep(0)
        events.append(event)

    return hook


@given(
    "a command that writes known lines to both streams from a known directory "
    "and environment",
)
def _a_command(parity_state: _Retention, tmp_path: pathlib.Path) -> None:
    """Build the command and remember the directory it runs in."""
    parity_state["workdir"] = tmp_path
    parity_state["mode"] = "command"


@given("a two stage pipeline that writes known lines to both streams")
def _a_pipeline(parity_state: _Retention, tmp_path: pathlib.Path) -> None:
    """Remember that the subject is a two-stage pipeline."""
    parity_state["workdir"] = tmp_path
    parity_state["mode"] = "pipeline"


@given(
    parsers.parse("an observe hook that is {hook} which retains every event"),
)
def _an_outline_hook(parity_state: _Retention, hook: str) -> None:
    """Register the outline's hook shape, synchronously or asynchronously."""
    events: list[ExecEvent] = []
    parity_state["events"] = events
    built = _record_async(events) if hook == "asynchronous" else _record_sync(events)
    parity_state["hook"] = built


@given("a synchronous observe hook that retains every event")
def _a_sync_hook(parity_state: _Retention) -> None:
    """Register a synchronous hook, as the single or the mixed subject."""
    events: list[ExecEvent] = []
    parity_state["sync_events"] = events
    hook = _record_sync(events)
    parity_state["sync_hook"] = hook
    parity_state["hook"] = hook


@given("an asynchronous observe hook that retains every event")
def _an_async_hook(parity_state: _Retention) -> None:
    """Register an asynchronous hook, as the single or the mixed subject."""
    events: list[ExecEvent] = []
    parity_state["async_events"] = events
    hook = _record_async(events)
    parity_state["async_hook"] = hook
    parity_state["hook"] = hook


def _output_for(mode: str) -> RunOutputOptions:
    """Translate a mode phrase into output options.

    Returns
    -------
    RunOutputOptions
        Capture, echo, and a caller callback, each on only when its phrase is
        present and not negated by the leading "no ..." of the silent mode.
    """
    if mode.startswith("no "):
        return RunOutputOptions(capture=False, echo=False, on_line=None)
    capture = "capture" in mode
    echo = "echo" in mode
    callback = "line callback" in mode
    return RunOutputOptions(
        capture=capture,
        echo=echo,
        on_line=(lambda _event: None) if callback else None,
    )


@when(parsers.parse("the command runs with {mode}"))
def _run_command(parity_state: _Retention, mode: str) -> None:
    """Run the command under the hook with the named mode."""
    env = build_python_catalogue_env()
    command = env.builder("-I", "-c", workload.command_script())
    context = ExecutionContext(
        cwd=parity_state["workdir"],
        env={workload.PARITY_VARIABLE: workload.PARITY_VALUE},
    )
    with (
        scoped(ScopeConfig(allowlist=env.catalogue.allowlist)),
        sh.observe(parity_state["hook"]),
    ):
        result = command.run_sync(output=_output_for(mode), context=context)
    parity_state["result"] = result


@when("the command runs with no capture, echo, or line callback")
def _run_silent(parity_state: _Retention) -> None:
    """Run the command with nothing consuming its streams."""
    _run_command(parity_state, "no capture, echo, or line callback")


@when("the pipeline runs with capture, echo, and line callback")
def _run_pipeline(parity_state: _Retention) -> None:
    """Run the two-stage pipeline under both hooks."""
    env = build_python_catalogue_env()
    first = env.builder("-I", "-c", workload.first_stage_script())
    second = env.builder("-I", "-c", workload.second_stage_script())
    context = ExecutionContext(
        cwd=parity_state["workdir"],
        env={workload.PARITY_VARIABLE: workload.PARITY_VALUE},
    )
    with (
        scoped(ScopeConfig(allowlist=env.catalogue.allowlist)),
        sh.observe(parity_state["sync_hook"]),
        sh.observe(parity_state["async_hook"]),
    ):
        (first | second).run_sync(
            output=RunOutputOptions(capture=True, echo=True, on_line=lambda _e: None),
            context=context,
        )


def _retained(parity_state: _Retention) -> list[ExecEvent]:
    """Return the event list the scenario's hook retained into.

    Returns
    -------
    list[ExecEvent]
        The outline's ``events`` list, or the synchronous or asynchronous
        list the literal hook steps registered.

    Raises
    ------
    AssertionError
        If no hook was registered for the scenario.
    """
    for key in ("events", "sync_events", "async_events"):
        if key in parity_state:
            # The key is drawn from a fixed tuple, so it is a valid key of
            # this scenario state; mypy cannot narrow it here.
            return parity_state[key]  # type: ignore[literal-required] - fixed key set
    msg = "no observe hook was registered"
    raise AssertionError(msg)


def _line_events(events: cabc.Sequence[ExecEvent]) -> list[ExecEvent]:
    """Return only the events that carry a line."""
    return [event for event in events if event.phase in {"stdout", "stderr"}]


@then("the hook retains each stream's lines in print order")
def _lines_in_order(parity_state: _Retention) -> None:
    """Each stream's lines match the workload's literal lines, in order."""
    events = _retained(parity_state)
    for stream in ("stdout", "stderr"):
        observed = [e.line for e in _line_events(events) if e.phase == stream]
        expected = list(workload.literal_lines("command", 0)[stream])
        assert observed == expected, (
            f"{stream}: expected {expected!r}, got {observed!r}"
        )


@then(
    "every line event names the command, its directory, its environment, and "
    "its process",
)
def _line_metadata(parity_state: _Retention) -> None:
    """Every line event carries the programme, cwd, env, and a pid."""
    events = _line_events(_retained(parity_state))
    assert events, "the hook must have retained at least one line event"
    workdir = parity_state["workdir"]
    for event in events:
        assert event.cwd == workdir, f"cwd must be the run's directory: {event.cwd}"
        assert event.env == {workload.PARITY_VARIABLE: workload.PARITY_VALUE}, (
            f"env must be the run's overlay: {event.env}"
        )
        assert isinstance(event.pid, int), (
            f"a line event must carry an integer pid: {event.pid!r}"
        )
        assert event.pid > 0, f"a line pid must be positive: {event.pid}"
        assert str(event.program), "a line event must name the programme"


@then("every line event carries a wall-clock timestamp in seconds since the epoch")
def _line_timestamp(parity_state: _Retention) -> None:
    """Every line event's timestamp is a float above 1e9."""
    events = _line_events(_retained(parity_state))
    assert events, "the hook must have retained at least one line event"
    for event in events:
        assert isinstance(event.timestamp, float), (
            f"timestamp must be a float: {event.timestamp!r}"
        )
        assert event.timestamp > 1e9, (
            f"timestamp must be epoch seconds, not monotonic: {event.timestamp}"
        )


@then("the hook retains no line events")
def _no_lines(parity_state: _Retention) -> None:
    """Assert a silent run retains no line event."""
    events = _retained(parity_state)
    assert not _line_events(events), (
        f"a silent run must emit no line events: {_line_events(events)!r}"
    )


@then("the hook retains one plan, start, exit, and settled event")
def _lifecycle(parity_state: _Retention) -> None:
    """Each lifecycle phase occurs exactly once."""
    events = _retained(parity_state)
    for phase in ("plan", "start", "exit", "settled"):
        count = sum(1 for event in events if event.phase == phase)
        assert count == 1, f"expected one {phase} event, got {count}"


@then("both hooks retain the same event objects for each stage and phase")
def _same_objects(parity_state: _Retention) -> None:
    """Assert both hooks received the same event objects, over a full population.

    Identity alone is vacuously true over two empty lists, so each hook's
    retained population is first required to be the phases the two-stage
    pipeline must produce. Only then does comparing identity say that one
    event object reached both hooks rather than that nothing reached either.
    """
    sync_events = parity_state["sync_events"]
    async_events = parity_state["async_events"]
    expected = _expected_phase_counts()
    for name, events in (("sync", sync_events), ("async", async_events)):
        counts = Counter(str(event.phase) for event in events)
        assert counts == expected, (
            f"the {name} hook must retain the pipeline's own phases before "
            f"identity means anything: expected {dict(expected)}, got {dict(counts)}"
        )
    assert len(sync_events) == len(async_events), (
        f"both hooks must retain the same count: {len(sync_events)} vs "
        f"{len(async_events)}"
    )
    for left, right in zip(sync_events, async_events, strict=True):
        assert left is right, (
            "both hooks must receive the same event object, "
            f"not two equal ones: {left.phase}"
        )


def _expected_phase_counts() -> Counter[str]:
    """Return the phase population a two-stage pipeline must emit.

    Each stage emits one ``plan``, ``start``, ``exit``, and ``settled``; its
    lines become ``stdout`` and ``stderr`` events. A pipeline's interior stdout
    is relayed and discarded, so it produces no line event.

    Returns
    -------
    Counter[str]
        The expected count of each phase across both stages.
    """
    counts: Counter[str] = Counter()
    for stage, stream in (
        (0, "stderr"),
        (1, "stdout"),
        (1, "stderr"),
    ):
        lines = workload.literal_lines("pipeline", stage)[stream]
        counts[stream] += len(lines)
    counts["plan"] += 2
    counts["start"] += 2
    counts["exit"] += 2
    counts["settled"] += 2
    return counts
