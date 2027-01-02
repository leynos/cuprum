"""Exercise private-loop finalization through real synchronous timeouts."""

from __future__ import annotations

import os
import typing as typ

import pytest

from cuprum.unittests._sync_callback_probe_support import run_isolated_sync_probe

if typ.TYPE_CHECKING:
    from pathlib import Path

_DRIVER = """
import asyncio
import logging
import os
import sys
from pathlib import Path

from cuprum import sh
from cuprum.catalogue import ProgramCatalogue
from cuprum.program import Program
from cuprum.sh import RunOutputOptions, TimeoutExpired
from cuprum.unittests._sync_callback_probe_support import _COMMAND_TIMEOUT_S

mode, pid_file = sys.argv[1:]
actions = []
class Recorder(logging.Handler):
    def emit(self, record):
        actions.append(getattr(record, "cuprum_action", None))

logging.getLogger("cuprum._sync_callbacks").addHandler(Recorder())
program = Program(sys.executable)
catalogue = ProgramCatalogue.from_programs(program, name="finalization")
command = sh.make(program, catalogue=catalogue)(
    "-c",
    "import os, sys, time; "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "print('ready', flush=True); time.sleep(30)",
    pid_file,
)
events = []

async def suspended():
    try:
        yield
    finally:
        events.append("closing")
        while True:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                continue

generator = suspended()

async def cooperative():
    events.append("started")
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        events.append("cancelled")
        await asyncio.sleep(0.05)
        events.append("finished")
        raise

async def hook(event):
    if mode.startswith("generator"):
        await anext(generator)
        if mode == "generator-after-cancel":
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    events.append("cancelled")
    elif mode == "nested":
        await asyncio.create_task(cooperative())
    else:
        await cooperative()

try:
    command.run_sync(
        timeout=_COMMAND_TIMEOUT_S, output=RunOutputOptions(on_line=hook)
    )
except TimeoutExpired:
    pid = int(Path(pid_file).read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pass
    else:
        raise AssertionError(f"child {pid} still exists after timeout")
else:
    raise AssertionError("expected TimeoutExpired")

if mode.startswith("generator"):
    expected = ["closing"] if mode == "generator" else ["cancelled", "closing"]
    assert events == expected, f"expected {expected}, got {events}"
    assert actions.count("sync_asyncgen_shutdown_abandoned") == 1, (
        f"expected one generator abandonment warning, got {actions}"
    )
else:
    assert events == ["started", "cancelled", "finished"], (
        f"{mode} cooperative cleanup interrupted, got {events}"
    )
    assert "sync_callback_shutdown_abandoned" not in actions, (
        f"cooperative cleanup was abandoned, got {actions}"
    )
"""


@pytest.mark.skipif(os.name != "posix", reason="uses process-group cleanup")
@pytest.mark.parametrize(
    "mode", ["direct", "nested", "generator", "generator-after-cancel"]
)
def test_sync_hook_finalization(tmp_path: Path, mode: str) -> None:
    """Let cooperative cleanup finish and bound stalled generator cleanup."""
    result = run_isolated_sync_probe(_DRIVER, [mode, str(tmp_path / "child.pid")])
    assert result.returncode == 0, (
        f"{mode} probe failed: stdout={result.stdout!r}, stderr={result.stderr!r}"
    )
