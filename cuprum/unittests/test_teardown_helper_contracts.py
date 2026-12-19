"""Direct contracts for the helpers the pre-merge review found indirectly tested.

Each case exercises one helper through its own boundary and would fail if that
helper's behaviour were removed or inverted. They complement the integration
suites rather than duplicating them: the shielded step, the writer completion,
the group-outcome publication, and the supervisor pipe feed each have a
contract that a whole-run test can only observe by accident.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the probe needs an isolated interpreter.
import sys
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
    from pathlib import Path

    from cuprum._pipeline_types import _EventDetails, _StageObservation
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._supervisor_protocol import _Final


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
    from cuprum._stream_writer_completion import _watch_writer_completion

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


# ---------------------------------------------------------------------------
# Cleanup diagnostics, stdin hold, spill close, and supervisor stream hygiene
# ---------------------------------------------------------------------------


def _final(
    *,
    survivors: tuple[int, ...] = (),
    signals_failed: tuple[int, ...] = (),
    reap_failures: tuple[int, ...] = (),
    budget_expired: bool = False,
) -> _Final:
    """Return a final record carrying the supplied diagnostic fields."""
    from cuprum._supervisor_protocol import _Final, _Usage

    return _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=survivors,
        signals_failed=signals_failed,
        reap_failures=reap_failures,
        budget_expired=budget_expired,
        elapsed_s=0.5,
    )


def _final_with(field: str, value: object) -> _Final:
    """Return *field* set on an otherwise clean final record."""
    match field:
        case "survivors":
            return _final(survivors=typ.cast("tuple[int, ...]", value))
        case "signals_failed":
            return _final(signals_failed=typ.cast("tuple[int, ...]", value))
        case "reap_failures":
            return _final(reap_failures=typ.cast("tuple[int, ...]", value))
        case _:
            return _final(budget_expired=bool(value))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("survivors", (101,), id="survivors"),
        pytest.param("signals_failed", (102,), id="signals-failed"),
        pytest.param("reap_failures", (103,), id="reap-failures"),
        pytest.param("budget_expired", True, id="budget-expired"),
    ],
)
def test_has_cleanup_diagnostics_is_true_for_each_field_alone(
    field: str,
    value: object,
) -> None:
    """Each cleanup diagnostic on its own makes the final record incomplete."""
    from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics

    final = _final_with(field, value)

    assert _has_cleanup_diagnostics(final), (
        f"a final record with only {field}={value!r} must be incomplete"
    )


def test_has_cleanup_diagnostics_is_false_when_all_clear() -> None:
    """A final record with no diagnostic fact is a clean cleanup."""
    from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics

    assert not _has_cleanup_diagnostics(_final()), (
        "a clean final record must not be classified as incomplete"
    )


def test_hold_stdin_writer_awaits_a_pending_writer() -> None:
    """The hold waits until a still-running writer has finished."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer

    async def run_case() -> bool:
        """Start a writer, hold it, and check it finished inside the hold."""
        release = asyncio.Event()

        async def writer() -> None:
            """Wait for the release before finishing."""
            await release.wait()

        task = asyncio.ensure_future(writer())
        hold = asyncio.ensure_future(_hold_stdin_writer(task))
        await asyncio.sleep(0)
        assert not hold.done(), "the hold must not return while the writer runs"
        release.set()
        await asyncio.wait_for(hold, 5.0)
        return task.done()

    assert asyncio.run(run_case()), "the pending writer must be awaited to completion"


def test_hold_stdin_writer_records_a_finished_writer_failure() -> None:
    """A writer that already failed publishes its exception on the log."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer
    from cuprum._subprocess_task_outcomes import _StdinWriterLog

    error = RuntimeError("writer failed")

    async def failing() -> None:
        """Fail after yielding once."""
        await asyncio.sleep(0)
        raise error

    async def run_case() -> _StdinWriterLog:
        """Run a failing writer to completion, then hold it."""
        task = asyncio.ensure_future(failing())
        with contextlib.suppress(RuntimeError):
            await task
        log = _StdinWriterLog()
        await _hold_stdin_writer(task, log)
        return log

    log = asyncio.run(run_case())

    assert log.error is error, (
        f"the finished writer's failure must be recorded; got {log.error!r}"
    )


def test_hold_stdin_writer_raises_a_consumer_failure_while_writer_pending() -> None:
    """A failing consumer is not hidden behind a still-pending writer."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer

    error = ValueError("consumer failed")

    async def failing_consumer() -> None:
        """Fail after yielding once."""
        await asyncio.sleep(0)
        raise error

    async def run_case() -> bool:
        """Hold a pending writer and require the consumer failure to surface."""
        release = asyncio.Event()

        async def writer() -> None:
            """Stay pending until the case releases it."""
            await release.wait()

        writer_task = asyncio.ensure_future(writer())
        consumer_task = asyncio.ensure_future(failing_consumer())
        try:
            with pytest.raises(ValueError, match="consumer failed") as caught:
                await _hold_stdin_writer(
                    writer_task,
                    consumers=(consumer_task,),
                )
            assert caught.value is error, (
                f"the consumer's own failure must propagate; got {caught.value!r}"
            )
            return not writer_task.done()
        finally:
            release.set()
            await asyncio.gather(
                writer_task,
                consumer_task,
                return_exceptions=True,
            )

    assert asyncio.run(run_case()), (
        "the consumer failure must surface while the writer is still pending"
    )


