"""Teardown status errors and remaining-allowance contracts."""

from __future__ import annotations

import asyncio
import math
import signal
import typing as typ

import pytest

from cuprum import _supervisor_teardown
from cuprum._supervisor_errors import _SupervisedStatusMissingError
from cuprum._supervisor_process import terminate_supervised_process
from cuprum.events import GroupTeardownOutcome
from cuprum.unittests._supervisor_cleanup_support import _RecordingAsyncio

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._supervisor_teardown import _SupervisedView

if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


class _UnsettleableProcess:
    """A supervised process double whose cleanup task never completes."""

    pid = 4_000_010
    returncode: int | None = None
    observation = None
    cleanup_allowance = 2.0
    allowance_expired = False

    def __init__(self) -> None:
        """Start with no task; it is created on the running loop below."""
        self.task: asyncio.Task[None] | None = None

    @property
    def cleanup_task(self) -> asyncio.Task[None]:
        """A settlement task that parks for ever on this loop."""
        if self.task is None:
            self.task = asyncio.ensure_future(asyncio.sleep(3600))
        return self.task

    def start_cleanup(self) -> None:
        """Let the cleanup task property park its task when first read."""

    def kill(self) -> None:
        """Accept the forced request; the task stays parked on purpose."""

    def hard_kill(self) -> None:
        """Accept the last-resort kill."""

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Accept the cleanup marks."""


class _LateStatusErrorProcess:
    """A process whose status error arrives after most of the allowance."""

    pid = 4_000_007
    returncode: int | None = None
    observation = None
    allowance_expired: bool = False

    def __init__(self, delay_s: float) -> None:
        """Wait *delay_s* before raising the missing-status error."""
        self._delay_s = delay_s

    @property
    def cleanup_allowance(self) -> float:
        """The run's full cleanup allowance."""
        return 1.0

    @property
    def cleanup_task(self) -> None:
        """No cleanup task: the settlement is reached through the wait."""
        return None

    def start_cleanup(self) -> None:
        """Keep the cleanup task the case models."""

    def terminate(self) -> None:
        """Accept the graceful request."""

    def kill(self) -> None:
        """Accept the forced request."""

    def hard_kill(self) -> None:
        """Accept the last-resort kill."""

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Accept the cleanup marks."""

    async def wait(self) -> int:
        """Spend the delay, then report the status as missing."""
        await asyncio.sleep(self._delay_s)
        raise _SupervisedStatusMissingError


class _ForcedWaitStatusErrorProcess(_LateStatusErrorProcess):
    """A process that outlives the graceful wait, then loses its status.

    The graceful wait must expire so control reaches the forced-kill branch,
    and the forced wait must then raise the status error. Both waits are what
    spend the run's allowance before any settlement is reached.
    """

    def __init__(self, graceful_s: float, forced_s: float) -> None:
        """Spend *graceful_s* before the timeout, then *forced_s* before raising."""
        super().__init__(forced_s)
        self._graceful_s = graceful_s
        self.waits = 0

    async def wait(self) -> int:
        """Time out the graceful wait, then raise from the forced wait."""
        self.waits += 1
        if self.waits == 1:
            await asyncio.sleep(self._graceful_s)
            raise TimeoutError
        await asyncio.sleep(self._delay_s)
        raise _SupervisedStatusMissingError


class _StuckForcedWaitStatusProcess(_ForcedWaitStatusErrorProcess):
    """A forced-wait status error whose cleanup settlement never settles."""

    def __init__(self, graceful_s: float, forced_s: float) -> None:
        """Start with no cleanup task; one is made on the running loop."""
        super().__init__(graceful_s, forced_s)
        self.task: asyncio.Task[None] | None = None
        self.marks: list[tuple[bool, bool]] = []

    @property
    def cleanup_task(self) -> asyncio.Task[None]:
        """A cleanup settlement task that parks for ever."""
        if self.task is None:
            self.task = asyncio.ensure_future(asyncio.sleep(3600))
        return self.task

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record the cleanup marks the teardown applies."""
        self.marks.append((incomplete, allowance_expired))


