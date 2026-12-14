"""One execution deadline bounds every phase a configured timeout covers.

A Cuprum run samples one monotonic start before it spawns and carries it on the
execution bundle as ``started_at``. The post-exit boundary and the line-stream
collect both measure what is left of the budget by subtracting that start, so
they spend the *same* budget the setup already began spending. The exit wait did
not: it wrapped itself in a fresh relative ``execution.timeout``, restarting the
clock at the moment the spawn returned.

That refund is what this module pins. A run that has already spent most of its
budget before the exit wait begins must expire on the remainder, not on another
full timeout, and the configured timeout must still be what the public surface
reports.

The tests drive the production helpers rather than a model of them, and inject
the observation clock rather than reading a real one, so a passing run asserts
the arithmetic the shipped code performs. ``_deadline_for_collection`` is the
existing remainder function and is left untouched by this module: it is the
*reference* the exit wait must be brought into line with, and asserting it here
would only prove the half that was already correct.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import types
import typing as typ

import pytest

from cuprum._stdio_plan import _resolve_stdio
from cuprum._subprocess_deadline import (
    _deadline_for_collection,
    _wait_for_exit_code_within_timeout,
)
from cuprum._subprocess_spawn import _SubprocessExecution
from cuprum.sh import ExecutionContext, RunOutputOptions, SafeCmd

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation


class _ControlledProcess:
    """A process double whose exit is controlled by the test.

    ``wait()`` suspends until the test releases it, so a test can assert on the
    budget the wait was *given* without racing the child. It mirrors only the
    surface ``_wait_for_exit_code_within_timeout`` reaches: ``pid``,
    ``returncode``, ``wait()``, and the two signal methods the teardown uses.
    """

    def __init__(self) -> None:
        """Start running, with a pid and an unset exit code."""
        self.pid = 4242
        self.returncode: int | None = None
        self._released = asyncio.Event()
        self.wait_began = asyncio.Event()

    async def wait(self) -> int:
        """Suspend until the test releases the exit."""
        self.wait_began.set()
        await self._released.wait()
        return self.returncode if self.returncode is not None else -15

    def release(self, returncode: int = 0) -> None:
        """Record an exit and wake ``wait()``."""
        if self.returncode is None:
            self.returncode = returncode
        self._released.set()

    def terminate(self) -> None:
        """Record a SIGTERM exit."""
        if self.returncode is None:
            self.returncode = -15
        self._released.set()

    def kill(self) -> None:
        """Record a SIGKILL exit."""
        if self.returncode is None:
            self.returncode = -9
        self._released.set()


def _build_execution(
    *,
    timeout: float | None,
    started_at: float,
    clock: cabc.Callable[[], float],
) -> _SubprocessExecution:
    """Build the execution bundle the exit wait reads, with an injected clock."""
    observation = typ.cast(
        "_StageObservation",
        types.SimpleNamespace(
            monotonic_clock=clock,
            started_pid=None,
            emit=lambda *_args, **_kwargs: None,
        ),
    )
    cmd = typ.cast("SafeCmd", types.SimpleNamespace(argv=(), program="probe"))
    return _SubprocessExecution(
        cmd=cmd,
        ctx=ExecutionContext(),
        capture_stdout=None,
        capture_stderr=None,
        echo_stdout=False,
        echo_stderr=False,
        max_echo_line_bytes=None,
        sink_session=None,
        timeout=timeout,
        observation=observation,
        stdio=_resolve_stdio(None, RunOutputOptions(capture=False, echo=False)),
        started_at=started_at,
    )


def _run_exit_wait(
    process: _ControlledProcess,
    execution: _SubprocessExecution,
) -> tuple[BaseException | None, float]:
    """Drive the exit wait against *process* and report how it ended.

    Returns
    -------
    tuple[BaseException | None, float]
        The exception the wait raised (or ``None`` when the child was allowed
        to exit) together with the wall-clock seconds it took.
    """
    import time

    async def drive() -> BaseException | None:
        """Await the exit wait, returning rather than raising its failure."""
        try:
            await _wait_for_exit_code_within_timeout(
                typ.cast("asyncio.subprocess.Process", process), execution
            )
        except BaseException as error:  # ruff: ignore[blind-except] - the outcome is the result
            return error
        return None

    before = time.perf_counter()
    outcome = asyncio.run(drive())
    return outcome, time.perf_counter() - before


def test_exit_wait_spends_only_the_budget_the_run_has_left() -> None:
    """A run that already spent 0.9 of 1.0 s waits ~0.1 s, not another 1.0 s."""
    # The injected clock stands still, so the only elapsed time that can exist is
    # real time spent inside the wait. That makes the assertion about the
    # *budget handed to the scope* rather than about how fast this host is.
    elapsed = 0.9
    execution = _build_execution(
        timeout=1.0,
        started_at=0.0,
        clock=lambda: elapsed,
    )
    remaining = _deadline_for_collection(execution)
    assert remaining == pytest.approx(0.1), (
        f"the fixture must leave a positive remainder, got {remaining!r}"
    )

    process = _ControlledProcess()
    outcome, waited = _run_exit_wait(process, execution)

    assert isinstance(outcome, TimeoutError), (
        f"an exhausted remainder must expire, got {outcome!r}"
    )
    assert waited < 0.5, (
        "the exit wait restarted the full configured timeout: it ran "
        f"{waited:.3f}s against a {remaining:.3f}s remainder"
    )


def test_exit_wait_still_gets_the_whole_budget_when_nothing_is_spent() -> None:
    """A run whose start is now still receives the configured timeout."""
    now = 100.0
    execution = _build_execution(
        timeout=1.0,
        started_at=now,
        clock=lambda: now,
    )
    remaining = _deadline_for_collection(execution)
    assert remaining == pytest.approx(1.0), (
        f"an unspent budget must be the full timeout, got {remaining!r}"
    )

    process = _ControlledProcess()

    async def drive() -> tuple[BaseException | None, bool]:
        """Report whether the controlled child was allowed to exit unprompted."""
        task = asyncio.create_task(
            _wait_for_exit_code_within_timeout(
                typ.cast("asyncio.subprocess.Process", process), execution
            )
        )
        await process.wait_began.wait()
        process.release(0)
        try:
            await task
        except BaseException as error:  # ruff: ignore[blind-except] - the outcome is the result
            return error, False
        return None, True

    outcome, exited_cleanly = asyncio.run(drive())
    assert outcome is None, (
        f"a child that exits inside a full budget must not raise, got {outcome!r}"
    )
    assert exited_cleanly, "the child was released before the budget expired"


def test_exhausted_budget_expires_before_a_fresh_wait_is_started() -> None:
    """A budget already spent expires without waiting for a new child exit."""
    execution = _build_execution(
        timeout=1.0,
        started_at=0.0,
        clock=lambda: 5.0,
    )
    remaining = _deadline_for_collection(execution)
    assert remaining is not None, (
        "the fixture must configure a timeout, so a remainder exists"
    )
    assert remaining < 0, f"the fixture must exhaust the budget, got {remaining!r}"

    process = _ControlledProcess()
    outcome, waited = _run_exit_wait(process, execution)

    assert isinstance(outcome, TimeoutError), (
        f"an exhausted budget must expire, got {outcome!r}"
    )
    assert waited < 0.5, (
        f"an exhausted budget started a fresh wait, taking {waited:.3f}s"
    )


def test_configured_timeout_is_reported_rather_than_the_remainder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The expiry diagnostic names the configured timeout, not what was left."""
    execution = _build_execution(
        timeout=1.0,
        started_at=0.0,
        clock=lambda: 0.75,
    )
    process = _ControlledProcess()
    with caplog.at_level("WARNING", logger="cuprum.timeout"):
        outcome, _waited = _run_exit_wait(process, execution)

    assert isinstance(outcome, TimeoutError), (
        f"a 0.25 s remainder must expire, got {outcome!r}"
    )
    reported = [
        record.cuprum_timeout_s
        for record in caplog.records
        if hasattr(record, "cuprum_timeout_s")
    ]
    assert reported, f"no timeout diagnostic was emitted: {caplog.records!r}"
    assert all(value == pytest.approx(1.0) for value in reported), (
        f"the diagnostic reported a remaining duration instead of the "
        f"configured timeout: {reported!r}"
    )