def test_stream_collection_surfaces_a_consumer_failure_while_writer_held() -> None:
    """The held-writer route raises a consumer failure instead of a timeout."""
    from cuprum._subprocess_stream_run import _await_stream_consumers
    from cuprum.unittests._stream_contract_support import _owned_tasks

    error = ValueError("stdout reader failed")

    async def run_case() -> bool:
        """Drive the production collection with a parked writer and bad reader."""
        release = asyncio.Event()

        async def writer() -> None:
            """Stay pending until the case releases it."""
            await release.wait()

        async def failing_consumer() -> None:
            """Fail after yielding once."""
            await asyncio.sleep(0)
            raise error

        writer_task = asyncio.ensure_future(writer())
        consumer = asyncio.ensure_future(failing_consumer())
        tasks = _owned_tasks((consumer, None), stdin_task=writer_task)
        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(idle=None, supervises_descendants=True),
        )
        try:
            with pytest.raises(ValueError, match="stdout reader failed") as caught:
                await asyncio.wait_for(
                    _await_stream_consumers(execution, tasks, 4242, unproven=True),
                    2.0,
                )
            assert caught.value is error, (
                f"the consumer's own failure must propagate; got {caught.value!r}"
            )
            return not writer_task.done()
        finally:
            release.set()
            await asyncio.gather(
                writer_task,
                consumer,
                return_exceptions=True,
            )

    assert asyncio.run(run_case()), (
        "the held-writer collection must not absorb the consumer's failure"
    )


def test_close_and_unlink_spill_closes_the_handle_and_removes_the_path(
    tmp_path: Path,
) -> None:
    """The spill cleanup closes the handle and unlinks its path missing-ok."""
    from cuprum._capture_spill_io import _close_and_unlink_spill, _SpillIo

    path = tmp_path / "spill.bin"
    handle = path.open("wb")
    handle.write(b"data")
    handle.flush()
    closed: list[bool] = []

    class _RecordingHandle:
        """Wrap the real handle to observe its close."""

        def __init__(self, inner: typ.IO[bytes]) -> None:
            """Keep the wrapped handle and forward its name."""
            self._inner = inner
            self.name = inner.name

        def close(self) -> None:
            """Close the wrapped handle and record the call."""
            self._inner.close()
            closed.append(True)

    asyncio.run(
        _close_and_unlink_spill(
            _SpillIo(), typ.cast("typ.IO[bytes]", _RecordingHandle(handle))
        )
    )

    assert closed, "the spill handle must be closed"
    assert not path.exists(), "the spill path must be removed"
    # A second close and unlink of an absent name must not raise.
    asyncio.run(
        _close_and_unlink_spill(
            _SpillIo(), typ.cast("typ.IO[bytes]", _RecordingHandle(handle))
        )
    )


def test_reclaim_after_failure_runs_forced_cleanup_with_request_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reclaim applies the spawn request's grace and forces cleanup."""
    from cuprum import _supervisor_signals
    from cuprum._supervisor_cleanup import _Ledger
    from cuprum._supervisor_records import _SpawnRequest

    seen: list[tuple[float, bool]] = []

    def fake_cleanup(ledger: _Ledger, *, grace: float, force: bool) -> None:
        """Record the cleanup arguments and mark the command reaped."""
        seen.append((grace, force))
        ledger.status = 0

    class _Command:
        """A command double that must not be killed once reaped."""

        def __init__(self) -> None:
            """Start with no recorded command calls."""
            self.command_calls: list[str] = []

        def kill(self) -> None:
            """Record an unexpected kill."""
            self.command_calls.append("kill")

        def wait(self, _timeout: float | None = None) -> int:
            """Record an unexpected wait and return a clean status."""
            self.command_calls.append("wait")
            return 0

    monkeypatch.setattr(_supervisor_signals, "_cleanup", fake_cleanup)
    request = _SpawnRequest(argv=("/bin/true",), env=None, cwd=None, grace=0.7)
    ledger = _Ledger(command_pid=4_000_010)
    command = _Command()

    _supervisor_signals.reclaim_after_failure(
        typ.cast("typ.Any", command),
        ledger,
        request,
    )

    assert seen == [(0.7, True)], (
        f"reclaim must run forced cleanup with the request grace; got {seen!r}"
    )
    assert not command.command_calls, (
        "a command already reaped by cleanup must not be killed or waited on"
    )


def test_close_standard_streams_releases_unprotected_standard_descriptors() -> None:
    """Closing standard streams leaves the protected channel open."""
    probe = (
        "import os\n"
        "from cuprum import _supervisor_signals\n"
        "for fd in (0, 2):\n"
        "    try:\n"
        "        os.close(fd)\n"
        "    except OSError:\n"
        "        pass\n"
        "read_fd, write_fd = os.pipe()\n"
        "if read_fd != 0:\n"
        "    os.dup2(read_fd, 0)\n"
        "    os.close(read_fd)\n"
        "if write_fd != 2:\n"
        "    os.dup2(write_fd, 2)\n"
        "    os.close(write_fd)\n"
        "_supervisor_signals.close_standard_streams(protected=1)\n"
        "def opened(fd):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        return False\n"
        "    return True\n"
        "assert not opened(0), 'standard input was not released'\n"
        "assert not opened(2), 'standard error was not released'\n"
        "assert opened(1), 'the protected channel must stay open'\n"
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "closing standard streams must release every unprotected descriptor; "
        f"stderr={result.stderr!r}"
    )
