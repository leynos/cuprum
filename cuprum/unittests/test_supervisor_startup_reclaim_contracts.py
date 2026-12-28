"""Supervisor startup and startup-reclaim contracts."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import logging
import os
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - retain command handles for failure cleanup.
import sys
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


from cuprum import TimeoutExpired, _supervisor_signals
from cuprum import _supervisor_failure_reclaim as failure_reclaim
from cuprum import _supervisor_startup as startup
from cuprum import _supervisor_supervision as supervision
from cuprum._supervisor_channel import _AsyncFrameReader
from cuprum._supervisor_handshake import _read_first_message
from cuprum._supervisor_protocol import _Failure, _ProtocolError, decode_record
from cuprum._supervisor_records import _SpawnRequest
from cuprum._supervisor_spawn import (
    _start_with_deadline,
    _supervisor_argv,
)
from cuprum._supervisor_startup import _read_spawn_request
from cuprum.unittests._supervisor_review_support import (
    _linux_only,
    _posix_only,
    _SilentReader,
    _spawn_config,
)

pytestmark = _posix_only


def _stub_supervisor_process_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replace the process-wide state an in-process ``main`` would change."""
    # Dedicated-process effects must never alter the pytest runner.
    monkeypatch.setattr(startup, "_set_subreaper", lambda: None)
    monkeypatch.setattr(
        supervision,
        "install_signal_handlers",
        lambda _flags: _supervisor_signals._WakeUpPipe(-1, -1),
    )
    monkeypatch.setattr(supervision, "restore_signal_handlers", lambda _wake_pipe: ())
    monkeypatch.setattr(supervision, "close_standard_streams", lambda _protected: ())


class _StartupDelegate:
    """A delegate whose stdio release is a no-op for cancellation cases."""

    pid = 4_000_777
    stdin = None
    stdout = None
    stderr = None

    def close_output_transports(self) -> None:
        """Accept the stdio release a failed startup performs."""

    def kill(self) -> None:
        """Accept a forced kill that is never needed."""


def test_the_supervisor_refuses_an_oversized_spawn_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor stops accumulating a request past the limit."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"{}")
    os.close(write_fd)
    monkeypatch.setattr(
        "cuprum._supervisor_startup._MAX_SPAWN_REQUEST_BYTES",
        1,
    )

    with pytest.raises(_ProtocolError, match="size limit"):
        _read_spawn_request(read_fd)


def test_the_supervisor_spawn_phase_uses_the_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled interruptible spawn expires within the run's budget."""

    async def slow_spawn(_config: object, **_kwargs: object) -> object:
        """Never finish the spawn."""
        await asyncio.sleep(3600)
        return None

    monkeypatch.setattr("cuprum._supervisor_spawn._start_supervisor", slow_spawn)
    config = dc.replace(
        _spawn_config(),
        deadline=time.monotonic() + 0.01,
        configured_timeout=0.01,
    )

    with pytest.raises(TimeoutExpired):
        asyncio.run(_start_with_deadline(config, inherited_environment={}))


