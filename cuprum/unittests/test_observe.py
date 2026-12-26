"""Unit tests for structured execution events and observe hooks."""

from __future__ import annotations

import asyncio
import logging
import sys
import typing as typ
from pathlib import Path

import pytest

from cuprum import sh
from cuprum._pipeline_internals import _EventDetails
from cuprum._subprocess_rendezvous import _StdinWriterLog
from cuprum._subprocess_stdin import _write_stdin
from cuprum.catalogue import ProgramCatalogue, ProjectSettings
from cuprum.context import (
    ScopeConfig,
    current_context,
    scoped,
)
from cuprum.events import ResourceUsageMode
from cuprum.program import Program
from cuprum.sh import ExecutionContext, RunOutputOptions

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum.events import ExecEvent


class _FailingStdin:
    """Test double for stdin writer failures."""

    def __init__(
        self,
        *,
        drain_error: BaseException | None = None,
        wait_closed_error: BaseException | None = None,
    ) -> None:
        """Initialize the fake with optional drain and close-wait failures."""
        self.drain_error = drain_error
        self.wait_closed_error = wait_closed_error
        self.closed = False

    def write(self, data: bytes) -> None:
        """Accept bytes like ``asyncio.StreamWriter.write``."""
        _ = data

    async def drain(self) -> None:
        """Raise configured drain failure."""
        if self.drain_error is not None:
            raise self.drain_error

    def close(self) -> None:
        """Record close calls."""
        self.closed = True

    async def wait_closed(self) -> None:
        """Raise configured close-wait failure."""
        if self.wait_closed_error is not None:
            raise self.wait_closed_error


class _FakeProcess:
    """Test double exposing the subprocess fields used by ``_write_stdin``."""

    def __init__(self, stdin: _FailingStdin) -> None:
        """Attach fake stdin and pid attributes expected by ``_write_stdin``."""
        self.stdin = stdin
        self.pid = 123


class _FakeObservation:
    """Collect emitted stdin error events."""

    def __init__(self) -> None:
        """Initialize the collected event list."""
        self.events: list[tuple[str, _EventDetails]] = []
        self.monotonic_clock = lambda: 1.0

    def emit(self, phase: str, details: _EventDetails) -> None:
        """Record emitted event details."""
        self.events.append((phase, details))


def _python_builder(
    *, project_name: str = "observe-tests"
) -> tuple[cabc.Callable[..., sh.SafeCmd], ProgramCatalogue]:
    """Create a Python command builder and matching allowlist catalogue."""
    python_program = Program(str(Path(sys.executable)))
    project = ProjectSettings(
        name=project_name,
        programs=(python_program,),
        documentation_locations=("docs/users-guide.md",),
        noise_rules=(),
    )
    catalogue = ProgramCatalogue(projects=(project,))
    return sh.make(python_program, catalogue=catalogue), catalogue


def _run_with_observe(
    cmd: sh.SafeCmd | sh.Pipeline,
    *,
    allowlist: frozenset[Program],
    context: ExecutionContext | None = None,
) -> tuple[object, list[ExecEvent]]:
    """Run a command or pipeline while collecting observe events."""
    events: list[ExecEvent] = []

    def hook(ev: ExecEvent) -> None:
        """Record an emitted execution event."""
        events.append(ev)

    with scoped(ScopeConfig(allowlist=allowlist)), sh.observe(hook):
        result = cmd.run_sync(context=context)
    return result, events


def test_observe_registration_detaches_cleanly() -> None:
    """observe() registers and detaches from the current context."""
    builder, catalogue = _python_builder()
    cmd = builder("-c", "print('x')")
    events: list[ExecEvent] = []

    def hook(ev: ExecEvent) -> None:
        """Record an emitted execution event."""
        events.append(ev)

    with scoped(ScopeConfig(allowlist=catalogue.allowlist)):
        before_count = len(current_context().observe_hooks)
        registration = sh.observe(hook)
        with_hooks = current_context()
        assert len(with_hooks.observe_hooks) == before_count + 1

        _ = cmd.run_sync()
        assert events, "Expected observe hook to capture events while registered"

        registration.detach()
        restored = current_context()
        assert len(restored.observe_hooks) == before_count

        events.clear()
        _ = cmd.run_sync()
        assert not events, "Expected no observe events after detaching"


