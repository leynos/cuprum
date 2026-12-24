"""Bound synchronous callback executor shutdown without stranding worker threads."""

from __future__ import annotations

import os
import sys
import typing as typ

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

if typ.TYPE_CHECKING:
    from pathlib import Path

_DRIVER = r"""
import asyncio
import logging
import os
import sys
import threading
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, TimeoutExpired, sh

from cuprum.unittests._sync_callback_probe_support import _COMMAND_TIMEOUT_S

class ExpiryRecorder(logging.StreamHandler):
    def emit(self, record):
        super().emit(record)
        if getattr(record, "cuprum_action", None) == "sync_executor_shutdown_expired":
            expiries.append((record.cuprum_outcome, record.cuprum_executor_allowance_s))

expiries = []
logging.getLogger("cuprum._sync_callbacks").addHandler(ExpiryRecorder())
pid_path = Path(sys.argv[1])
cooperative = sys.argv[2] == 'cooperative'
release = threading.Event()
started = threading.Event()
if cooperative:
    release.set()

def wait_for_caller():
    started.set()
    release.wait()

async def on_line(event):
    await asyncio.to_thread(wait_for_caller)

program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name='sync-executor-shutdown')
command = sh.make(program, catalogue=catalogue)(
    '-c',
    "import os,sys,time; "
    "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
    "print('started', flush=True); "
    + ("pass" if cooperative else "time.sleep(60)"),
    str(pid_path),
)
try:
    try:
        result = command.run_sync(
            timeout=_COMMAND_TIMEOUT_S,
            output=RunOutputOptions(capture=True, on_line=on_line),
        )
    except TimeoutExpired:
        assert not cooperative, 'a completed worker must preserve normal completion'
        assert started.is_set(), 'the executor worker must be waiting for its caller'
        assert not release.is_set(), 'only return to the caller may release the worker'
        print('timeout returned before executor release', flush=True)
    else:
        assert cooperative, 'an unfinished worker must still deliver timeout'
        assert result.exit_code == 0, (
            'normal executor completion must keep command success'
        )
        assert result.stdout == 'started\n', (
            'normal completion must preserve captured output'
        )
        print('cooperative executor completed', flush=True)
    expected = [] if cooperative else [("expired", 0.25)]
    assert expiries == expected, f"expected {expected}, got {expiries}"
    child = int(pid_path.read_text(encoding='ascii'))
    try:
        os.kill(child, 0)
    except ProcessLookupError:
        pass
    else:
        raise AssertionError('the command must be reaped before run_sync returns')
finally:
    # The worker is deliberately released only after the synchronous call
    # returns. Interpreter exit then joins it, proving no thread is stranded.
    release.set()
"""


@pytest.mark.skipif(os.name != "posix", reason="uses isolated process-group cleanup")
@pytest.mark.parametrize("mode", ["default", "error", "ignore", "cooperative"])
def test_sync_executor_shutdown_returns_before_a_worker_needs_its_caller(
    tmp_path: Path,
    mode: str,
) -> None:
    """Executor joining has a bound and preserves successful thread completion."""
    result = run_isolated_sync_probe(
        _DRIVER,
        [str(tmp_path / "command.pid"), mode],
        warning_policy="default" if mode == "cooperative" else mode,
    )
    stdout, stderr = result.stdout, result.stderr
    assert result.returncode == 0, (
        "the isolated executor probe must return and join its released worker; "
        f"stdout={stdout!r}; stderr={stderr!r}"
    )
    expected = (
        "cooperative executor completed"
        if mode == "cooperative"
        else "timeout returned before executor release"
    )
    assert expected in stdout, (
        f"the probe must confirm {mode} behaviour; got {stdout!r}"
    )
    if mode != "cooperative":
        assert "synchronous callback executor shutdown allowance expired" in stderr, (
            f"a timed-out join must retain its diagnostic; got {stderr!r}"
        )
    if mode == "default" and sys.version_info[:3] >= (3, 12, 3):
        assert "The executor did not finish" in stderr, (
            f"ordinary executor timeout warnings must remain visible; got {stderr!r}"
        )
    elif mode == "cooperative":
        assert "executor" not in stderr, (
            f"completed executor work must need no abandonment warning; got {stderr!r}"
        )
    elif mode == "ignore":
        assert "RuntimeWarning" not in stderr, (
            f"ignored executor warnings must remain suppressed; got {stderr!r}"
        )