def test_the_handshake_cap_is_not_a_run_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured timeout longer than the cap is a startup failure."""
    monkeypatch.setattr("cuprum._supervisor_handshake._START_TIMEOUT_S", 0.01)
    with pytest.raises(RuntimeError, match="did not report"):
        asyncio.run(
            _read_first_message(
                typ.cast("_AsyncFrameReader", _SilentReader()),
                ("/bin/true",),
                startup_timeout=20.0,
                configured_timeout=20.0,
            )
        )


def test_a_startup_handshake_uses_the_run_budget() -> None:
    """A run budget shorter than the handshake cap raises TimeoutExpired."""
    with pytest.raises(TimeoutExpired):
        asyncio.run(
            _read_first_message(
                typ.cast("_AsyncFrameReader", _SilentReader()),
                ("/bin/true",),
                startup_timeout=0.01,
                configured_timeout=0.01,
            )
        )


def test_the_supervisor_runs_isolated_from_startup_settings() -> None:
    """The supervisor interpreter ignores PYTHON* settings and site hooks."""
    argv = _supervisor_argv(5, 6)

    assert argv[1:3] == ("-I", "-S"), (
        f"the supervisor must run isolated and without site; got {argv!r}"
    )


def test_a_spawn_failure_exits_the_supervisor_non_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused spawn reports its stage and a non-zero process status."""
    from cuprum import _supervisor_runtime

    _stub_supervisor_process_state(monkeypatch)

    parent, child = socket.socketpair()
    request = _SpawnRequest(argv=("/bin/true",), env=None, cwd=None, grace=0.1)

    def refuse(_request: object) -> typ.NoReturn:
        """Refuse the spawn the way an unavailable executable does."""
        raise FileNotFoundError(2, "no such command")

    monkeypatch.setattr(startup, "_prepare_run", lambda _fd: request)
    monkeypatch.setattr(supervision, "_spawn_command", refuse)
    with parent, child:
        status = _supervisor_runtime.main([
            f"--descriptor-fd={child.fileno()}",
            f"--control-fd={parent.detach()}",
        ])

        child.settimeout(0.0)
        message = asyncio.run(_AsyncFrameReader(child).next_message())
        assert message is not None, "spawn failure must send a record"
        record = decode_record(message)
    assert isinstance(record, _Failure), f"expected failure: {record!r}"
    assert record.stage == "spawn", f"expected spawn stage: {record!r}"

    assert status == 70, f"a spawn failure must exit non-zero; got {status}"


def _restrict_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    owned_commands: list[subprocess.Popen[bytes]],
) -> None:
    """Keep the supervisor's process-wide child scan out of the pytest runner."""
    from cuprum._supervisor_cleanup import _Cleanup, _cleanup, _CleanupHooks, _Ledger

    def owned_cleanup(ledger: _Ledger, *, grace: float, force: bool) -> _Cleanup:
        """Allow the real cleanup loop to observe only this test's child."""
        pid = owned_commands[0].pid

        def owned_wait(_pid: int, options: int) -> tuple[int, int, object]:
            """Restrict the production wait to the child owned by this test."""
            return os.wait4(pid, options)

        hooks = _CleanupHooks(wait4=owned_wait, scan=lambda: (pid,))
        return _cleanup(ledger, hooks=hooks, grace=grace, force=force)

    monkeypatch.setattr(failure_reclaim, "_cleanup", owned_cleanup)