def test_observe_emits_stdout_stderr_timing_and_tags(tmp_path: Path) -> None:
    """Observe hooks receive line events, timing, and merged tags."""
    builder, catalogue = _python_builder(project_name="observe-runtime")
    cmd = builder(
        "-c",
        "\n".join(
            (
                "import sys",
                "print('out1')",
                "print('out2')",
                "print('err1', file=sys.stderr)",
            ),
        ),
    )
    result, events = _run_with_observe(
        cmd,
        allowlist=catalogue.allowlist,
        context=ExecutionContext(
            cwd=tmp_path,
            env={"CUPRUM_OBSERVE": "1"},
            tags={"run_id": "unit"},
        ),
    )

    assert typ.cast("sh.CommandResult", result).exit_code == 0

    assert events[0].phase == "plan"
    assert events[1].phase == "start"

    assert "out1" in {ev.line for ev in events if ev.phase == "stdout"}
    assert "out2" in {ev.line for ev in events if ev.phase == "stdout"}
    assert "err1" in {ev.line for ev in events if ev.phase == "stderr"}

    start_event = next(ev for ev in events if ev.phase == "start")
    exit_event = next(ev for ev in events if ev.phase == "exit")
    assert start_event.pid is not None
    assert start_event.pid > 0
    assert exit_event.exit_code == 0
    assert exit_event.duration_s is not None
    assert exit_event.duration_s >= 0.0
    assert start_event.cwd == tmp_path
    assert start_event.env is not None
    assert start_event.env["CUPRUM_OBSERVE"] == "1"

    assert start_event.tags["project"] == "observe-runtime"
    assert start_event.tags["run_id"] == "unit"


@pytest.mark.parametrize("execution_strategy", ["async", "sync"])
@pytest.mark.parametrize(
    "output",
    [
        pytest.param(RunOutputOptions(capture=False, echo=False), id="discard"),
        pytest.param(RunOutputOptions(capture=False, echo=True), id="echo"),
        pytest.param(RunOutputOptions(capture=True, echo=False), id="capture"),
        pytest.param(RunOutputOptions(capture=True, echo=True), id="tee"),
    ],
)
def test_observe_tags_reflect_run_output_options(
    output: RunOutputOptions,
    execution_strategy: typ.Literal["async", "sync"],
) -> None:
    """Observation tags expose the selected ``RunOutputOptions`` values."""
    builder, catalogue = _python_builder(project_name="observe-output-options")
    cmd = builder("-c", "pass")
    events: list[ExecEvent] = []

    def hook(ev: ExecEvent) -> None:
        """Record an emitted execution event."""
        events.append(ev)

    with scoped(ScopeConfig(allowlist=catalogue.allowlist)), sh.observe(hook):
        if execution_strategy == "async":
            result = asyncio.run(cmd.run(output=output))
        else:
            result = cmd.run_sync(output=output)

    assert result.exit_code == 0
    tagged_events = [ev for ev in events if ev.phase in {"plan", "start", "exit"}]
    assert [ev.phase for ev in tagged_events] == ["plan", "start", "exit"]
    for event in tagged_events:
        assert event.tags["capture"] is output.capture
        assert event.tags["echo"] is output.echo


