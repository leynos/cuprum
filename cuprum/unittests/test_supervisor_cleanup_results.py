"""Reap and failure-report contracts for the supervised-descendant policy.

The cases pin the command's single reap, the preserved kernel errors,
the setup-stage diagnostic, and the incomplete-cleanup reports.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
import math
import signal
import typing as typ

import pytest

from cuprum import _supervisor_teardown
from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
    report_supervised_final,
)
from cuprum._supervisor_cleanup import (
    _Ledger,
    _reap,
)
from cuprum._supervisor_errors import _SupervisedStatusMissingError
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_process import terminate_supervised_process
from cuprum._supervisor_protocol import _Failure, _Final, _Usage
from cuprum.events import GroupTeardownOutcome

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _EventDetails, _StageObservation
    from cuprum._supervisor_teardown import _SupervisedView

# ``signal.SIGKILL`` is Unix-only, and the module's constants and fakes use it
# at import or test time.
if not hasattr(signal, "SIGKILL"):
    pytest.skip(
        "the supervisor's cleanup mechanics need POSIX signals",
        allow_module_level=True,
    )


from cuprum.unittests._supervisor_cleanup_support import (
    _COMMAND_PID,
    _COMMAND_STATUS,
    _WORKER_PID,
    _FakeTree,
    _RecordingAsyncio,
)


def test_reap_records_the_command_once_and_reports_no_children() -> None:
    """The command's status and usage are taken once; an empty table ends the reap."""
    tree = _FakeTree(
        live={_WORKER_PID},
        statuses={_COMMAND_PID: _COMMAND_STATUS},
        graceful={},
    )
    ledger = _Ledger(command_pid=_COMMAND_PID)

    assert _reap(ledger, wait4=tree.wait4), (
        "a wait4 that ends with pid 0 must report that a live child remains"
    )
    tree.live.clear()
    assert not _reap(ledger, wait4=tree.wait4), (
        "ChildProcessError must report that no child remains"
    )
    assert ledger.status == _COMMAND_STATUS, "the command status must be recorded"
    assert ledger.usage is not None, "the command usage must be recorded"
    assert ledger.usage.max_rss_bytes == 10 * 1024, (
        "Linux ru_maxrss is KiB and the protocol normalizes it to bytes; got "
        f"{ledger.usage.max_rss_bytes!r}"
    )


def test_a_spawn_failure_keeps_the_kernel_error() -> None:
    """A missing command is still ``FileNotFoundError`` to the caller."""
    failure = _Failure(
        stage="spawn",
        errno=errno.ENOENT,
        message="missing",
    )

    with pytest.raises(FileNotFoundError) as excinfo:
        _raise_failure(failure, ("/no/such/command",))

    assert excinfo.value.filename == "/no/such/command", (
        "the error must name the command that could not be created"
    )


def test_a_permission_failure_keeps_its_error_class() -> None:
    """An executable the kernel refuses is still ``PermissionError``."""
    failure = _Failure(
        stage="spawn",
        errno=errno.EACCES,
        message="refused",
    )

    with pytest.raises(PermissionError):
        _raise_failure(failure, ("/no/such/command",))


def test_a_supervisor_setup_failure_names_the_stage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A subreaper or protocol failure is a supervision failure, not an errno."""
    failure = _Failure(
        stage="subreaper",
        errno=None,
        message="operation not permitted",
    )

    with pytest.raises(RuntimeError, match="subreaper"):
        _raise_failure(failure, ("/bin/true",))

    assert "cuprum.supervisor_unavailable" in caplog.text, (
        f"a setup refusal must be recorded; got {caplog.messages!r}"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("survivors", (9_001,), id="survivors"),
        pytest.param("signals_failed", (9_002,), id="signals-failed"),
        pytest.param("reap_failures", (9_003,), id="reap-failures"),
        pytest.param("budget_expired", True, id="budget-expired"),
    ],
)
def test_an_incomplete_cleanup_is_reported(
    field: str,
    value: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Any single cleanup diagnostic alone marks the cleanup incomplete."""
    final = dc.replace(
        _Final(
            status=0,
            exit_code=0,
            usage=_Usage(4096, 0.1, 0.2),
            survivors=(),
            signals_failed=(),
            reap_failures=(),
            budget_expired=False,
            elapsed_s=1.25,
        ),
        **{field: value},
    )

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        report_supervised_final(None, 4_000_004, final, 0)

    assert "cuprum._group_teardown" in {record.name for record in caplog.records}, (
        "the incomplete-cleanup record must use the documented teardown logger; "
        f"got {[record.name for record in caplog.records]!r}"
    )
    assert "cuprum.supervised_cleanup_incomplete" in caplog.text, (
        f"a cleanup diagnostic alone must be reported; got {caplog.messages!r}"
    )
    assert "4000004" in caplog.text, (
        f"the record must name the command; got {caplog.messages!r}"
    )
    if field == "survivors":
        assert "9001" in caplog.text, (
            f"the record must name the survivor; got {caplog.messages!r}"
        )


