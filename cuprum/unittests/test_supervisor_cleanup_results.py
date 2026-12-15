"""Reap and failure-report contracts for the supervised-descendant policy.

The cases pin the command's single reap, the preserved kernel errors,
the setup-stage diagnostic, and the incomplete-cleanup reports.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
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


def test_an_incomplete_cleanup_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A final record that names survivors is logged rather than treated as success."""
    final = _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=(9_001,),
        signals_failed=(9_002,),
        reap_failures=(9_003,),
        budget_expired=True,
        elapsed_s=1.25,
    )

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        report_supervised_final(None, 4_000_004, final, 0)

    assert "cuprum._group_teardown" in {record.name for record in caplog.records}, (
        "the incomplete-cleanup record must use the documented teardown logger; "
        f"got {[record.name for record in caplog.records]!r}"
    )
    assert "cuprum.supervised_cleanup_incomplete" in caplog.text, (
        f"a cleanup that left descendants must be reported; got {caplog.messages!r}"
    )
    assert "9001" in caplog.text, (
        f"the record must name the survivor; got {caplog.messages!r}"
    )
    assert "4000004" in caplog.text, (
        f"the record must name the command; got {caplog.messages!r}"
    )


def test_a_missing_final_record_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that sends no final record is distinguished from a clean run."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        report_supervised_final(None, 4_000_005, None, -signal.SIGKILL)

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"the missing record must be reported; got {caplog.messages!r}"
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
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        settled = asyncio.run(run_case())

    assert not settled, "a process that never settles cannot report success"
    assert process.terminated, "the teardown must request the graceful phase"
    assert process.killed, "the expired allowance must request the forced phase"
    assert process.hard_killed, "the final expiry must kill the supervisor itself"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        f"the expired allowance must be reported; got {caplog.messages!r}"
    )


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
