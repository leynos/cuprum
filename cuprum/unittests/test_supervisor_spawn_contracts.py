"""Spawn and startup contracts for the supervised-descendant policy.

The cases pin the spawn-request bound, the run budget shared with the
supervisor handshake, interpreter isolation, and the communicate()
paths that settle status without an adapter transport.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import errno
import logging
import os
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the probe needs an isolated interpreter and signal table.
import sys
import time
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import types
    from pathlib import Path

    from cuprum._supervisor_channel import _AsyncFrameReader

from cuprum import TimeoutExpired, _supervisor_signals
from cuprum._supervisor_handshake import _read_first_message
from cuprum._supervisor_process import (
    _SupervisedProcess,
)
from cuprum._supervisor_protocol import _ProtocolError
from cuprum._supervisor_runtime import _read_spawn_request
from cuprum._supervisor_spawn import (
    _spawn_request_payload,
    _start_with_deadline,
    _supervisor_argv,
)
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _FinalReader,
    _linux_only,
    _posix_only,
    _SettledDelegate,
    _SilentReader,
    _spawn_config,
    _Stdin,
)


def _stub_supervisor_process_state(
    monkeypatch: pytest.MonkeyPatch,
    runtime: types.ModuleType,
) -> None:
    """Replace the process-wide state an in-process ``main`` would change."""
    # ``main`` is written for the dedicated supervisor process: driven in the
    # test runner it would make the runner a child subreaper, install global
    # signal dispositions, and close the runner's own standard descriptors, all
    # of which would change what every later case in the same process observes.
    # The signal handlers, subreaper request, and stdio release go together.
    monkeypatch.setattr(runtime, "_set_subreaper", lambda: None)
    monkeypatch.setattr(
        runtime,
        "install_signal_handlers",
        lambda _flags: _supervisor_signals._WakeUpPipe(-1, -1),
    )
    monkeypatch.setattr(runtime, "restore_signal_handlers", lambda _wake_pipe: None)
    monkeypatch.setattr(runtime, "close_standard_streams", lambda _protected: None)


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


def test_restoring_the_handlers_closes_both_wake_up_endpoints() -> None:
    """The wake-up pipe is released in full, not left half open.

    ``signal.set_wakeup_fd(-1)`` disables wake-ups and returns the previous
    descriptor without closing it, so a restore that closed only the read end
    would leak the write end once per supervisor lifecycle. The lifecycle runs
    in a fresh isolated interpreter, so the pytest process's signal
    dispositions and wake-up descriptor are never changed.
    """
    probe = (
        "import os\n"
        "from cuprum import _supervisor_signals as signals_module\n"
        "flags = {'terminate': False}\n"
        "pipe = signals_module.install_signal_handlers(flags)\n"
        "try:\n"
        "    assert pipe.read_fd > 2, pipe.read_fd\n"
        "    assert pipe.write_fd > 2, pipe.write_fd\n"
        "    read_fd, write_fd = pipe.read_fd, pipe.write_fd\n"
        "finally:\n"
        "    signals_module.restore_signal_handlers(pipe)\n"
        "def opened(fd):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        return False\n"
        "    return True\n"
        "assert not opened(read_fd), 'read endpoint left open'\n"
        "assert not opened(write_fd), 'write endpoint left open'\n"
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "restoring the handlers must close both wake-up endpoints in an "
        f"isolated interpreter; stderr={result.stderr!r}"
    )


def test_failed_write_end_relocation_closes_the_relocated_read_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed write-end relocation must not leak the relocated read end."""
    seen: list[int] = []
    relocated: list[int] = []
    real_close = os.close
    closed: list[int] = []

    def recording_close(fd: int) -> None:
        """Record each close so a double close is visible."""
        closed.append(fd)
        real_close(fd)

    def relocate_then_fail(fd: int) -> int:
        """Relocate the read end, then refuse the write end."""
        seen.append(fd)
        if relocated:
            os.close(fd)
            raise OSError(errno.EMFILE, "too many open files")
        new_fd = os.dup(fd)
        os.close(fd)
        relocated.append(new_fd)
        return new_fd

    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(_supervisor_signals, "above_standard", relocate_then_fail)

    try:
        with pytest.raises(OSError, match="too many open files"):
            _supervisor_signals.install_signal_handlers({"terminate": False})
        assert relocated, "the read end must relocate before the write end fails"
        for fd in (seen[0], relocated[0], seen[1]):
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)
        for fd in (seen[0], relocated[0], seen[1]):
            assert closed.count(fd) == 1, (
                f"descriptor {fd} must be closed once, not {closed.count(fd)} "
                f"times; closes={closed!r}"
            )
    finally:
        for fd in (*seen, *relocated):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_an_oversized_spawn_request_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host refuses a request past the protocol's size limit."""
    monkeypatch.setattr(
        "cuprum._supervisor_spawn._MAX_SPAWN_REQUEST_BYTES",
        8,
    )

    with pytest.raises(ValueError, match="exceeds"):
        _spawn_request_payload(_spawn_config())


