"""Keep synchronous command timeouts bounded when line hooks suppress cancel."""

from __future__ import annotations

import os
import typing as typ

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

if typ.TYPE_CHECKING:
    from pathlib import Path

_DRIVER = """
import asyncio
import os
import sys
from pathlib import Path

from cuprum import sh
from cuprum.catalogue import ProgramCatalogue
from cuprum.program import Program
from cuprum.sh import RunOutputOptions, TimeoutExpired

pid_path = Path(sys.argv[1])
callback_path = Path(sys.argv[2])
cancelled_path = Path(sys.argv[3])
nested_task = sys.argv[4] == "nested"
program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name="run-sync-timeout-test")
command = sh.make(program, catalogue=catalogue)(
    "-c",
    "import os, sys, time; "
    "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
    "print('started', flush=True); time.sleep(30)",
    str(pid_path),
)

async def parked_callback(_event):
    callback_path.write_text("called", encoding="ascii")
    if nested_task:
        await asyncio.gather(*(parked_forever() for _ in range(3)))
    else:
        await parked_forever()

async def parked_forever():
    while True:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_path.write_text("cancelled", encoding="ascii")
            continue

try:
    command.run_sync(
        timeout=1.0,
        output=RunOutputOptions(on_line=parked_callback),
    )
except TimeoutExpired:
    child_pid = int(pid_path.read_text(encoding="ascii"))
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        pass
    else:
        raise AssertionError(
            f"run_sync raised TimeoutExpired before reaping child {child_pid}"
        )
    if callback_path.read_text(encoding="ascii") != "called":
        raise AssertionError("the async on_line callback did not run")
    if cancelled_path.read_text(encoding="ascii") != "cancelled":
        raise AssertionError("the callback did not suppress cancellation")
    print("timeout delivered and child reaped", flush=True)
else:
    raise AssertionError("run_sync returned without its expected timeout")
"""


@pytest.mark.skipif(os.name != "posix", reason="uses process-group cleanup")
@pytest.mark.parametrize(
    "nested_task",
    [pytest.param(False, id="direct-callback"), pytest.param(True, id="nested-task")],
)
def test_run_sync_delivers_timeout_when_on_line_suppresses_cancellation(
    tmp_path: Path,
    nested_task: bool,
) -> None:
    """A parked async callback cannot prevent timeout delivery or child reaping."""
    pid_path = tmp_path / "child.pid"
    callback_path = tmp_path / "callback-called"
    cancelled_path = tmp_path / "callback-cancelled"
    result = run_isolated_sync_probe(
        _DRIVER,
        [
            str(pid_path),
            str(callback_path),
            str(cancelled_path),
            "nested" if nested_task else "direct",
        ],
    )
    stdout, stderr = result.stdout, result.stderr
    assert result.returncode == 0, (
        "the isolated run_sync probe must pass its timeout, callback and "
        f"reaping checks; stdout={stdout!r}; stderr={stderr!r}"
    )
    warning_prefix = "synchronous line callback shutdown abandoned pending tasks count="
    assert stderr.count(warning_prefix) == 1, (
        "an uncooperative callback must produce one bounded shutdown warning; "
        f"stderr={stderr!r}"
    )
    warning = next(line for line in stderr.splitlines() if warning_prefix in line)
    pending_count = int(warning.rsplit("count=", 1)[1])
    expected_pending = 3 if nested_task else 1
    assert pending_count >= expected_pending, (
        "the warning must report stubborn callback tasks; "
        f"warning={warning!r}; expected_at_least={expected_pending}"
    )
    assert "timeout delivered and child reaped" in stdout, (
        "the isolated probe must confirm timeout delivery and child reaping; "
        f"stdout={stdout!r}"
    )