@_linux_only
def test_a_post_start_failure_reclaims_the_running_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A post-start failure reaps only the command owned by this case."""
    from cuprum import _supervisor_runtime

    pid_file = tmp_path / "command.pid"
    script = (
        "import os, pathlib, time;"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()));"
        "time.sleep(60)"
    )
    _stub_supervisor_process_state(monkeypatch)

    parent, child = socket.socketpair()
    owned_commands: list[subprocess.Popen[bytes]] = []
    request = _SpawnRequest(
        argv=(sys.executable, "-c", script),
        env=None,
        cwd=None,
        grace=0.1,
    )

    def fail_supervision(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Wait for the pid to be published, then fail as a protocol error does."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.01)
        msg = "supervision failed after the command started"
        raise RuntimeError(msg)

    spawn_command = supervision._spawn_command

    def retain_command(request: _SpawnRequest) -> subprocess.Popen[bytes]:
        """Keep the command handle so the test can always reclaim it."""
        command = spawn_command(request)
        owned_commands.append(command)
        return command

    monkeypatch.setattr(startup, "_prepare_run", lambda _fd: request)
    monkeypatch.setattr(supervision, "_spawn_command", retain_command)
    monkeypatch.setattr(supervision, "_supervise", fail_supervision)

    _restrict_cleanup(monkeypatch, owned_commands)
    command_stopped_by_supervisor = False
    try:
        status = _supervisor_runtime.main([
            f"--descriptor-fd={child.fileno()}",
            f"--control-fd={parent.detach()}",
        ])
        command_stopped_by_supervisor = bool(
            owned_commands and owned_commands[0].poll() is not None
        )
    finally:
        child.close()
        for command in owned_commands:
            if command.poll() is None:
                command.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                command.wait(timeout=5.0)

    assert status == 70, (
        f"a post-start supervision failure must exit non-zero; got {status}"
    )
    assert pid_file.exists(), "the command must have started before the failure"
    assert command_stopped_by_supervisor, (
        "the supervisor must stop its owned command before the test fallback "
        "reclaims any surviving process"
    )


@_posix_only
def test_a_cancelled_startup_reclaim_still_reports_its_outcome(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cancellation during reclaim must not skip the cleanup report."""
    from cuprum import _supervisor_reclaim
    from cuprum._supervisor_spawn import (
        _FailedStartup,
        _reclaim_unstarted_supervisor,
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_reclaim(
        delegate: _StartupDelegate,
        _control: object,
        *,
        context: _supervisor_reclaim._ReclaimContext,
        clock: cabc.Callable[[], float],
    ) -> _supervisor_reclaim._ReclaimResult:
        """Wait until the case releases it, then report no status."""
        entered.set()
        await release.wait()
        return _supervisor_reclaim._ReclaimResult(
            status=None,
            records=_supervisor_reclaim._ReclaimedRecords(),
            facts=context,
            supervisor_pid=delegate.pid,
        )

    monkeypatch.setattr(_supervisor_reclaim, "_reclaim_supervisor", slow_reclaim)
    parent_sock, child_sock = socket.socketpair()
    failed = _FailedStartup(
        typ.cast("asyncio.subprocess.Process", _StartupDelegate()),
        parent_sock,
        typ.cast("typ.Any", None),
        _spawn_config(),
    )

    async def run_case() -> None:
        """Cancel the reclaim while it is running, then let it finish."""
        task = asyncio.ensure_future(_reclaim_unstarted_supervisor(failed))
        try:
            await asyncio.wait_for(entered.wait(), 5.0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), (
                "the shielded reclaim must finish before cancellation propagates"
            )
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5.0)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            child_sock.close()

    with caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"):
        asyncio.run(run_case())

    assert "cuprum.supervised_reclaim_failed" in caplog.text, (
        "a reclaim that finished during cancellation must still be reported; "
        f"got {caplog.messages!r}"
    )


def _pid_is_running(pid: int) -> bool:
    """Report whether *pid* names a live process, including a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@_posix_only
def test_unconfirmed_reaping_preserves_the_supervision_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed fallback wait must reach the host with the primary error."""
    from unittest import mock

    from cuprum import _supervisor_runtime as runtime

    _stub_supervisor_process_state(monkeypatch)
    command = mock.Mock(pid=4_000_123, returncode=None)
    command.kill.side_effect = PermissionError("kill refused")
    command.wait.side_effect = subprocess.TimeoutExpired("probe", 1.0)
    request = _SpawnRequest(argv=("probe",), env=None, cwd=None, grace=0.1)
    with (
        mock.patch.object(startup, "_prepare_run", return_value=request),
        mock.patch.object(supervision, "_spawn_command", return_value=command),
        mock.patch.object(
            supervision, "_supervise", side_effect=OSError(5, "lost status")
        ),
        mock.patch.object(failure_reclaim, "_cleanup", side_effect=OSError()),
        mock.patch.object(runtime, "_send") as send,
        socket.socket() as channel,
    ):
        status = runtime.main([
            "--descriptor-fd=99",
            f"--control-fd={channel.detach()}",
        ])
    message = send.call_args.args[1]
    command.kill.assert_called_once_with()
    command.wait.assert_called_once_with(
        timeout=failure_reclaim._COMMAND_REAP_TIMEOUT_S
    )
    assert status == 70, f"expected supervision failure, got {status}"
    assert message["stage"] == "supervision", (
        f"supervision must report its failure to the host: {status}, {message!r}"
    )
    assert message["errno"] == 5, f"primary errno was lost: {message!r}"
    assert "lost status" in message["message"], (
        f"the first error must survive fallback failure: {message!r}"
    )
    assert "command reaping unconfirmed" in message["message"], (
        f"the host must see the unresolved child ownership: {message!r}"
    )
