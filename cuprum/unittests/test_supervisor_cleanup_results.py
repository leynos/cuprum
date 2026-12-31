"""Reap and failure-report contracts for supervised descendants."""

from __future__ import annotations

import dataclasses as dc
import errno
import logging
import signal
import typing as typ

import pytest

from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    deliver_supervised_reports,
    report_supervised_cleanup,
    report_supervised_final,
)
from cuprum._supervisor_cleanup import _Ledger, _reap
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_protocol import _Failure, _Final, _Usage
from cuprum.events import GroupTeardownOutcome

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _EventDetails, _StageObservation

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
        close_errnos=(errno.EIO,),
    )

    with pytest.raises(FileNotFoundError) as excinfo:
        _raise_failure(failure, ("/no/such/command",))

    assert f"supervisor close_errnos=({errno.EIO},)" in excinfo.value.__notes__, (
        "a descriptor failure must accompany the original spawn error"
    )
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
        deliver_supervised_reports(None, report_supervised_final(4_000_004, final, 0))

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
        deliver_supervised_reports(
            observation, report_supervised_final(4_000_004, final, 0)
        )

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
        deliver_supervised_reports(
            None, report_supervised_final(4_000_005, None, -signal.SIGKILL)
        )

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


@dc.dataclass(slots=True)
class _RecordingObservation:
    """Capture the execution events a reporter emits."""

    events: list[tuple[str, _EventDetails]] = dc.field(default_factory=list)

    def emit(self, phase: str, details: _EventDetails) -> None:
        """Record one emitted event and its details."""
        self.events.append((phase, details))


def test_cleanup_event_survives_a_raising_warning_handler() -> None:
    """A broken warning handler must not prevent the cleanup metric."""

    def fail_warning(_reports: object) -> None:
        """Fail the injected warning adapter after event publication."""
        message = "handler"
        raise RuntimeError(message)

    recorder = _RecordingObservation()
    with pytest.raises(RuntimeError, match="handler"):
        deliver_supervised_reports(
            typ.cast("_StageObservation", recorder),
            report_supervised_cleanup(
                SupervisedCleanupReport.reclaim_failed(4_000_009)
            ),
            warn=fail_warning,
        )
    events = [(phase, event.group_outcome) for phase, event in recorder.events]
    assert events == [
        ("group_teardown", GroupTeardownOutcome.SUPERVISED_RECLAIM_FAILED)
    ], f"expected one reclaim event despite logging failure, got {events!r}"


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

    deliver_supervised_reports(
        observation, report_supervised_final(4_000_006, final, 0)
    )
    deliver_supervised_reports(
        observation, report_supervised_final(4_000_007, None, -signal.SIGKILL)
    )
    deliver_supervised_reports(
        observation,
        report_supervised_cleanup(
            SupervisedCleanupReport.allowance_expired(4_000_008, allowance_s=2.0)
        ),
    )
    deliver_supervised_reports(
        observation,
        report_supervised_cleanup(SupervisedCleanupReport.reclaim_failed(4_000_009)),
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


def test_signal_setup_failure_reaches_host_before_spawn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exhausted descriptor table must not become an unexplained EOF."""
    import asyncio
    import socket
    from unittest import mock

    from cuprum import _supervisor_runtime as runtime
    from cuprum import _supervisor_startup as startup
    from cuprum import _supervisor_supervision as supervision
    from cuprum._supervisor_channel import _AsyncFrameReader
    from cuprum._supervisor_protocol import decode_record

    host, child = socket.socketpair()
    with (
        host,
        child,
        mock.patch.object(startup, "_prepare_run"),
        mock.patch.object(
            supervision,
            "install_signal_handlers",
            side_effect=OSError(errno.EMFILE, "wake pipe"),
        ),
        mock.patch.object(supervision, "_spawn_command") as spawn,
    ):
        host.settimeout(0.0)
        status = runtime.main([
            "--descriptor-fd=99",
            f"--control-fd={child.detach()}",
        ])
        spawn.assert_not_called()
        assert status == 70, f"setup failure must stop the supervisor: {status}"
        message = asyncio.run(_AsyncFrameReader(host).next_message())
    assert message is not None, "the host received EOF instead of a setup failure"
    failure = decode_record(message)
    assert isinstance(failure, _Failure), f"expected failure: {failure!r}"
    assert failure.is_pre_command, (
        f"the record must confirm no command started: {failure!r}"
    )
    with pytest.raises(RuntimeError, match="wake pipe"):
        _raise_failure(failure, ("probe",))
    assert f"stage=signals errno={errno.EMFILE}" in caplog.text, caplog.text