def test_non_positive_timeout_keeps_its_deterministic_route() -> None:
    """A non-positive timeout still expires immediately and reports its mode."""
    execution = _build_execution(
        timeout=0.0,
        started_at=0.0,
        clock=lambda: 0.0,
    )
    process = _ControlledProcess()
    outcome, waited = _run_exit_wait(process, execution)

    assert isinstance(outcome, TimeoutError), (
        f"a zero timeout must expire, got {outcome!r}"
    )
    assert waited < 0.5, f"a zero timeout waited {waited:.3f}s"


def test_remainder_never_increases_as_the_clock_advances() -> None:
    """Advancing the monotonic clock can only shrink the remaining budget."""
    readings = [0.0, 0.25, 0.5, 0.75, 1.0, 1.5]
    execution = _build_execution(
        timeout=1.0,
        started_at=0.0,
        clock=lambda: readings[0],
    )
    remainders: list[float] = []
    for value in readings:
        execution = dc.replace(
            execution,
            observation=typ.cast(
                "_StageObservation",
                types.SimpleNamespace(
                    monotonic_clock=lambda v=value: v,
                    started_pid=None,
                    emit=lambda *_a, **_k: None,
                ),
            ),
        )
        remaining = _deadline_for_collection(execution)
        assert remaining is not None, (
            "a configured timeout must always yield a remainder"
        )
        remainders.append(remaining)

    assert remainders == sorted(remainders, reverse=True), (
        f"the remaining budget increased as time advanced: {remainders!r}"
    )
    assert remainders[0] > remainders[-1], (
        f"the fixture never actually spent any budget: {remainders!r}"
    )


def test_bundle_carries_no_wait_specific_budget_reset_field() -> None:
    """The bundle must not re-introduce a per-wait relative timeout.

    The correction is structural: one start reference governs every phase. A
    field that stores a *duration* for a particular wait would let a later
    caller restart the budget again, so this asserts the shape rather than a
    behaviour, and it fails the moment such a field is added.
    """
    execution = _build_execution(
        timeout=1.0,
        started_at=0.0,
        clock=lambda: 0.0,
    )
    duration_fields = {
        field.name
        for field in dc.fields(execution)
        if "remaining" in field.name
        or "budget" in field.name
        or "deadline" in field.name
    }
    assert not duration_fields, (
        "the execution bundle gained a per-wait budget field, which would let a "
        f"phase restart the run's deadline: {sorted(duration_fields)!r}"
    )
