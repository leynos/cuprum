"""Direct contracts for the helpers the pre-merge review found indirectly tested.

Each case exercises one helper through its own boundary and would fail if that
helper's behaviour were removed or inverted. They complement the integration
suites rather than duplicating them: the shielded step, the writer completion,
the group-outcome publication, and the supervisor pipe feed each have a
contract that a whole-run test can only observe by accident.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

from cuprum._group_teardown import (
    GroupOutcomeEvent,
    GroupTeardownOutcome,
    _PublishOutcome,
    publish_group_outcome,
)
from cuprum._shielded_cleanup import _run_shielded_step
from cuprum._supervisor_pipes import _feed_stdin, _release_failed_startup

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _EventDetails, _StageObservation
    from cuprum._subprocess_execution import _SubprocessExecution


def test_a_shielded_step_reports_its_value() -> None:
    """A step that finishes hands back its value and no failure."""

    async def value() -> int:
        """Return a sentinel the case can recognize."""
        await asyncio.sleep(0)
        return 7

    outcome = asyncio.run(_run_shielded_step(value()))

    assert outcome.value == 7, f"the step's value must survive; got {outcome.value!r}"
    assert outcome.failure is None, "an ordinary step reports no failure"
    assert outcome.cancellation is None, "an ordinary step reports no cancellation"


def test_a_shielded_step_reports_its_failure_without_raising() -> None:
    """A failing step is returned, not raised, so a sibling step still runs."""
    boom = RuntimeError("step failed")

    async def fail() -> int:
        """Fail after yielding once."""
        await asyncio.sleep(0)
        raise boom

    outcome = asyncio.run(_run_shielded_step(fail()))

    assert outcome.failure is boom, (
        f"the step's own failure must be reported; got {outcome.failure!r}"
    )
    assert outcome.value is None, "a failed step has no value"


def test_a_shielded_step_keeps_the_value_a_cancellation_interrupted() -> None:
    """A step cancelled mid-flight still yields the value it produced.

    The shield is what makes this true: the caller's cancellation does not
    reach the step's own task, so the step finishes and `_settle_shielded`
    returns its value rather than losing it with the cancelled frame.
    """

    async def value_after_a_moment() -> int:
        """Finish on its own shortly after the caller is cancelled."""
        await asyncio.sleep(0.05)
        return 3

    async def run_case() -> object:
        """Cancel the caller while the step is still running."""
        task = asyncio.ensure_future(_run_shielded_step(value_after_a_moment()))
        await asyncio.sleep(0)
        task.cancel()
        return await task

    outcome = typ.cast("typ.Any", asyncio.run(run_case()))

    assert outcome.cancellation is not None, "the cancellation must be reported"
    assert outcome.failure is None, "a cancellation is not a failure"
    assert outcome.value == 3, (
        "the value the shielded step produced must survive the cancellation; "
        f"got {outcome.value!r}"
    )


class _RecordingStdin:
    """A stdin writer double that records writes and closes."""

    def __init__(self, error: BaseException | None = None) -> None:
        """Optionally raise *error* from the drain."""
        self.error = error
        self.written = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        """Record the payload."""
        self.written += data

    async def drain(self) -> None:
        """Yield once, raising the configured error if any."""
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        """Record the close."""
        self.closed = True

    def is_closing(self) -> bool:
        """Report whether the pipe has been closed."""
        return self.closed


@pytest.mark.parametrize(
    "error",
    [BrokenPipeError(), ConnectionResetError()],
    ids=["broken-pipe", "connection-reset"],
)
def test_feed_stdin_absorbs_an_early_close_and_still_closes(
    error: BaseException,
) -> None:
    """An early stdin close is reported, and the pipe is closed regardless."""
    stdin = _RecordingStdin(error)

    asyncio.run(_feed_stdin(typ.cast("asyncio.StreamWriter", stdin), b"payload"))

    assert stdin.written == b"payload", "the payload must be attempted before the close"
    assert stdin.closed, "an early close must still close the pipe"


def test_feed_stdin_writes_and_closes_on_success() -> None:
    """A writable stdin receives the payload and is closed."""
    stdin = _RecordingStdin()

    asyncio.run(_feed_stdin(typ.cast("asyncio.StreamWriter", stdin), b"ok"))

    assert stdin.written == b"ok", f"the payload must be written; got {stdin.written!r}"
    assert stdin.closed, "the pipe must be closed after the write"


def test_release_failed_startup_closes_stdin_and_outputs() -> None:
    """Every pipe a failed startup still holds is released."""
    closed: list[bool] = []
    stdin = _RecordingStdin()
    delegate = types.SimpleNamespace(
        stdin=stdin,
        stdout=object(),
        stderr=object(),
        close_output_transports=lambda: closed.append(True),
    )

    _release_failed_startup(typ.cast("asyncio.subprocess.Process", delegate))

    assert stdin.closed, "the delegate's stdin must be closed"
    assert closed, "the run's output transports must be released"


def test_publish_group_outcome_emits_the_bounded_fields() -> None:
    """The event carries the bounded teardown fields, not free text."""
    emitted: list[tuple[str, _EventDetails]] = []
    observation = types.SimpleNamespace(
        emit=lambda phase, details: emitted.append((phase, details))
    )
    event = GroupOutcomeEvent(
        pid=4242,
        operation="terminate",
        owns_group=True,
        outcome=GroupTeardownOutcome.SETTLEMENT_TIMEOUT,
        settle_s=0.25,
    )

    outcome = publish_group_outcome(
        typ.cast("_StageObservation", observation),
        event,
    )

    assert outcome is _PublishOutcome.DELIVERED, (
        f"a successful publish must say so; got {outcome!r}"
    )
    assert emitted, "the outcome must be published"
    phase, details = emitted[0]
    assert phase == "group_teardown", (
        f"the phase must be the teardown phase; got {phase!r}"
    )
    assert details.pid == 4242, "the event must carry the pid"
    assert details.group_outcome == GroupTeardownOutcome.SETTLEMENT_TIMEOUT, (
        "outcome carried"
    )


def test_publish_group_outcome_suppresses_a_raising_hook() -> None:
    """A hook that raises during teardown is swallowed and reported."""
    called: list[bool] = []

    def emit(_phase: object, _details: object) -> None:
        """Record the call, then fail as an application hook might."""
        called.append(True)
        raise RuntimeError

    observation = types.SimpleNamespace(emit=emit)

    outcome = publish_group_outcome(
        typ.cast("_StageObservation", observation),
        GroupOutcomeEvent(
            pid=1,
            operation="terminate",
            owns_group=False,
            outcome=GroupTeardownOutcome.UNSIGNALABLE,
        ),
    )

    assert called, "the hook must have been called before it raised"
    assert outcome is _PublishOutcome.HOOK_FAILED, (
        "a raising hook must be reported, not left indistinguishable from a "
        f"delivered event; got {outcome!r}"
    )


def test_publish_group_outcome_skips_an_absent_observation() -> None:
    """A route with no execution publishes nothing rather than inventing one."""
    outcome = publish_group_outcome(
        None,
        GroupOutcomeEvent(
            pid=1,
            operation="x",
            owns_group=False,
            outcome=GroupTeardownOutcome.UNSIGNALABLE,
        ),
    )
    assert outcome is _PublishOutcome.SKIPPED, (
        f"an absent observation must report a skip; got {outcome!r}"
    )


# ---------------------------------------------------------------------------
# The drain's work window
# ---------------------------------------------------------------------------


def _execution(timeout: float | None) -> _SubprocessExecution:
    """Return a minimal execution bundle for the work-window helpers."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=timeout,
            started_at=100.0,
            observation=types.SimpleNamespace(monotonic_clock=lambda: 103.0),
            on_line=None,
            line_activity=None,
        ),
    )


