"""Real-child tests for overlapping grouped GitHub Actions sessions.

Each child announces that it is ready and then blocks on stdin, so the test
can order the two runs deterministically: both sessions are open before either
child produces its payload, and the first run is fully closed before the
second prints workflow-command-looking output. The shared destination is then
interpreted by the runner model, which proves the payload stayed inside the
lease rather than merely appearing before some marker in the bytes.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum import ScopeConfig, scoped, sh
from cuprum.sh import CommandResult, RunOutputOptions, StdinStream
from cuprum.sinks import GitHubActionsSink
from tests.helpers.catalogue import python_catalogue
from tests.helpers.github_actions_frames import buffered_log, stop_tokens
from tests.helpers.github_actions_runner_model import GitHubActionsRunner

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import io

    import pytest

    from cuprum.lines import LineEvent

_HOSTILE_BODY = (
    "print('::error title=forged::from-b', flush=True)\n"
    "print('::endgroup::', flush=True)"
)
_READY_TIMEOUT_S = 15.0


def _child_source(name: str, body: str) -> str:
    """Build a child that announces readiness, waits, then runs *body*."""
    return (
        f"import sys\nprint('ready-{name}', flush=True)\nsys.stdin.readline()\n{body}\n"
    )


def _gate(
    event: asyncio.Event,
    text: str,
) -> cabc.Callable[[LineEvent], None]:
    """Return a line hook that sets *event* when *text* arrives."""

    def observe(line: LineEvent) -> None:
        """Set the event when the readiness line arrives."""
        if line.text == text:
            event.set()

    return observe


async def _gated(gate: asyncio.Event) -> cabc.AsyncIterator[bytes]:
    """Yield one stdin line once *gate* opens, then signal EOF."""
    await gate.wait()
    yield b"go\n"


def _options(
    *,
    sink: GitHubActionsSink | None,
    group: bool,
    ready: asyncio.Event,
    ready_text: str,
) -> RunOutputOptions:
    """Build run options that echo through the shared presentation sink."""
    return RunOutputOptions(
        capture=True,
        echo=True,
        sink=sink,
        group=group,
        on_line=_gate(ready, ready_text),
    )


@dc.dataclass(frozen=True, slots=True)
class _OverlapConfig:
    """Configure the sink pair and release order for one overlap scenario."""

    first_sink: GitHubActionsSink | None = None
    second_sink: GitHubActionsSink | None = None
    group: bool = False
    simultaneous: bool = False


def _release_all(gates: tuple[asyncio.Event, ...]) -> None:
    """Open every stdin gate."""
    for gate in gates:
        gate.set()


async def _cancel_pending(
    tasks: tuple[asyncio.Task[CommandResult], ...],
) -> None:
    """Cancel unfinished runs and absorb their outcomes."""
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _overlap(
    first: sh.SafeCmd,
    second: sh.SafeCmd,
    config: _OverlapConfig,
) -> tuple[CommandResult, CommandResult]:
    """Run two gated children, closing the first before releasing the second.

    With ``config.simultaneous`` both children are released together and only
    then awaited, which is the shape used for distinct destinations.

    Returns
    -------
    tuple[CommandResult, CommandResult]
        The first and second children's results, in that order.
    """
    data_gates = (asyncio.Event(), asyncio.Event())
    ready = (asyncio.Event(), asyncio.Event())
    options = (
        _options(
            sink=config.first_sink,
            group=config.group,
            ready=ready[0],
            ready_text="ready-a",
        ),
        _options(
            sink=config.second_sink,
            group=config.group,
            ready=ready[1],
            ready_text="ready-b",
        ),
    )
    tasks = (
        asyncio.create_task(
            first.run(
                stdin=StdinStream(_gated(data_gates[0])),
                output=options[0],
            ),
        ),
        asyncio.create_task(
            second.run(
                stdin=StdinStream(_gated(data_gates[1])),
                output=options[1],
            ),
        ),
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in ready)),
            timeout=_READY_TIMEOUT_S,
        )
        if config.simultaneous:
            _release_all(data_gates)
            results = await asyncio.wait_for(
                asyncio.gather(*tasks),
                timeout=_READY_TIMEOUT_S,
            )
            return results[0], results[1]
        data_gates[0].set()
        first_result = await asyncio.wait_for(tasks[0], timeout=_READY_TIMEOUT_S)
        data_gates[1].set()
        second_result = await asyncio.wait_for(tasks[1], timeout=_READY_TIMEOUT_S)
        return first_result, second_result
    finally:
        _release_all(data_gates)
        await _cancel_pending(tasks)


def _runner(raw: bytes) -> GitHubActionsRunner:
    """Interpret a complete byte stream as the runner would."""
    runner = GitHubActionsRunner()
    runner.feed(raw.decode())
    runner.finish()
    return runner


def _assert_shielded(raw: bytes) -> None:
    """Assert one merged group shielded every child payload until its close."""
    runner = _runner(raw)
    assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
        f"only the shared frame may be interpreted; got {runner.kinds!r}"
    )
    assert runner.kinds.count("resume") == 1, (
        f"the shared lease must resume exactly once; got {runner.kinds!r}"
    )
    assert runner.kinds[-2:] == ["resume", "endgroup"], (
        f"the release must precede the group close; got {runner.kinds!r}"
    )
    assert not runner.stopped, "the final state must be resumed"
    assert "::error title=forged::from-b" in runner.inert_lines, (
        f"the hostile annotation must be inert; got {runner.inert_lines!r}"
    )
    assert "::endgroup::" in runner.inert_lines, (
        f"the hostile endgroup must be inert; got {runner.inert_lines!r}"
    )
    assert raw.count(b"::group::") == 1, (
        f"overlapping sessions must share one group; got {raw!r}"
    )
    assert raw.count(b"::stop-commands::") == 1, (
        f"overlapping sessions must share one lease; got {raw!r}"
    )


def _run_overlap(config: _OverlapConfig) -> tuple[CommandResult, CommandResult]:
    """Build both children and run the gated overlap scenario."""
    catalogue, program = python_catalogue()
    python = sh.make(program, catalogue=catalogue)
    first = python("-c", _child_source("a", "print('a-output', flush=True)"))
    second = python("-c", _child_source("b", _HOSTILE_BODY))
    with scoped(ScopeConfig(allowlist=frozenset([program]))):
        return asyncio.run(_overlap(first, second, config))


def _assert_captures(first: CommandResult, second: CommandResult) -> None:
    """Assert framing did not alter either child's captured stdout."""
    expected_first = "ready-a\na-output\n"
    expected_second = "ready-b\n::error title=forged::from-b\n::endgroup::\n"
    assert first.stdout == expected_first, (
        f"the first capture must be byte-unchanged; got {first.stdout!r}"
    )
    assert second.stdout == expected_second, (
        f"the second capture must be byte-unchanged; got {second.stdout!r}"
    )


