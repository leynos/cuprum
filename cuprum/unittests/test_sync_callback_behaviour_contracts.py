"""Exercise synchronous line callback cancellation at command boundaries."""

from __future__ import annotations

import os
import typing as typ

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

if typ.TYPE_CHECKING:
    from pathlib import Path

_DRIVER = r"""
import asyncio
import os
import signal
import sys
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, TimeoutExpired, sh
from cuprum.unittests._sync_callback_probe_support import _COMMAND_TIMEOUT_S

mode = sys.argv[1]
root = Path(sys.argv[2])
program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name="callback-behaviour-test")
make = sh.make(program, catalogue=catalogue)
lines = []

def reap_probe_child(pid_file):
    if not pid_file.exists():
        return
    pid = int(pid_file.read_text(encoding='ascii'))
    try:
        waited, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return
    if waited == 0:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

if mode == "retained-stdout":
    from cuprum.unittests._sync_callback_probe_support import (
        _RETAINED_STDOUT_COMMAND,
        retained_stdout_writer,
    )

    with retained_stdout_writer() as writer:
        command = make(
            "-I", "-S", "-c", _RETAINED_STDOUT_COMMAND,
            writer.address, b"first\nsecond".hex(),
        )
        try:
            command.run_sync(
                timeout=_COMMAND_TIMEOUT_S,
                output=RunOutputOptions(capture=True, on_line=lines.append),
            )
        except TimeoutExpired as error:
            writer.assert_retained()
            assert error.stdout == "first\nsecond", (
                f"timeout lost finalized partial output: {error.stdout!r}"
            )
            assert [line.text for line in lines] == ["first"], (
                f"finalization must skip a callback after cancellation: {lines!r}"
            )
        else:
            raise AssertionError("the live writer must force timeout")
    writer.assert_released()
    print("partial capture preserved and callback skipped", flush=True)
elif mode == "pipeline":
    first_pid = root / "first.pid"
    second_pid = root / "second.pid"
    callback_started = root / "callback-started"

    async def suppress_cancellation(event):
        callback_started.write_text(event.text, encoding='ascii')
        while True:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                continue

    first = make(
        "-c",
        "import os, sys, time; "
        "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
        "print('pipeline-line', flush=True); time.sleep(30)",
        str(first_pid),
    )
    second = make(
        "-c",
        "import os, sys; "
        "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
        "[print(line, end='', flush=True) for line in sys.stdin]",
        str(second_pid),
    )
    try:
        try:
            (first | second).run_sync(
                timeout=_COMMAND_TIMEOUT_S,
                output=RunOutputOptions(capture=True, on_line=suppress_cancellation),
            )
        except TimeoutExpired:
            for pid_path in (first_pid, second_pid):
                assert pid_path.exists(), f'pipeline stage did not publish {pid_path}'
                pid = int(pid_path.read_text(encoding='ascii'))
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                raise AssertionError(f'pipeline child {pid} survived TimeoutExpired')
            assert callback_started.exists(), 'the pipeline callback did not run'
        else:
            raise AssertionError('a live pipeline stage must force timeout')
    finally:
        reap_probe_child(first_pid)
        reap_probe_child(second_pid)
    print('pipeline callback cancellation and child cleanup verified', flush=True)
elif mode == "late-failure":
    pid_file = root / "child.pid"
    handler_messages = []

    async def fail_after_cancel(_event):
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _loop, context: handler_messages.append(context.get('message'))
        )
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise ValueError('late callback failure')

    command = make(
        "-c",
        "import os, sys, time; "
        "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
        "print('late-failure-line', flush=True); time.sleep(30)",
        str(pid_file),
    )
    try:
        try:
            command.run_sync(
                timeout=_COMMAND_TIMEOUT_S,
                output=RunOutputOptions(capture=True, on_line=fail_after_cancel),
            )
        except TimeoutExpired:
            assert handler_messages == [
                'line callback failed after reader cancellation'
            ], (
                f'late failure must reach the loop handler once: {handler_messages!r}'
            )
            pid = int(pid_file.read_text(encoding='ascii'))
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError(f'command child {pid} survived TimeoutExpired')
        else:
            raise AssertionError('the live command must force timeout')
    finally:
        reap_probe_child(pid_file)
    print('late callback failure was handled once', flush=True)
else:
    raise AssertionError(f'unknown probe mode {mode!r}')
"""


@pytest.mark.skipif(os.name != "posix", reason="uses process-group cleanup")
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("retained-stdout", id="cancelled-finalization"),
        pytest.param("pipeline", id="pipeline-run-sync"),
        pytest.param("late-failure", id="callback-late-error"),
    ],
)
def test_sync_callback_failure_and_shutdown_behaviour(
    tmp_path: Path,
    mode: str,
) -> None:
    """Callback cancellation leaves output, failures and children observable."""
    result = run_isolated_sync_probe(_DRIVER, [mode, str(tmp_path)])
    assert result.returncode == 0, (
        f"{mode} probe must satisfy its cleanup and callback assertions; "
        f"stdout={result.stdout!r}; stderr={result.stderr!r}"
    )
    if mode == "retained-stdout":
        assert "partial capture preserved and callback skipped" in result.stdout, (
            f"the probe must confirm partial capture preservation: {result.stdout!r}"
        )
    elif mode == "pipeline":
        assert (
            "pipeline callback cancellation and child cleanup verified" in result.stdout
        ), f"the probe must confirm pipeline cleanup: {result.stdout!r}"
        assert "shutdown abandoned pending tasks count=" in result.stderr, (
            f"the abandoned callback must report a pending count: {result.stderr!r}"
        )
    else:
        assert "late callback failure was handled once" in result.stdout, (
            f"the probe must confirm late failure handling: {result.stdout!r}"
        )
        assert "Task exception was never retrieved" not in result.stderr, (
            f"late callback failures must be retrieved: {result.stderr!r}"
        )
