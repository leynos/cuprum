"""Stream settlement and drain-bound contracts.

These cases pin the work and EOF windows of the post-exit drain, the
late-work judgement, and the capture finalization a late IO check
performs before reporting its timeout.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import time
import types
import typing as typ

import pytest

from cuprum._subprocess_stream_wait import _apply_drain_transition

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._line_callbacks import _LineActivity
from cuprum._stream_capture_finalize import (
    _finalize_captures_and_raise_if_io_finished_late,
    _LateIoFinalization,
)
from cuprum._stream_late_io import _late_io_after_drain
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_deadline import (
    _drain_bound,
    _DrainState,
)
from cuprum._subprocess_timeout import _SubprocessTimeoutError
from cuprum._supervisor_teardown import settle_supervised_cleanup
from cuprum.unittests._stream_contract_support import (
    _active_activity,
    _DrainCase,
    _empty_tasks,
)
from cuprum.unittests._supervisor_review_support import (
    _posix_only,
)


def test_supervised_settlement_survives_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation waits for settlement instead of interrupting it."""
    started = asyncio.Event()
    release = asyncio.Event()
    completed: list[bool] = []

    class _Process:
        """A supervised wrapper double whose settlement waits for the test."""

        cleanup_task = None
        cleanup_allowance = 30.0
        allowance_expired = False
        cleanup_incomplete = False
        observation = None

        def hard_kill(self) -> None:
            """Accept the last-resort kill, which this case never needs."""

    async def settle_parked(
        _process: object, *, clock: cabc.Callable[[], float]
    ) -> None:
        """Park the settlement, absorbing the cancellation the shield holds."""
        started.set()
        await release.wait()
        completed.append(True)

    async def run_case() -> None:
        """Cancel the waiter while its settlement is in flight."""
        task = asyncio.create_task(
            settle_supervised_cleanup(
                typ.cast("asyncio.subprocess.Process", _Process()), clock=time.monotonic
            )
        )
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), (
            "the shield must keep the settlement running after a cancellation"
        )
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(
        "cuprum._supervisor_teardown.settle_cleanup",
        settle_parked,
    )
    asyncio.run(run_case())

    assert completed, "cancellation must not skip the settlement it interrupted"


pytestmark = _posix_only


@dc.dataclass(frozen=True, slots=True)
class _BoundCase:
    """One drain-bound arrangement and the classification it must select."""

    timeout: float | None
    clock: float
    unproven: bool
    expected: float
    preserve: bool


def _assert_drain_bound(case: _BoundCase) -> None:
    """Assert the bound and expiry classification one drain state selects."""
    execution = types.SimpleNamespace(
        timeout=case.timeout,
        started_at=100.0,
        on_line=None,
        line_activity=None,
        observation=types.SimpleNamespace(monotonic_clock=lambda: case.clock),
    )
    state = _DrainState(
        unproven=case.unproven,
        work_started=100.0 if case.unproven else 0.0,
        clock=lambda: case.clock,
        writer=_WriterCompletion(finished_at=0.0),
        activity=execution.line_activity,
    )

    decision = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )
    bound, got_preserve = decision.bound, decision.preserve
    _apply_drain_transition(state, decision)

    assert bound == pytest.approx(case.expected), (
        f"the drain bound was wrong; got {bound!r}"
    )
    assert got_preserve is case.preserve, "the bound's expiry classification was wrong"


@pytest.mark.parametrize(
    "case",
    [
        _BoundCase(
            timeout=None,
            clock=105.0,
            unproven=True,
            expected=2.0,
            preserve=True,
        ),
        _BoundCase(
            timeout=10.0,
            clock=105.0,
            unproven=False,
            expected=5.0,
            preserve=False,
        ),
        _BoundCase(
            timeout=10.0,
            clock=115.0,
            unproven=False,
            expected=-5.0,
            preserve=False,
        ),
    ],
    ids=["unproven-eof", "proven-deadline", "expired-direct"],
)
def test_the_drain_bound_matches_its_cleanup_state(case: _BoundCase) -> None:
    """The bound and expiry classification follow the cleanup state."""
    _assert_drain_bound(case)


def test_late_line_activity_after_the_drain_is_reported() -> None:
    """A callback finishing after the deadline is late after the drain too."""
    late = _LineActivity()
    late.begin()
    late.end(lambda: 115.0)
    on_time = _LineActivity()
    on_time.begin()
    on_time.end(lambda: 105.0)

    def execution(activity: _LineActivity) -> types.SimpleNamespace:
        """Return a supervised execution whose deadline is at 110."""
        return types.SimpleNamespace(
            supervises_descendants=True,
            timeout=10.0,
            started_at=100.0,
            on_line=object(),
            line_activity=activity,
        )

    writer = _WriterCompletion(finished_at=0.0)

    assert _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution(late)),
        writer,
    ), "a callback finishing at 115 is late for a deadline at 110"
    assert not _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution(on_time)),
        writer,
    ), "a callback finishing at 105 is not late for a deadline at 110"


