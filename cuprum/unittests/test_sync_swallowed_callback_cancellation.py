"""Keep synchronous command timeouts bounded when line hooks suppress cancel."""

from __future__ import annotations

import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - isolate the fixed timeout probe.
import sys
from pathlib import Path

import pytest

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
    awaitable = parked_forever()
    if nested_task:
        await asyncio.create_task(awaitable)
    else:
        await awaitable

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
    project_root = Path(__file__).parents[2]
    pid_path = tmp_path / "child.pid"
    callback_path = tmp_path / "callback-called"
    cancelled_path = tmp_path / "callback-cancelled"
    environment = os.environ.copy()
    current_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(project_root), current_pythonpath) if part
    )
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and literal probe.
        [
            sys.executable,
            "-c",
            _DRIVER,
            str(pid_path),
            str(callback_path),
            str(cancelled_path),
            "nested" if nested_task else "direct",
        ],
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
                "run_sync did not deliver TimeoutExpired within the external "
                f"deadline; stdout={stdout!r}; stderr={stderr!r}"
            )

    assert process.returncode == 0, (
        "the isolated run_sync probe must pass its timeout, callback and "
        f"reaping checks; stdout={stdout!r}; stderr={stderr!r}"
    )
    assert "timeout delivered and child reaped" in stdout, (
        "the isolated probe must confirm timeout delivery and child reaping; "
        f"stdout={stdout!r}"
    )