def test_a_lost_status_during_the_forced_wait_stays_within_the_teardown_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Escalation after a late status error must stay inside the whole bound.

    The graceful wait consumes the allowance, and the forced wait raises after
    losing the status. The settlement's escalation then draws on what remains
    of the whole teardown's documented bound instead of adding two fresh
    one-second waits.
    """
    allowance = 0.1
    forced_wait = 0.05
    monkeypatch.setattr(
        _supervisor_teardown,
        "_SUPERVISED_CLEANUP_ALLOWANCE_S",
        allowance,
    )
    monkeypatch.setattr(
        _supervisor_teardown,
        "_FORCED_EXIT_WAIT_S",
        forced_wait,
    )
    process = _StuckForcedWaitStatusProcess(graceful_s=0.1, forced_s=0.02)
    bound = allowance + 2 * forced_wait
    waits: list[float | None] = []
    monkeypatch.setattr(_supervisor_teardown, "asyncio", _RecordingAsyncio(waits))

    async def run_case() -> tuple[bool, float]:
        """Run the teardown against the stuck process and time it."""
        started = asyncio.get_running_loop().time()
        try:
            settled = await terminate_supervised_process(
                typ.cast("_SupervisedView", process),
                0.0,
            )
            return settled, asyncio.get_running_loop().time() - started
        finally:
            task = process.task
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    settled, elapsed = asyncio.run(run_case())

    assert not settled, "a lost status must not report a settled teardown"
    assert any(expired for _incomplete, expired in process.marks), (
        f"the escalation must record an expired allowance; got {process.marks!r}"
    )
    assert waits, "the teardown must await with wait_for budgets"
    final_wait = waits[-1]
    assert final_wait is not None, (
        f"the final escalation must carry a budget; got {waits!r}"
    )
    assert final_wait < forced_wait, (
        "the final escalation wait must draw on what remains of the teardown "
        f"budget, not a fresh {forced_wait}s wait; got {final_wait!r} in {waits!r}"
    )
    assert elapsed <= bound + 0.1, (
        "the whole teardown, including escalation, must stay inside its "
        f"documented {bound:.2f}s bound; took {elapsed:.3f}s"
    )


def test_a_forced_wait_status_error_settles_on_the_remaining_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settlement after the forced wait also draws on the run's remainder.

    The forced-wait branch is reached only after the graceful wait has already
    spent the whole allowance, so a settlement that started a fresh one would
    run the teardown to twice the documented bound — the same defect the
    graceful branch was fixed for, in the branch that has even less time left.
    The call must still happen, so a supervisor that is genuinely settled is
    not skipped; it simply gets no new budget.
    """
    monkeypatch.setattr(_supervisor_teardown, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.3)
    process = _ForcedWaitStatusErrorProcess(graceful_s=0.3, forced_s=0.02)
    seen: list[float | None] = []

    async def record_remaining(
        _supervised: object,
        *,
        remaining: float | None = None,
        teardown_deadline: float | None = None,
        clock: cabc.Callable[[], float],
    ) -> None:
        """Record what the settlement was given."""
        assert teardown_deadline is not None, (
            "the settlement must receive the whole teardown's deadline"
        )
        seen.append(remaining)
        await asyncio.sleep(0)

    monkeypatch.setattr(_supervisor_teardown, "_settle_cleanup", record_remaining)
    settled = asyncio.run(
        terminate_supervised_process(typ.cast("_SupervisedView", process), 0.0)
    )

    assert not settled, "a missing status is not a settled teardown"
    assert seen, "the forced wait's status error must reach the settlement"
    assert seen[0] is not None, (
        "the forced-wait settlement must be bounded by the run's remainder, "
        "not handed the full allowance again"
    )
    assert math.isclose(seen[0], 0.0, rel_tol=0.0, abs_tol=0.0), (
        "the allowance is spent, so the remainder must be exactly zero; got "
        f"{seen[0]!r}"
    )


def test_a_late_status_error_settles_on_the_remaining_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settlement after a late status error draws on the run's remainder.

    CodeRabbit's interleaving: the supervisor closes its channel late and stays
    alive, so the graceful wait spends nearly the whole allowance before the
    status error arrives. A settlement that then started a full second
    allowance would run the teardown to about twice the documented bound.
    """
    monkeypatch.setattr(_supervisor_teardown, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.3)
    # The process spends most of the allowance before raising, leaving a small
    # remainder that the settlement must respect.
    process = _LateStatusErrorProcess(delay_s=0.28)
    seen: list[float] = []

    async def record_remaining(
        _supervised: object,
        *,
        remaining: float | None = None,
        teardown_deadline: float | None = None,
        clock: cabc.Callable[[], float],
    ) -> None:
        """Record what the settlement was given."""
        assert teardown_deadline is not None, (
            "the settlement must receive the whole teardown's deadline"
        )
        seen.append(remaining if remaining is not None else -1.0)
        await asyncio.sleep(0)

    monkeypatch.setattr(_supervisor_teardown, "_settle_cleanup", record_remaining)
    settled = asyncio.run(
        terminate_supervised_process(typ.cast("_SupervisedView", process), 0.0)
    )

    assert not settled, "a missing status is not a settled teardown"
    assert seen, "the late status error must reach the settlement"
    assert 0.0 <= seen[0] <= 0.05, (
        "the settlement must get the run's true remainder, about 0.02, not a "
        f"fresh allowance; got {seen[0]!r}"
    )


def test_the_expiry_event_reports_the_runs_allowance_not_the_remainder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported allowance is the run's, not the narrowed wait.

    The forced-wait branch reaches the settlement after the graceful wait has
    spent the allowance, so it hands over a remainder that is normally zero.
    Reporting that remainder would tell an operator the allowance was `0.0 s`
    when the run actually documented two. This drives the settlement itself,
    because that is where the expiry is observed and reported.
    """
    monkeypatch.setattr(
        "cuprum._supervisor_teardown._SUPERVISED_CLEANUP_ALLOWANCE_S",
        0.01,
    )
    published: list[typ.Any] = []

    def capture(_observation: object, report: object) -> None:
        """Record the allowance each cleanup report carries."""
        published.append(report)

    monkeypatch.setattr(_supervisor_teardown, "report_supervised_cleanup", capture)
    process = _UnsettleableProcess()

    async def settle() -> None:
        """Settle with the zero remainder the forced branch passes."""
        try:
            await _supervisor_teardown._settle_cleanup(
                typ.cast("_SupervisedView", process),
                remaining=0.0,
                clock=asyncio.get_running_loop().time,
            )
        finally:
            task = process.task
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(settle())

    expired = [
        report
        for report in published
        if report.outcome is GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED
    ]
    assert expired, (
        f"the expiry must be reported; got {[r.outcome for r in published]!r}"
    )
    reported = expired[0].allowance_s
    assert reported is not None, (
        "the expiry must carry an allowance figure; got no value"
    )
    assert reported == process.cleanup_allowance, (
        "the expiry must report the run's declared allowance, not a patched "
        f"module constant or the narrowed remainder; got {reported!r}"
    )