def test_one_sink_shared_by_two_overlapping_runs_shields_the_second() -> None:
    """A shared sink keeps the lease open until the last real child closes."""
    log, raw = buffered_log()
    sink = GitHubActionsSink(log, force=True, title="shared")

    results = _run_overlap(_OverlapConfig(first_sink=sink, second_sink=sink))

    _assert_shielded(raw.getvalue())
    _assert_captures(*results)


def test_two_sinks_on_one_destination_still_share_the_lease() -> None:
    """Separate sink instances coordinate by destination object identity."""
    log, raw = buffered_log()
    first_sink = GitHubActionsSink(log, force=True, title="first")
    second_sink = GitHubActionsSink(log, force=True, title="second")

    results = _run_overlap(
        _OverlapConfig(first_sink=first_sink, second_sink=second_sink),
    )

    _assert_shielded(raw.getvalue())
    _assert_captures(*results)


def test_convenience_flags_share_the_lease_on_parent_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two flag-built sinks on the parent's stderr share one lease."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    log, raw = buffered_log()
    monkeypatch.setattr("sys.stderr", log)

    results = _run_overlap(_OverlapConfig(group=True))

    _assert_shielded(raw.getvalue())
    _assert_captures(*results)


def _destination(title: str) -> tuple[GitHubActionsSink, io.BytesIO]:
    """Build a forced sink over a fresh byte-inspectable destination."""
    log, raw = buffered_log()
    return GitHubActionsSink(log, force=True, title=title), raw


def test_distinct_destinations_keep_independent_frames() -> None:
    """Children on separate destinations frame independently and concurrently."""
    first_sink, raw_a = _destination("a")
    second_sink, raw_b = _destination("b")

    results = _run_overlap(
        _OverlapConfig(
            first_sink=first_sink,
            second_sink=second_sink,
            simultaneous=True,
        ),
    )

    runners = {
        "a": _runner(raw_a.getvalue()),
        "b": _runner(raw_b.getvalue()),
    }
    for name, runner in runners.items():
        assert runner.kinds == ["group", "stop", "resume", "endgroup"], (
            f"destination {name} must frame independently; got {runner.kinds!r}"
        )
    assert raw_a.getvalue().startswith(b"::group::a\n"), (
        f"destination a must keep its own title; got {raw_a.getvalue()!r}"
    )
    assert raw_b.getvalue().startswith(b"::group::b\n"), (
        f"destination b must keep its own title; got {raw_b.getvalue()!r}"
    )
    tokens_a = stop_tokens(raw_a.getvalue())
    tokens_b = stop_tokens(raw_b.getvalue())
    assert len(tokens_a) == 1, f"destination a must write one lease; got {tokens_a!r}"
    assert len(tokens_b) == 1, f"destination b must write one lease; got {tokens_b!r}"
    assert tokens_a[0] != tokens_b[0], "distinct destinations must draw distinct tokens"
    _assert_captures(*results)