pytestmark = _posix_only


def test_the_supervisor_refuses_an_oversized_spawn_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor stops accumulating a request past the limit."""
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"{}")
    os.close(write_fd)
    monkeypatch.setattr(
        "cuprum._supervisor_runtime._MAX_SPAWN_REQUEST_BYTES",
        1,
    )

    with pytest.raises(_ProtocolError, match="size limit"):
        _read_spawn_request(read_fd)


def test_the_supervisor_spawn_phase_uses_the_run_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled interruptible spawn expires within the run's budget."""

    async def slow_spawn(_config: object) -> object:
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
        asyncio.run(_start_with_deadline(config))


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


def test_communicate_settles_the_status_without_a_transport(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """``communicate()`` must not rely on the delegate's asyncio transport."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    stdout, stderr = asyncio.run(process.communicate())

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"communicate() must settle the command's status; got {process.returncode!r}"
    )


def test_communicate_closes_stdin_without_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A piped stdin is closed even when communicate() has nothing to write."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    asyncio.run(process.communicate())

    assert stdin.closed, "communicate() must close a piped stdin even without input"


def test_communicate_forwards_non_empty_input(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The supplied payload reaches stdin and the command's status survives."""
    stdin = _Stdin()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert stdin.written == b"payload", (
        f"the payload must reach stdin unchanged; got {stdin.written!r}"
    )
    assert stdin.closed, "communicate() must close stdin after the write"
    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"the command's status must survive the write; got {process.returncode!r}"
    )


def test_communicate_settles_when_stdin_closes_early(
    caplog: pytest.LogCaptureFixture,
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """An early stdin close is reported, and the command's result survives."""
    stdin = _Stdin(BrokenPipeError())
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate(stdin)),
        parent,
        typ.cast("_AsyncFrameReader", _FinalReader()),
        _COMMAND_PID,
    )

    with caplog.at_level(
        logging.WARNING,
        logger="cuprum._supervisor_pipes",
    ):
        stdout, stderr = asyncio.run(process.communicate(b"payload"))

    assert (stdout, stderr) == (None, None), (
        f"absent streams must read as None; got {(stdout, stderr)!r}"
    )
    assert process.returncode == 3, (
        f"an early stdin close must not replace the command's status; got "
        f"{process.returncode!r}"
    )
    assert "cuprum.supervised_stdin_closed" in caplog.text, (
        f"the early close must be reported; got {caplog.messages!r}"
    )


