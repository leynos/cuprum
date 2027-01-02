"""Production supervisor attachment failure releases pipes and reports cleanup."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import os
import socket
import sys
import tempfile
import typing as typ
from pathlib import Path

import pytest

from cuprum import (
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    StdinInput,
    _supervisor_spawn,
    sh,
)
from cuprum._wait4_process import _Wait4Process
from cuprum.events import GroupTeardownOutcome
from cuprum.sh import ExecutionContext, ProcessGroupPolicy
from cuprum.unittests._supervised_descendants_support import _linux_only

if typ.TYPE_CHECKING:
    from cuprum.events import ExecEvent

pytestmark = _linux_only

_SUPERVISOR = """
import sys, types
package = types.ModuleType("cuprum")
package.__path__ = [sys.argv.pop(1)]
sys.modules["cuprum"] = package
from cuprum import _supervisor_supervision as supervision
from cuprum._supervisor_runtime import main
render = supervision.final_message
def incomplete(record):
    message = render(record)
    message["signals_failed"] = [31337]
    return message
supervision.final_message = incomplete
raise SystemExit(main())
"""
_COMMAND = """
import os, socket, sys, time
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
    channel.connect(sys.argv[1])
    socket.send_fds(channel, [b"writer"], [sys.stdout.fileno()])
time.sleep(60)
"""


@dc.dataclass
class _PartialAttachmentProbe:
    """Own the real pipe attachment, transferred descriptor and observations."""

    monkeypatch: pytest.MonkeyPatch
    shim: Path
    cancelled: bool
    observed: list[_Wait4Process] = dc.field(default_factory=list)
    retained: list[int] = dc.field(default_factory=list)
    events: list[ExecEvent] = dc.field(default_factory=list)
    reached_stderr: asyncio.Event = dc.field(default_factory=asyncio.Event)
    attachment_error: OSError = dc.field(
        default_factory=lambda: OSError(errno.EIO, "stderr attachment failed")
    )

    def argv(self, descriptor_fd: int, control_fd: int) -> tuple[str, ...]:
        """Run the actual isolated supervisor with an incomplete final report."""
        package = str(Path(_supervisor_spawn.__file__).parent)
        return (
            sys.executable,
            "-I",
            "-S",
            str(self.shim),
            package,
            f"--descriptor-fd={descriptor_fd}",
            f"--control-fd={control_fd}",
        )

    async def await_failure(self, task: asyncio.Task[object]) -> None:
        """Require the original attachment error or actual caller cancellation."""
        try:
            if self.cancelled:
                await asyncio.wait_for(self.reached_stderr.wait(), 10.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10.0)
            else:
                with pytest.raises(OSError, match="stderr attachment failed") as caught:
                    await asyncio.wait_for(task, 10.0)
                assert caught.value is self.attachment_error, (
                    "the original attachment error must survive"
                )
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def receive_writer(self, listener: socket.socket) -> None:
        """Retain the command's writer so EOF cannot auto-close the host reader."""
        channel, _ = await asyncio.wait_for(
            asyncio.get_running_loop().sock_accept(listener), 5.0
        )
        with channel:
            channel.settimeout(5.0)
            _message, descriptors, _flags, _address = await asyncio.to_thread(
                socket.recv_fds, channel, 64, 1
            )
        self.retained.extend(descriptors)
        assert len(self.retained) == 1, "the writer must be retained before the failure"
        self.reached_stderr.set()

    async def drive(self, address: str) -> None:
        """Attach stdout for real, retain its writer, then fail stderr attachment."""
        original_reader = _Wait4Process._connect_reader
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(address)
            listener.listen(1)
            listener.settimeout(0.0)

            async def connect(
                process: _Wait4Process, pipe: typ.IO[bytes]
            ) -> asyncio.StreamReader:
                """Fail only the second attachment after stdout has attached."""
                if pipe is not process._popen.stderr:
                    self.observed.append(process)
                    return await original_reader(process, pipe)
                await self.receive_writer(listener)
                if self.cancelled:
                    await asyncio.Future()
                raise self.attachment_error

            self.monkeypatch.setattr(_Wait4Process, "_connect_reader", connect)
            program = Program(sys.executable)
            make = sh.make(program, catalogue=ProgramCatalogue.from_programs(program))
            with sh.observe(self.events.append):
                task = asyncio.create_task(
                    make("-c", _COMMAND, address).run(
                        context=ExecutionContext(
                            process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS
                        ),
                        output=RunOutputOptions(capture=True),
                        stdin=StdinInput("input"),
                    )
                )
                await self.await_failure(task)

    def assert_resources_released(self) -> None:
        """Check pipe release before EOF after the raw supervisor was reaped."""
        assert self.observed, "the real wait4 process must attach stdout"
        process = self.observed[0]
        assert process.returncode == 0, (
            "the raw supervisor must exit normally after its final record"
        )
        assert process._output_transports[0].is_closing(), (
            "the attached stdout transport must close before returning"
        )
        for stream in (
            process._popen.stdout,
            process._popen.stdin,
            process._popen.stderr,
        ):
            assert stream is not None, "the fixture must create every raw pipe"
            assert stream.closed, (
                "attached and retained parent descriptors must close before returning"
            )
        os.fstat(self.retained[0])

    def assert_released(self, log: str) -> None:
        """Check release and incomplete-final reporting together."""
        self.assert_resources_released()
        outcomes = [event.group_outcome for event in self.events]
        assert GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE in outcomes, (
            f"the wire report must reach the execution event: {outcomes!r}"
        )
        assert "signals_failed=(31337,)" in log, (
            f"the incomplete final report must reach the teardown log: {log}"
        )

    def close(self) -> None:
        """Release the independently transferred writer after the assertions."""
        for descriptor in self.retained:
            os.close(descriptor)


@pytest.mark.parametrize("cancelled", [False, True])
def test_partial_attachment_releases_retained_stdout_and_reports_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    cancelled: bool,
) -> None:
    """Public runs release partial pipes and preserve failure/cancellation.

    Only the final renderer injects a diagnostic. The supervisor, command,
    descriptor transfer, read transport, wait4 reap, control records and public
    run boundary execute normally. Keeping a writer in the host prevents EOF
    from making the reader-release assertion pass without explicit cleanup.
    """
    shim = tmp_path / "supervisor.py"
    shim.write_text(_SUPERVISOR, encoding="utf-8")
    probe = _PartialAttachmentProbe(monkeypatch, shim, cancelled)
    monkeypatch.setattr(_supervisor_spawn, "_supervisor_argv", probe.argv)
    try:
        with tempfile.TemporaryDirectory(prefix="cuprum-attachment-") as directory:
            asyncio.run(probe.drive(str(Path(directory) / "writer.sock")), debug=True)
        probe.assert_released(caplog.text)
    finally:
        probe.close()