def test_work_remaining_measures_the_configured_deadline() -> None:
    """With a timeout the remainder is the run deadline, not a fixed window."""
    from cuprum._subprocess_stream_deadline import _work_remaining

    remaining = _work_remaining(_execution(timeout=10.0), 0.0, lambda: 103.0)

    assert remaining == pytest.approx(7.0), (
        f"the work window must end at the run deadline; got {remaining!r}"
    )


def test_work_remaining_falls_back_to_the_settle_window() -> None:
    """With no timeout the window is the fixed settle measured from *started*."""
    from cuprum._subprocess_stream_deadline import _work_remaining

    remaining = _work_remaining(_execution(timeout=None), 100.0, lambda: 103.0)

    assert remaining == pytest.approx(2.0), (
        "an unbounded run must fall back to the fixed settle window, not a "
        f"deadline; got {remaining!r}"
    )


def test_work_active_sees_a_pending_stdin_writer() -> None:
    """A writer task that has not finished counts as active work."""
    from cuprum._subprocess_stream_deadline import _work_active

    pending = types.SimpleNamespace(done=lambda: False)

    assert _work_active(
        _execution(timeout=None),
        typ.cast("typ.Any", types.SimpleNamespace(stdin_task=pending)),
    ), "a pending writer must count as active work"


def test_work_active_ignores_a_finished_writer_without_callbacks() -> None:
    """A finished writer with no line hook leaves no work active."""
    from cuprum._subprocess_stream_deadline import _work_active

    done = types.SimpleNamespace(done=lambda: True)

    assert not _work_active(
        _execution(timeout=None),
        typ.cast("typ.Any", types.SimpleNamespace(stdin_task=done)),
    ), "a finished writer with no line hook must not count as active work"


def test_watch_writer_completion_records_an_already_done_writer() -> None:
    """A writer already finished is stamped from its recorded completion."""
    from cuprum._subprocess_stream_post_exit import _watch_writer_completion

    async def run_case() -> object:
        """Watch a writer that has already completed."""
        done = asyncio.ensure_future(asyncio.sleep(0, result=None))
        await done
        tasks = types.SimpleNamespace(
            stdin_task=done,
            stdin_log=types.SimpleNamespace(completed_at=42.0),
        )
        completion = _watch_writer_completion(
            typ.cast("typ.Any", tasks),
            _execution(timeout=None),
        )
        # A done callback runs on the next loop pass.
        await asyncio.sleep(0)
        return completion

    completion = typ.cast("typ.Any", asyncio.run(run_case()))

    assert completion.finished_at == pytest.approx(42.0), (
        "an already-done writer must be stamped from its recorded completion; "
        f"got {completion.finished_at!r}"
    )
    assert completion.cancelled is False, "a finished writer was not cancelled"