def test_a_spawn_failure_exits_the_supervisor_non_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supervisor that could not start its command reports failure.

    The failure record alone is not enough: the host also reads the process
    status, and a supervisor that reported a spawn failure but exited ``0``
    would look like a run that supervised something. This drives ``main`` with
    a refused spawn, so the exit path is the one under test rather than a
    helper it calls.
    """
    from cuprum import _supervisor_runtime

    _stub_supervisor_process_state(monkeypatch, _supervisor_runtime)

    # The supervisor closes the descriptors it is given, so this case owns a
    # pair of its own rather than borrowing the fixture's.
    parent, child = socket.socketpair()
    request = dc.make_dataclass("_R", [("grace", float), ("argv", tuple)])(
        grace=0.1,
        argv=("/bin/true",),
    )

    def refuse(_request: object) -> typ.NoReturn:
        """Refuse the spawn the way an unavailable executable does."""
        raise FileNotFoundError(2, "no such command")

    monkeypatch.setattr(_supervisor_runtime, "_prepare_run", lambda _fd: request)
    monkeypatch.setattr(_supervisor_runtime, "_spawn_command", refuse)
    # ``main`` closes the control socket it was handed; this case drops only
    # its own remaining references.
    status = _supervisor_runtime.main([
        f"--descriptor-fd={child.fileno()}",
        f"--control-fd={parent.fileno()}",
    ])
    child.close()

    assert status == 70, f"a spawn failure must exit non-zero; got {status}"


def test_the_supervise_shim_installs_the_package_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor shim registers its stub before importing the runtime.

    Running the shim by path in a fresh interpreter must not execute
    ``cuprum/__init__.py``: the supervisor needs only the standard library, and
    a full package import would add hundreds of milliseconds to every
    supervised spawn. The stub is what makes the later runtime import resolve
    to just this directory.
    """
    import cuprum._supervise as shim

    installed: list[bool] = []
    seen_at_runtime: list[bool] = []
    original = shim._install_package_stub

    def record() -> None:
        """Record that the stub ran, then install it as the shim would."""
        installed.append(True)
        original()

    def runtime_main(_argv: list[str]) -> int:
        """Record whether the stub was installed before the runtime started."""
        seen_at_runtime.append(bool(installed))
        return 0

    monkeypatch.setattr(shim, "_install_package_stub", record)
    monkeypatch.setattr("cuprum._supervisor_runtime.main", runtime_main)

    status = shim.main(["--descriptor-fd=1"])

    assert status == 0, f"the shim must report the runtime status; got {status!r}"
    assert installed == [True], "the shim must install the package stub once"
    assert seen_at_runtime == [True], (
        "the shim must install the package stub before starting the runtime"
    )


def test_the_supervise_shim_keeps_an_existing_package_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim never replaces a ``cuprum`` entry that already exists.

    Importing the shim as ``cuprum._supervise`` finds the real package already
    registered, and the stub is a ``setdefault`` for exactly that reason: a
    replacement would swap the imported package out from under its own caller.
    """
    import sys as _sys

    import cuprum._supervise as shim

    sentinel = typ.cast("typ.Any", object())
    seen: list[object] = []

    def passthrough(argv: list[str] | None = None) -> int:
        """Record the argv the runtime received and report success."""
        seen.append(argv)
        return 0

    # Patch first, then substitute the module entry: the shim's own import of
    # the runtime is already bound, and the ``setdefault`` is what this checks.
    monkeypatch.setattr("cuprum._supervisor_runtime.main", passthrough)
    monkeypatch.setitem(_sys.modules, "cuprum", sentinel)

    assert shim.main(["--x=1"]) == 0, "the shim must report the runtime status"
    assert _sys.modules["cuprum"] is sentinel, (
        "the shim must not replace an existing cuprum entry"
    )
    assert seen, "the shim must reach the runtime"
    assert seen[0] == ["--x=1"], (
        f"the shim must pass argv through unchanged; got {seen!r}"
    )


@_linux_only
def test_a_post_start_failure_reclaims_the_running_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A supervision failure after the command started still stops it.

    ``main`` reports the failure to the host and exits non-zero, but the
    command it already created is not the host's to clean up: the supervisor
    owns it, and a failure that returned without reclaiming would leave a
    process running with nothing tracking it. This drives the real post-start
    route — a short-lived command that records its pid, then a supervision
    failure — so removing the reclaim leaves the pid alive and fails here.
    """
    from cuprum import _supervisor_runtime

    pid_file = tmp_path / "command.pid"
    script = (
        "import os, pathlib, time;"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()));"
        "time.sleep(60)"
    )
    _stub_supervisor_process_state(monkeypatch, _supervisor_runtime)

    from cuprum._supervisor_records import _SpawnRequest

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

    spawn_command = _supervisor_runtime._spawn_command

    def retain_command(request: _SpawnRequest) -> subprocess.Popen[bytes]:
        """Keep the command handle so the test can always reclaim it."""
        command = spawn_command(request)
        owned_commands.append(command)
        return command

    monkeypatch.setattr(_supervisor_runtime, "_prepare_run", lambda _fd: request)
    monkeypatch.setattr(_supervisor_runtime, "_spawn_command", retain_command)
    monkeypatch.setattr(_supervisor_runtime, "_supervise", fail_supervision)

    command_stopped_by_supervisor = False
    try:
        status = _supervisor_runtime.main([
            f"--descriptor-fd={child.fileno()}",
            f"--control-fd={parent.fileno()}",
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
