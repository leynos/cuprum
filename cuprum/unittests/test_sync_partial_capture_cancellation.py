"""Preserve captured partial lines during synchronous timeout finalization."""

from __future__ import annotations

import sys
import typing as typ

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

if typ.TYPE_CHECKING:
    from pathlib import Path

_DRIVER = r'''
import ctypes
import os
import signal
import sys
from pathlib import Path

from cuprum import Program, ProgramCatalogue, RunOutputOptions, TimeoutExpired, sh

# Adoption is confined to this fresh interpreter. It gives the probe ownership
# of the orphaned pipe holder so even a failed assertion leaves nothing alive.
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(36, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "could not enable test child subreaping")

worker_file = Path(sys.argv[1])
script = r"""
import os
import sys
import time
ready_read, ready_write = os.pipe()
worker = os.fork()
if worker == 0:
    os.close(ready_read)
    with open(sys.argv[1], 'w', encoding='ascii') as marker:
        marker.write(str(os.getpid()))
    os.write(ready_write, b'1')
    os.close(ready_write)
    time.sleep(60)
    os._exit(0)
os.close(ready_write)
assert os.read(ready_read, 1) == b'1', 'the worker must hold stdout before the deadline'
os.close(ready_read)
sys.stdout.write('partial')
sys.stdout.flush()
time.sleep(60)
"""
program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name="partial-capture-timeout")
command = sh.make(program, catalogue=catalogue)("-c", script, str(worker_file))
lines = []

try:
    try:
        command.run_sync(
            timeout=0.5,
            output=RunOutputOptions(capture=True, on_line=lines.append),
        )
    except TimeoutExpired as error:
        assert worker_file.exists(), 'the descendant must have armed before the timeout'
        worker = int(worker_file.read_text(encoding='ascii'))
        waited, _ = os.waitpid(worker, os.WNOHANG)
        assert waited == 0, (
            'the descendant must hold the pipe when capture is finalized'
        )
        assert error.stdout == 'partial', (
            f'timeout lost finalized partial output: {error.stdout!r}'
        )
        assert not lines, (
            f'cancelled finalization must skip new line hooks: {lines!r}'
        )
    else:
        raise AssertionError('the live pipe holder must force a collection timeout')
finally:
    if worker_file.exists():
        worker = int(worker_file.read_text(encoding='ascii'))
        try:
            # This adopted child remains unreaped until this owner collects it,
            # so its PID cannot identify a replacement during the signal.
            waited, _ = os.waitpid(worker, os.WNOHANG)
            if waited == 0:
                os.kill(worker, signal.SIGKILL)
                os.waitpid(worker, 0)
        except ChildProcessError:
            pass
        try:
            os.waitpid(worker, os.WNOHANG)
        except ChildProcessError:
            pass
        else:
            raise AssertionError('the test must reap its inherited pipe holder')
print('partial capture preserved and descendant reaped', flush=True)
'''


@pytest.mark.skipif(sys.platform != "linux", reason="uses isolated child subreaping")
def test_run_sync_keeps_partial_capture_when_a_descendant_holds_stdout(
    tmp_path: Path,
) -> None:
    """Cancelling line finalization preserves captured bytes and skips hooks."""
    result = run_isolated_sync_probe(_DRIVER, [str(tmp_path / "worker.pid")])
    stdout, stderr = result.stdout, result.stderr
    assert result.returncode == 0, (
        "the isolated partial-capture probe must preserve output and reap its worker; "
        f"stdout={stdout!r}; stderr={stderr!r}"
    )
    assert "partial capture preserved and descendant reaped" in stdout, (
        f"the probe must confirm its capture and cleanup assertions; got {stdout!r}"
    )