@pytest.mark.parametrize(
    "case",
    [
        _DrainCase(timeout=10.0, clock=103.0, busy=True, expected=7.0, preserve=False),
        _DrainCase(timeout=10.0, clock=103.0, busy=False, expected=2.0, preserve=True),
        _DrainCase(timeout=None, clock=103.0, busy=True, expected=2.0, preserve=False),
        _DrainCase(timeout=None, clock=103.0, busy=False, expected=2.0, preserve=True),
    ],
    ids=[
        "deadline-callback",
        "deadline-eof",
        "no-timeout-callback",
        "no-timeout-eof",
    ],
)
def test_drain_bound_separates_work_from_eof(case: _DrainCase) -> None:
    """Active work keeps its window; settled work gets only the EOF window."""
    execution = types.SimpleNamespace(
        timeout=case.timeout,
        started_at=100.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: case.clock),
        on_line=object() if case.busy else None,
        line_activity=_active_activity() if case.busy else _LineActivity(),
    )
    state = _DrainState(
        unproven=True,
        work_started=100.0,
        clock=lambda: case.clock,
        writer=_WriterCompletion(finished_at=0.0),
        activity=execution.line_activity,
    )

    decision = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _empty_tasks(),
        state,
    )
    bound, preserve = decision.bound, decision.preserve
    _apply_drain_transition(state, decision)

    assert bound == pytest.approx(case.expected), (
        f"the drain bound was wrong; got {bound!r}"
    )
    assert preserve is case.preserve, "the bound's expiry classification was wrong"


@pytest.mark.parametrize("timeout", [10.0, None], ids=["deadline", "no-deadline"])
def test_cancelled_line_activity_counts_as_late(timeout: float | None) -> None:
    """A callback cancelled by the drain did not finish its work."""
    activity = _LineActivity()
    activity.begin()
    activity.cancel()
    execution = types.SimpleNamespace(
        supervises_descendants=True,
        timeout=timeout,
        started_at=100.0,
        on_line=object(),
        line_activity=activity,
    )

    assert _late_io_after_drain(
        typ.cast("_SubprocessExecution", execution),
        _WriterCompletion(finished_at=0.0),
    ), "a cancelled callback must not count as completed work"


def _assert_late_timeout_reported(
    emitted: list[tuple[str, object]],
    caplog: pytest.LogCaptureFixture,
    expected: tuple[int, float],
) -> None:
    """Assert one timeout event and log record describe *expected*."""
    pid, timeout = expected
    events = [details for phase, details in emitted if phase == "timeout"]
    assert len(events) == 1, f"one timeout event must be emitted; got {emitted!r}"
    details = typ.cast("typ.Any", events[0])
    assert (details.pid, details.timeout_s, details.timeout_mode) == (
        pid,
        timeout,
        "elapsed_deadline",
    ), f"the timeout event must name the expiry; got {details!r}"
    records = [record for record in caplog.records if record.name == "cuprum.timeout"]
    assert len(records) == 1, f"one timeout record must be logged; got {records!r}"
    fields = vars(records[0])
    assert (
        fields["cuprum_pid"],
        fields["cuprum_timeout_s"],
        fields["cuprum_timeout_mode"],
    ) == (pid, timeout, "elapsed_deadline"), (
        f"the timeout record must describe the expiry; got {fields!r}"
    )


def test_late_io_finalizes_captures_before_raising(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A late-I/O timeout finalizes captures and reports its expiry once."""
    late = _LineActivity()
    late.begin()
    late.end(lambda: 115.0)
    emitted: list[tuple[str, object]] = []

    def record_emit(phase: str, details: object) -> None:
        """Record one observe event."""
        emitted.append((phase, details))

    execution = types.SimpleNamespace(
        supervises_descendants=True,
        timeout=10.0,
        started_at=100.0,
        on_line=object(),
        line_activity=late,
        observation=types.SimpleNamespace(
            monotonic_clock=lambda: 111.0,
            started_pid=4242,
            emit=record_emit,
        ),
    )
    drains = (
        types.SimpleNamespace(payload="out"),
        types.SimpleNamespace(payload="err"),
    )
    finalized: list[object] = []

    async def record_finalize(
        drains_argument: object,
        captures_argument: object,
    ) -> None:
        """Record the finalization call."""
        await asyncio.sleep(0)
        finalized.append((drains_argument, captures_argument))

    monkeypatch.setattr(
        "cuprum._stream_capture_finalize._finalize_capture_handles",
        record_finalize,
    )

    def unexpected_clock() -> float:
        """Fail if finalization causes a fresh exit-time read."""
        msg = "finalization must not replace the recorded exit instant"
        raise AssertionError(msg)

    monkeypatch.setattr(
        "cuprum._subprocess_timeout.time.perf_counter",
        unexpected_clock,
    )

    with (
        caplog.at_level(logging.WARNING, logger="cuprum.timeout"),
        pytest.raises(_SubprocessTimeoutError) as exc_info,
    ):
        asyncio.run(
            _finalize_captures_and_raise_if_io_finished_late(
                _LateIoFinalization(
                    typ.cast("_SubprocessExecution", execution),
                    _WriterCompletion(finished_at=0.0),
                    typ.cast("_DrainPair", drains),
                    (None, None),
                    exited_at=107.25,
                )
            )
        )

    assert finalized, "capture handles must be finalized before the timeout"
    assert exc_info.value.exited_at == pytest.approx(107.25), (
        "the late-I/O timeout must preserve the recorded exit timestamp; got "
        f"{exc_info.value.exited_at!r}"
    )
    _assert_late_timeout_reported(emitted, caplog, (4242, 10.0))
