"""Reap and failure-report contracts for the supervised-descendant policy.

The cases pin the command's single reap, the preserved kernel errors,
the setup-stage diagnostic, and the incomplete-cleanup reports.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import signal
import typing as typ

import pytest

from cuprum import _supervisor_process
from cuprum._supervisor_cleanup import (
    _Ledger,
    _reap,
)
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_process import (
    _log_final,
    terminate_supervised_process,
)
from cuprum._supervisor_protocol import _Failure, _Final, _Usage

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

    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        _log_final(4_000_004, final, 0)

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
        _log_final(4_000_005, None, -signal.SIGKILL)

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"the missing record must be reported; got {caplog.messages!r}"
    )
    assert "-9" in caplog.text, (
        "the record must name the supervisor status it observed; got "
        f"{caplog.messages!r}"
    )


class _StuckProcess:
    """A process double whose wait never completes."""

    pid = 4_000_006
    returncode: int | None = None

    def __init__(self) -> None:
        """Record the signals the teardown attempted."""
        self.terminated = False
        self.killed = False
        self.hard_killed = False

    def terminate(self) -> None:
        """Record the graceful request."""
        self.terminated = True

    def kill(self) -> None:
        """Record the forced request."""
        self.killed = True

    def hard_kill(self) -> None:
        """Record the last-resort kill of the supervisor itself."""
        self.hard_killed = True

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
            typ.cast("asyncio.subprocess.Process", process),
            0.0,
        )

    monkeypatch.setattr(_supervisor_process, "_SUPERVISED_CLEANUP_ALLOWANCE_S", 0.01)
    monkeypatch.setattr(_supervisor_process, "_FORCED_EXIT_WAIT_S", 0.01)
    with caplog.at_level(logging.WARNING, logger="cuprum._supervisor_process"):
        settled = asyncio.run(run_case())

    assert not settled, "a process that never settles cannot report success"
    assert process.terminated, "the teardown must request the graceful phase"
    assert process.killed, "the expired allowance must request the forced phase"
    assert process.hard_killed, "the final expiry must kill the supervisor itself"
    assert "cuprum.supervised_cleanup_allowance_expired" in caplog.text, (
        f"the expired allowance must be reported; got {caplog.messages!r}"
    )
