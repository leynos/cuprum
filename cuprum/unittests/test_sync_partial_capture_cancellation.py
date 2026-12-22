"""Preserve captured partial lines during synchronous timeout finalization."""

from __future__ import annotations

import os

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

_DRIVER = r"""
import sys

from cuprum import Program, ProgramCatalogue, RunOutputOptions, TimeoutExpired, sh
from cuprum.unittests._sync_callback_probe_support import (
    _COMMAND_TIMEOUT_S,
    _RETAINED_STDOUT_COMMAND,
    retained_stdout_writer,
)

program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name="partial-capture-timeout")
lines = []
with retained_stdout_writer() as writer:
    command = sh.make(program, catalogue=catalogue)(
        "-I", "-S", "-c", _RETAINED_STDOUT_COMMAND, writer.address, b"partial".hex()
    )
    try:
        command.run_sync(
            timeout=_COMMAND_TIMEOUT_S,
            output=RunOutputOptions(capture=True, on_line=lines.append),
        )
    except TimeoutExpired as error:
        writer.assert_retained()
        assert error.stdout == "partial", (
            f"timeout lost finalized partial output: {error.stdout!r}"
        )
        assert not lines, (
            f"cancelled finalization must skip new line hooks: {lines!r}"
        )
    else:
        raise AssertionError("the live writer must force a collection timeout")
writer.assert_released()
print("partial capture preserved and stdout writer released", flush=True)
"""


@pytest.mark.skipif(os.name != "posix", reason="uses Unix descriptor transfer")
def test_run_sync_keeps_partial_capture_while_a_stdout_writer_remains_open() -> None:
    """Cancelling line finalization preserves captured bytes and skips hooks."""
    result = run_isolated_sync_probe(_DRIVER, [])
    stdout, stderr = result.stdout, result.stderr
    assert result.returncode == 0, (
        "the partial-capture probe must preserve output and release its writer; "
        f"stdout={stdout!r}; stderr={stderr!r}"
    )
    assert "partial capture preserved and stdout writer released" in stdout, (
        f"the probe must confirm its capture and cleanup assertions; got {stdout!r}"
    )


_CLEANUP_DRIVER = r"""
import os
import select
import socket
import sys

from cuprum.unittests._sync_callback_probe_support import retained_stdout_writer

read_fd, write_fd = os.pipe()
try:
    try:
        with retained_stdout_writer() as writer:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.connect(writer.address)
                assert socket.send_fds(sender, [b"1"], [write_fd]) == 1
            os.close(write_fd)
            write_fd = -1
            if sys.argv[1] == "received":
                writer.assert_retained()
            raise AssertionError("injected capture check failure")
    except AssertionError as error:
        assert str(error) == "injected capture check failure", error
    else:
        raise AssertionError("the failed capture check must propagate")
    writer.assert_released()
    readable, _, _ = select.select([read_fd], [], [], 1.0)
    assert readable, "fixture cleanup must release every queued or received writer"
    assert os.read(read_fd, 1) == b"", "the pipe must reach EOF after failed cleanup"
finally:
    os.close(read_fd)
    if write_fd >= 0:
        os.close(write_fd)
print("failed capture check released the stdout writer", flush=True)
"""


@pytest.mark.skipif(os.name != "posix", reason="uses Unix descriptor transfer")
@pytest.mark.parametrize("stage", ["queued", "received"])
def test_retained_stdout_cleanup_survives_a_failed_capture_assertion(
    stage: str,
) -> None:
    """Both queued and received descriptors reach EOF after a failed check."""
    result = run_isolated_sync_probe(_CLEANUP_DRIVER, [stage])
    assert result.returncode == 0, (
        f"{stage} writer must close on failed capture assertions; "
        f"stdout={result.stdout!r}; stderr={result.stderr!r}"
    )
    assert "failed capture check released the stdout writer" in result.stdout, (
        f"the probe must confirm cleanup after the failure: {result.stdout!r}"
    )
