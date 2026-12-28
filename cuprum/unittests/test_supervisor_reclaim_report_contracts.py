"""Reports for supervisors that fail during startup or reclaim."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import logging
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import socket

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum import TimeoutExpired
from cuprum._supervisor_protocol import encode_frame
from cuprum._supervisor_reclaim import _ReclaimContext
from cuprum._supervisor_spawn import spawn_supervised_process
from cuprum.unittests._supervisor_reclaim_report_support import (
    _reclaim_and_report,
)
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _SUPERVISOR_PID,
    _EmptyChannelReader,
    _FailureRecordReader,
    _posix_only,
    _ReapedDelegate,
    _spawn_config,
    _StartedThenEndReader,
)

pytestmark = _posix_only


class _ReclaimSupervisorDelegate:
    """A supervisor delegate that has already been reaped."""

    pid = _SUPERVISOR_PID
    stdin = None
    stdout = None
    stderr = None

    def close_output_transports(self) -> None:
        """Accept the failed-startup stdio release."""

    def kill(self) -> None:
        """Accept a forced kill that is never needed."""

    async def wait(self) -> int:
        """Report the supervisor's own status at once."""
        await asyncio.sleep(0)
        return 0


def _frame_started(pid: int) -> bytes:
    """Encode a started record naming *pid*."""
    return encode_frame({"type": "started", "pid": pid})


def _frame_pre_command_failure() -> bytes:
    """Encode a spawn-stage failure, which confirms no command existed."""
    return encode_frame({
        "type": "error",
        "stage": "spawn",
        "errno": errno.ENOENT,
        "message": "no such file or directory",
        "filename": None,
    })


def _patch_supervisor_start(
    monkeypatch: pytest.MonkeyPatch,
    parent: socket.socket,
) -> None:
    """Make the production spawn path use *parent* and a reaped supervisor."""

    async def start(
        _config: object, *, inherited_environment: object
    ) -> tuple[object, socket.socket]:
        """Return a delegate whose supervisor has already been reaped."""
        await asyncio.sleep(0)
        parent.settimeout(0.0)
        return _ReclaimSupervisorDelegate(), parent

    monkeypatch.setattr("cuprum._supervisor_spawn._start_with_deadline", start)


@_posix_only
def test_a_pre_command_failure_reclaims_without_a_missing_record(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A confirmed pre-command failure keeps its error and reports no gap.

    The production spawn path reads the supervisor's failure record, records
    that no command could exist, and reclaims the supervisor. Reporting must
    suppress the missing-record warning because there is no subtree whose
    cleanup could be unproven, and the caller's own ``FileNotFoundError`` must
    reach it unchanged.
    """
    parent, child = socket_pair
    child.sendall(_frame_pre_command_failure())
    child.close()
    _patch_supervisor_start(monkeypatch, parent)

    with (
        caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"),
        pytest.raises(FileNotFoundError),
    ):
        asyncio.run(spawn_supervised_process(_spawn_config()))

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a confirmed pre-command failure must not report missing cleanup; got "
        f"{caplog.messages!r}"
    )


@_posix_only
def test_a_silent_startup_exit_reports_an_unknown_command_pid(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A silent startup exit keeps its error and reports unknown cleanup."""
    parent, child = socket_pair
    child.close()
    _patch_supervisor_start(monkeypatch, parent)

    with (
        caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"),
        pytest.raises(RuntimeError, match="exited before reporting"),
    ):
        asyncio.run(spawn_supervised_process(_spawn_config()))

    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"a silent startup exit must report unproven cleanup; got {caplog.messages!r}"
    )
    assert "pid=None" in caplog.text, (
        "no started record was recovered, so the command pid must be unknown; "
        f"got {caplog.messages!r}"
    )