@pytest.mark.parametrize(
    ("echo_stdout", "echo_stderr"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_observe_tags_expose_per_stream_echo(
    echo_stdout: bool,
    echo_stderr: bool,
) -> None:
    """Observation tags carry per-stream echo and their combined ``echo`` OR."""
    builder, catalogue = _python_builder(project_name="observe-per-stream-echo")
    cmd = builder("-c", "pass")
    events: list[ExecEvent] = []

    def hook(ev: ExecEvent) -> None:
        """Record an emitted execution event."""
        events.append(ev)

    with scoped(ScopeConfig(allowlist=catalogue.allowlist)), sh.observe(hook):
        result = cmd.run_sync(
            output=RunOutputOptions(
                capture=True,
                echo_stdout=echo_stdout,
                echo_stderr=echo_stderr,
            ),
        )

    assert result.exit_code == 0, "the observed command must exit cleanly"
    start_event = next(ev for ev in events if ev.phase == "start")
    assert start_event.tags["echo_stdout"] is echo_stdout, (
        f"the start event must tag echo_stdout={echo_stdout}"
    )
    assert start_event.tags["echo_stderr"] is echo_stderr, (
        f"the start event must tag echo_stderr={echo_stderr}"
    )
    assert start_event.tags["echo"] is (echo_stdout or echo_stderr), (
        "the combined echo tag must stay the OR of the per-stream tags"
    )


def test_pipeline_awaits_scheduled_observe_tasks_before_return() -> None:
    """Pipeline execution awaits async observe hooks before returning."""
    builder, catalogue = _python_builder(project_name="observe-async-pipeline")
    stage1 = builder("-c", "print('hello')")
    stage2 = builder(
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
    )
    completed_exit_stages: list[int] = []

    async def hook(event: ExecEvent) -> None:
        """Record exit events after an async scheduling boundary."""
        if event.phase != "exit":
            return
        await asyncio.sleep(0)
        completed_exit_stages.append(
            typ.cast("int", event.tags["pipeline_stage_index"])
        )

    with scoped(ScopeConfig(allowlist=catalogue.allowlist)), sh.observe(hook):
        result = (stage1 | stage2).run_sync()

    assert result.ok is True, "pipeline should complete successfully"
    assert sorted(completed_exit_stages) == [0, 1], (
        "pipeline should await scheduled async exit observe tasks before returning"
    )


def test_pipeline_observe_emits_stage_tags_and_env_overlay() -> None:
    """Pipeline observation events retain tags and env overlays per stage."""
    builder, catalogue = _python_builder(project_name="observe-pipeline")
    stage1 = builder("-c", "print('hello')")
    stage2 = builder(
        "-c",
        "\n".join(
            (
                "import sys",
                "data = sys.stdin.read()",
                "sys.stdout.write(data.upper())",
            ),
        ),
    )
    pipeline = stage1 | stage2

    result, events = _run_with_observe(
        pipeline,
        allowlist=catalogue.allowlist,
        context=ExecutionContext(
            env={"CUPRUM_OBSERVE_PIPELINE": "1"},
            tags={"run_id": "pipeline-unit"},
        ),
    )

    assert typ.cast("sh.PipelineResult", result).ok is True
    assert typ.cast("sh.PipelineResult", result).stdout == "HELLO\n"

    exit_events = [ev for ev in events if ev.phase == "exit"]
    assert len(exit_events) == 2

    assert {typ.cast("int", ev.tags["pipeline_stage_index"]) for ev in exit_events} == {
        0,
        1,
    }
    for event in exit_events:
        assert event.env is not None, "exit event should retain the environment"
        assert event.env["CUPRUM_OBSERVE_PIPELINE"] == "1", (
            "exit event should retain the pipeline environment value"
        )
        assert event.tags["project"] == "observe-pipeline", (
            "exit event should retain the project tag"
        )
        assert event.tags["run_id"] == "pipeline-unit", (
            "exit event should retain the run ID tag"
        )
    assert "HELLO" in [
        ev.line
        for ev in events
        if ev.phase == "stdout"
        and typ.cast("int", ev.tags["pipeline_stage_index"]) == 1
    ]


_SENTINEL_MESSAGE = "disk quota-ish"


@pytest.mark.parametrize(
    ("failing_stdin", "expected_error_type", "expected_events"),
    [
        pytest.param(
            _FailingStdin(drain_error=OSError(_SENTINEL_MESSAGE)),
            "OSError",
            [
                (
                    "stdin_error",
                    _EventDetails(
                        pid=123,
                        operation="write",
                        error_type="OSError",
                    ),
                )
            ],
            id="os_error_from_drain",
        ),
        pytest.param(
            _FailingStdin(wait_closed_error=RuntimeError(_SENTINEL_MESSAGE)),
            "RuntimeError",
            [
                ("stdin", _EventDetails(pid=123, byte_count=7)),
                (
                    "stdin_error",
                    _EventDetails(
                        pid=123,
                        operation="close",
                        error_type="RuntimeError",
                    ),
                ),
            ],
            id="runtime_error_from_wait_closed",
        ),
    ],
)
def test_write_stdin_observes_error_events(
    failing_stdin: _FailingStdin,
    expected_error_type: str,
    expected_events: list[tuple[str, _EventDetails]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Emit bounded stdin_error details for failures during write/drain/close.

    The diagnostic names the failing operation and the exception's class, and
    stops there. The exception's own message is caller data — an ``OSError``
    from a pipe write quotes whatever the caller's machinery put in it — so the
    sentinel each case injects must reach neither the observed event nor the
    log record.
    """
    process = _FakeProcess(failing_stdin)
    observation = _FakeObservation()

    with caplog.at_level(logging.WARNING, logger="cuprum.stdin"):
        asyncio.run(
            _write_stdin(
                typ.cast("asyncio.subprocess.Process", process),
                b"payload",
                typ.cast("_StageObservation", observation),
                _StdinWriterLog(),
            )
        )

    assert failing_stdin.closed is True, (
        "stdin must be closed even when drain/wait_closed fail"
    )
    assert observation.events == expected_events, (
        "stdin writer should emit the expected stdin/stdin_error event sequence"
    )
    assert expected_error_type in caplog.text, (
        "stdin failure should be logged with the failing exception's class"
    )
    assert _SENTINEL_MESSAGE not in caplog.text, (
        "stdin diagnostic must not export the exception's message"
    )
    for _, details in expected_events:
        assert details.note is None, (
            "stdin_error must carry no free-text note that could hold caller data"
        )


# -- Timeout observe events (deterministic via the non-positive fast path) ----


def _sleep_command() -> tuple[sh.SafeCmd, ProgramCatalogue]:
    """Build a long-sleeping Python command and its allowlist catalogue."""
    build, catalogue = _python_builder()
    return build("-c", "import time; time.sleep(30)"), catalogue


def test_observe_emits_timeout_event_on_immediate_expiry() -> None:
    """``timeout=0`` emits a ``timeout`` event and still raises ``TimeoutExpired``.

    The non-positive fast path never awaits the process, so this is deterministic
    with no timing control. The immediate-expiry event carries the stable timeout
    fields, the existing ``start``/``exit`` events are preserved, and the public
    ``TimeoutExpired`` mapping is unchanged.
    """
    cmd, catalogue = _sleep_command()
    events: list[ExecEvent] = []

    def hook(ev: ExecEvent) -> None:
        """Record an emitted execution event."""
        events.append(ev)

    with (
        scoped(ScopeConfig(allowlist=catalogue.allowlist)),
        sh.observe(hook),
        pytest.raises(sh.TimeoutExpired),
    ):
        cmd.run_sync(timeout=0)

    phases = [ev.phase for ev in events]
    assert "start" in phases, f"start event must be preserved, got {phases}"
    assert "exit" in phases, f"exit event must be preserved, got {phases}"

    timeout_events = [ev for ev in events if ev.phase == "timeout"]
    assert len(timeout_events) == 1, (
        f"expected exactly one timeout event, got phases {phases}"
    )
    # Order, not just membership: the ancillary timeout event must land between
    # the preserved start and exit events, so a regression that emitted it after
    # exit (or dropped the ordering entirely) fails here.
    assert phases.index("start") < phases.index("timeout"), (
        f"start must precede the timeout event, got phases {phases}"
    )
    assert phases.index("timeout") < phases.index("exit"), (
        f"the timeout event must precede exit, got phases {phases}"
    )
    exit_event = next(ev for ev in events if ev.phase == "exit")
    timeout_event = timeout_events[0]
    assert timeout_event.timeout_mode == "non_positive_immediate", (
        "the immediate fast path must tag the event "
        f"timeout_mode='non_positive_immediate', got "
        f"{timeout_event.timeout_mode!r}"
    )
    assert timeout_event.timeout_s == 0, (
        f"the timeout event must carry the configured timeout_s=0, "
        f"got {timeout_event.timeout_s!r}"
    )
    assert timeout_event.operation == "wait", (
        f"the timeout event must carry operation='wait', "
        f"got {timeout_event.operation!r}"
    )
    assert timeout_event.error_type == "TimeoutError", (
        f"the timeout event must carry error_type='TimeoutError', "
        f"got {timeout_event.error_type!r}"
    )
    assert timeout_event.pid is not None, (
        "the timeout event must carry the pid of the timed-out subprocess"
    )

    # The timeout path signals the child rather than reaping it, so nothing
    # attributed a measurement to it. The exit event must still name its mode,
    # and must leave the three figures unset rather than reporting a zero or a
    # sibling's usage. This is the producer-side counterpart to the tracing
    # adapter's projection test, which feeds the mode by hand.
    assert exit_event.resource_usage_mode == ResourceUsageMode.UNAVAILABLE, (
        "a signalled child has no attributable measurement, so the exit event "
        f"must report mode 'unavailable', got {exit_event.resource_usage_mode!r}"
    )
    unmeasured = {
        "max_rss_bytes": exit_event.max_rss_bytes,
        "user_cpu_seconds": exit_event.user_cpu_seconds,
        "system_cpu_seconds": exit_event.system_cpu_seconds,
    }
    assert all(value is None for value in unmeasured.values()), (
        f"no figure was measured, so all three must stay None, got {unmeasured!r}"
    )


class _ObserveHookError(Exception):
    """Raised by a deliberately failing observe hook in these tests.

    Named rather than a bare ``RuntimeError`` so the assertion cannot pass on
    an unrelated runtime failure from the machinery under test.
    """


def test_observe_hook_failure_on_timeout_does_not_mask_timeout_expired() -> None:
    """A settled hook failure cannot replace the timeout it reports.

    The terminal event is emitted best-effort, so a hook failure cannot replace
    the public ``TimeoutExpired`` that caused it to be emitted.
    """
    cmd, catalogue = _sleep_command()

    def hook(ev: ExecEvent) -> None:
        """Fail only on settlement, mimicking a broken telemetry hook."""
        if ev.phase == "settled":
            raise _ObserveHookError

    with (
        scoped(ScopeConfig(allowlist=catalogue.allowlist)),
        sh.observe(hook),
        pytest.raises(sh.TimeoutExpired),
    ):
        cmd.run_sync(timeout=0)