def test_a_clean_final_record_produces_no_incomplete_report(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clean final record logs nothing and emits no incomplete-cleanup event."""
    final = _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=(),
        signals_failed=(),
        reap_failures=(),
        budget_expired=False,
        elapsed_s=0.25,
    )
    recorder = _RecordingObservation()
    observation = typ.cast("_StageObservation", recorder)

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        report_supervised_final(observation, 4_000_004, final, 0)

    assert not caplog.records, (
        f"a clean cleanup must not log an incomplete record; got {caplog.messages!r}"
    )
    assert not recorder.events, (
        f"a clean cleanup must not emit a group_teardown event; got {recorder.events!r}"
    )


def test_a_missing_final_record_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that sends no final record is distinguished from a clean run."""
    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        report_supervised_final(None, 4_000_005, None, -signal.SIGKILL)

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"the missing record must be reported; got {caplog.messages!r}"
    )
    assert all(record.name == "cuprum._group_teardown" for record in caplog.records), (
        "the record must come from the logger that emits it; got "
        f"{[record.name for record in caplog.records]!r}"
    )
    assert "-9" in caplog.text, (
        "the record must name the supervisor status it observed; got "
        f"{caplog.messages!r}"
    )


class _StuckProcess:
    """A supervised process double whose wait never completes."""

    pid = 4_000_006
    returncode: int | None = None
    cleanup_task = None
    cleanup_allowance = 5.0
    allowance_expired = False
    observation = None

    def __init__(self) -> None:
        """Record the signals the teardown attempted."""
        self.terminated = False
        self.killed = False
        self.hard_killed = False
        self.marks: list[tuple[bool, bool]] = []

    def start_cleanup(self) -> None:
        """Keep the absent cleanup task this double models."""

    def terminate(self) -> None:
        """Record the graceful request."""
        self.terminated = True

    def kill(self) -> None:
        """Record the forced request."""
        self.killed = True

    def hard_kill(self) -> None:
        """Record the last-resort kill of the supervisor itself."""
        self.hard_killed = True

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record the cleanup marks the teardown applies."""
        self.marks.append((incomplete, allowance_expired))

    async def wait(self) -> int:
        """Never complete, so the bounded waits must expire."""
        await asyncio.sleep(3600)
        return 0


def test_an_allowance_expiry_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that outlives its allowance is force-killed and reported."""
    process = _StuckProcess()

    async def run_case() -> bool:
        """Run the teardown against a process that never settles."""
        return await terminate_supervised_process(
            typ.cast("_SupervisedView", process),
            0.0,
        )

    monkeypatch.setattr(_supervisor_teardown, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.01)
    monkeypatch.setattr(_supervisor_teardown, "_FORCED_EXIT_WAIT_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        settled = asyncio.run(run_case())

    assert not settled, "a process that never settles cannot report success"
    assert process.terminated, "the teardown must request the graceful phase"
    assert process.killed, "the expired allowance must request the forced phase"
    assert process.hard_killed, "the final expiry must kill the supervisor itself"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        f"the expired allowance must be reported; got {caplog.messages!r}"
    )
    assert all(record.name == "cuprum._group_teardown" for record in caplog.records), (
        "the expiry record must come from the logger that emits it; got "
        f"{[record.name for record in caplog.records]!r}"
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


@dc.dataclass(slots=True)
class _RecordingObservation:
    """Capture the execution events a reporter emits."""

    events: list[tuple[str, _EventDetails]] = dc.field(default_factory=list)

    def emit(self, phase: str, details: _EventDetails) -> None:
        """Record one emitted event and its details."""
        self.events.append((phase, details))


def test_supervised_cleanup_outcomes_are_published_as_events() -> None:
    """Each supervised cleanup outcome reaches the observe-event channel."""
    final = _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=(9_001,),
        signals_failed=(),
        reap_failures=(),
        budget_expired=False,
        elapsed_s=1.25,
    )
    recorder = _RecordingObservation()
    observation = typ.cast("_StageObservation", recorder)

    report_supervised_final(observation, 4_000_006, final, 0)
    report_supervised_final(observation, 4_000_007, None, -signal.SIGKILL)
    report_supervised_cleanup(
        observation,
        SupervisedCleanupReport.allowance_expired(4_000_008, allowance_s=2.0),
    )
    report_supervised_cleanup(
        observation,
        SupervisedCleanupReport.reclaim_failed(4_000_009),
    )

    outcomes = [details.group_outcome for _, details in recorder.events]
    assert outcomes == [
        GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE,
        GroupTeardownOutcome.SUPERVISED_RECORD_MISSING,
        GroupTeardownOutcome.SUPERVISED_ALLOWANCE_EXPIRED,
        GroupTeardownOutcome.SUPERVISED_RECLAIM_FAILED,
    ], f"every supervised outcome must be published; got {outcomes!r}"
    assert all(phase == "group_teardown" for phase, _ in recorder.events), (
        "supervised outcomes must share the group_teardown event"
    )
    incomplete = recorder.events[0][1]
    assert incomplete.settle_s == pytest.approx(1.25), (
        f"the measured cleanup duration must ride along; got {incomplete!r}"
    )
    assert incomplete.owns_group is False, (
        "supervised cleanup signals direct children, not a group"
    )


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