@_posix_only
def test_a_reaped_startup_recovers_the_command_pid_for_its_report(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A record recovered during reclaim names the command in the report.

    The handshake times out before it reads the started record, so the host
    does not know the command existed. The reclaim drains the channel and
    recovers that record; the missing-record report must name the recovered
    command rather than leaving the pid unknown or naming the supervisor.
    """
    parent, child = socket_pair
    _patch_supervisor_start(monkeypatch, parent)

    async def case() -> None:
        """Delay the started record until after the handshake has expired."""

        async def publish() -> None:
            """Send the started record, then close the control channel."""
            await asyncio.sleep(0.15)
            child.sendall(_frame_started(_COMMAND_PID))
            child.close()

        publisher = asyncio.ensure_future(publish())
        config = dc.replace(
            _spawn_config(),
            deadline=time.monotonic() + 0.05,
            configured_timeout=0.05,
        )
        try:
            with pytest.raises(TimeoutExpired):
                await spawn_supervised_process(config)
        finally:
            await asyncio.gather(publisher, return_exceptions=True)

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        asyncio.run(case())

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a recovered command without a final record must be reported; got "
        f"{caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        f"the report must name the recovered command pid; got {caplog.messages!r}"
    )
    assert f"pid={_SUPERVISOR_PID}" not in caplog.text, (
        "the supervisor's own pid must not be reported as the command's; got "
        f"{caplog.messages!r}"
    )


def test_a_reaped_supervisor_without_a_final_record_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor killed before its final record still reports its cleanup.

    The reclaim used to report only when a final record arrived, so a
    supervisor stopped before publishing one left cleanup unproven with no
    diagnostic at all — the case a startup cancellation actually produces. The
    report must name the command the supervisor admitted starting, not the
    supervisor's own pid.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _StartedThenEndReader()),
            ),
        )

    assert status == 0, (
        f"the reaped supervisor's own status must be reported; got {status!r}"
    )
    assert "cuprum.supervised_record_missing" in caplog.text, (
        f"a missing final record must be reported; got {caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        "the report must name the command's pid, not the supervisor's; got "
        f"{caplog.messages!r}"
    )
    assert f"pid={_SUPERVISOR_PID}" not in caplog.text, (
        "the supervisor's own pid must never be reported as the command's; "
        f"got {caplog.messages!r}"
    )


def test_a_recovered_started_record_reports_a_hung_up_handshake(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A timed-out handshake still reports the command the reclaim recovers.

    ``command_existed`` records only what the *host* read, and a handshake
    that times out or is cancelled never reads the started record — so the
    flag stays false for a supervisor that had already created the command.
    Suppressing the report on that flag alone therefore hid unproven cleanup
    for exactly the case the reclaim exists to cover. A recovered command
    identifier proves the command existed, so the missing final record must be
    reported.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        status = _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _StartedThenEndReader()),
                command_existed=False,
            ),
        )

    assert status == 0, (
        f"the reaped supervisor's own status must be reported; got {status!r}"
    )
    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a command recovered without a final record is unproven cleanup even "
        f"when the host's handshake never returned; got {caplog.messages!r}"
    )
    assert f"pid={_COMMAND_PID}" in caplog.text, (
        f"the report must name the recovered command; got {caplog.messages!r}"
    )


def test_a_pre_command_failure_record_reports_no_missing_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drained pre-command failure confirms no subtree existed.

    The failure record is the evidence that distinguishes this from a silent
    supervisor death: it names a stage the supervisor reaches before creating
    the command, so there is no cleanup whose outcome could be unproven.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _FailureRecordReader("spawn")),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a supervisor that reported a pre-command failure must not report a "
        f"missing record; got {caplog.messages!r}"
    )


def test_a_handshake_confirmed_pre_command_failure_reports_no_missing_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The handshake's own failure confirmation also suppresses the report."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _EmptyChannelReader()),
                command_existed=False,
                pre_command_failure=True,
            ),
        )

    assert "cuprum.supervised_record_missing" not in caplog.text, (
        "a handshake-confirmed pre-command failure must not report a missing "
        f"record; got {caplog.messages!r}"
    )


def test_a_silent_startup_exit_reports_unknown_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A supervisor that dies silently may have created a command first.

    With neither a started record nor a failure record, the supervisor could
    have been killed between creating the command and announcing it. The
    cleanup is therefore unproven and must be reported, not suppressed.
    """
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast("_AsyncFrameReader", _EmptyChannelReader()),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a silent startup exit leaves cleanup unproven and must be reported; "
        f"got {caplog.messages!r}"
    )


def test_a_drained_supervision_failure_still_reports_unknown_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A post-command failure stage is not a pre-command confirmation."""
    with caplog.at_level(logging.WARNING, logger="cuprum._supervised_cleanup"):
        _reclaim_and_report(
            typ.cast("asyncio.subprocess.Process", _ReapedDelegate()),
            context=_ReclaimContext(
                reader=typ.cast(
                    "_AsyncFrameReader",
                    _FailureRecordReader("supervision"),
                ),
                command_existed=False,
            ),
        )

    assert "cuprum.supervised_record_missing" in caplog.text, (
        "a supervision-stage failure does not prove no command existed; got "
        f"{caplog.messages!r}"
    )
