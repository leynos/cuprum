"""Run bounded callback probes and retain their test-owned stdout writers."""

from __future__ import annotations

import contextlib
import dataclasses as dc
import errno
import os
import signal
import socket
import stat
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter probes without a shell.
import sys
import tempfile
import typing as typ
from pathlib import Path

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# Leave room for interpreter startup inside the independent seven-second watchdog.
_COMMAND_TIMEOUT_S = 2.0


def run_isolated_sync_probe(
    script: str,
    arguments: cabc.Sequence[str],
    *,
    warning_policy: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a callback probe under an external deadline with process-group cleanup.

    Parameters
    ----------
    script : str
        Fixed Python source executed in a fresh interpreter.
    arguments : collections.abc.Sequence[str]
        Positional arguments passed after the probe source.
    warning_policy : str | None, default=None
        Optional Python ``-W`` policy for this child interpreter.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The exited child's status and captured text streams. The child has
        been reaped. Probe-specific descendant and thread assertions belong
        to the script, which must release its resources before exiting.

    Raises
    ------
    pytest.fail.Exception
        If the seven-second deadline expires. The owned process group is
        killed and the child reaped before this failure is raised.
    OSError
        If the probe cannot be started or its process group cannot be stopped.
    """  # ruff: ignore[docstring-extraneous-exception] - subprocess and pytest.fail propagate the documented errors.
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(
        part
        for part in (str(Path(__file__).parents[2]), environment.get("PYTHONPATH", ""))
        if part
    )
    argv = [sys.executable]
    if warning_policy is not None:
        argv.extend(("-W", warning_policy))
    argv.extend(("-c", script, *arguments))
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and literal probe source.
        argv,
        env=environment,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=7.0)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=2.0)
            pytest.fail(
                "the isolated synchronous callback probe exceeded "
                "its external deadline; "
                f"stdout={stdout!r}; stderr={stderr!r}"
            )
    assert process.returncode is not None, "the isolated probe must have been reaped"
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


_RETAINED_STDOUT_COMMAND = r"""
import os
import socket
import sys
import time
with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
    channel.connect(sys.argv[1])
    sent = socket.send_fds(channel, [b"1"], [1])
    assert sent == 1, "the stdout writer must be queued before output"
os.write(1, bytes.fromhex(sys.argv[2]))
time.sleep(60)
"""


@dc.dataclass(slots=True)
class _RetainedStdoutWriter:
    """Keep stdout open through a queued Unix descriptor-transfer message."""

    address: str
    channel: socket.socket
    descriptors: list[int] = dc.field(default_factory=list)

    def assert_retained(self) -> None:
        """Receive the queued writer only after the command timeout has returned."""
        data, descriptors, flags, _ = socket.recv_fds(self.channel, 1, 1)
        self.descriptors.extend(descriptors)
        assert data == b"1", "the live command must confirm its stdout handoff"
        assert len(descriptors) == 1, (
            "the live command must queue exactly one stdout writer before timeout"
        )
        assert not flags & getattr(socket, "MSG_CTRUNC", 0), (
            "the stdout descriptor handoff must not be truncated"
        )
        descriptor = descriptors[0]
        assert stat.S_ISFIFO(os.fstat(descriptor).st_mode), (
            "the retained descriptor must be the command's real stdout pipe"
        )

    def close(self) -> None:
        """Release every received writer even if the capture assertion failed."""
        for descriptor in self.descriptors:
            os.close(descriptor)

    def assert_released(self) -> None:
        """Verify socket and received writers are closed after the fixture exits."""
        assert self.channel.fileno() == -1, "the ownership socket must be closed"
        for descriptor in self.descriptors:
            with pytest.raises(OSError, match=rf"\[Errno {errno.EBADF}\]"):
                os.fstat(descriptor)


@contextlib.contextmanager
def retained_stdout_writer() -> cabc.Generator[_RetainedStdoutWriter, None, None]:
    """Hold stdout open without adopting a child or changing process-wide state.

    Yields
    ------
    _RetainedStdoutWriter
        The private socket address and post-timeout ownership assertion.
        Closing the socket also drops any descriptor still queued on failure.
    """
    # Unix socket names must stay short even when a runner supplies a long TMPDIR.
    with (
        tempfile.TemporaryDirectory(
            prefix="cuprum-sync-pipe-", dir="/tmp"
        ) as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel,
    ):
        address = str(Path(directory) / "stdout.sock")
        channel.bind(address)
        channel.settimeout(1.0)
        writer = _RetainedStdoutWriter(address=address, channel=channel)
        try:
            yield writer
        finally:
            writer.close()
