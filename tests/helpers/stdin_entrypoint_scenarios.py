"""Entry-point scenarios for the standalone-command stdin default.

:mod:`tests.helpers.stdin_default_scenarios` establishes the contract through
``run_sync``. This module asks whether every *other* standalone entry point
resolves the same plan: ``run``, ``run_bytes``, ``lines``, and both owned
handles. Each reaches ``_build_subprocess_execution`` through a different
public method, so a route that resolved its own stdin would show up here and
nowhere else.

The parent's stdin is the same held-open pipe, installed by
:mod:`tests.helpers.parent_stdin_pipe`, so a child that inherited it would
block until its deadline. The child records what it read into a file, which
keeps the observation independent of capture and echo — the owned byte handle
in particular may truncate a live reader once settlement begins.

Every entry point shares one assertion and one driver, so the cases differ only
in the method they call. The owned byte handle's wait is awaited *before* its
readers are drained, because a child blocked on an inherited pipe never closes
its streams and a reader-first order would park the scenario where no deadline
could reach it.
"""

from __future__ import annotations

import asyncio
import collections.abc as cabc
import functools
import sys
import typing as typ

from tests.helpers.live_byte_support import require
from tests.helpers.parent_stdin_pipe import ParentStdinPipe
from tests.helpers.stdin_default_scenarios import (
    EMPTY_REPR,
    INNER_DEADLINE_S,
    TempDir,
    command,
    main,
    read_record,
    record_path,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum.sh import SafeCmd


async def _drive_run(cmd: SafeCmd) -> None:
    """Drive ``run()`` to completion."""
    await cmd.run(timeout=INNER_DEADLINE_S)


async def _drive_run_bytes(cmd: SafeCmd) -> None:
    """Drive ``run_bytes()`` to completion."""
    await cmd.run_bytes(timeout=INNER_DEADLINE_S)


async def _drive_lines(cmd: SafeCmd) -> None:
    """Drive ``lines()`` to completion."""
    async for _event in cmd.lines(timeout=INNER_DEADLINE_S):
        pass


async def _drive_start(cmd: SafeCmd) -> None:
    """Drive the owned text handle to completion."""
    handle = await cmd.start()
    await handle.wait(timeout=INNER_DEADLINE_S)


async def _drive_start_bytes(cmd: SafeCmd) -> None:
    """Drive the owned byte handle, waiting before draining its readers."""
    handle = await cmd.start_bytes()
    await handle.wait(timeout=INNER_DEADLINE_S)
    async for _chunk in handle.stdout:
        pass
    async for _chunk in handle.stderr:
        pass


#: An async driver: it takes the command and completes one entry point.
type _AsyncDriver = cabc.Callable[[SafeCmd], cabc.Coroutine[object, object, None]]

#: The asynchronous entry points, keyed by the method a scenario names. Each is
#: driven inside ``asyncio.run`` because it needs a running loop.
_ASYNC_DRIVERS: dict[str, _AsyncDriver] = {
    "run": _drive_run,
    "run_bytes": _drive_run_bytes,
    "lines": _drive_lines,
    "start": _drive_start,
    "start_bytes": _drive_start_bytes,
}


def _drive_run_sync(cmd: SafeCmd) -> None:
    """Drive ``run_sync()`` to completion."""
    cmd.run_sync(timeout=INNER_DEADLINE_S)


def _drive_run_bytes_sync(cmd: SafeCmd) -> None:
    """Drive ``run_bytes_sync()`` to completion."""
    cmd.run_bytes_sync(timeout=INNER_DEADLINE_S)


#: The synchronous entry points. They create and own a loop, so they refuse to
#: run under ``asyncio.run`` and are called directly instead.
_SYNC_DRIVERS: dict[str, cabc.Callable[[SafeCmd], None]] = {
    "run_sync": _drive_run_sync,
    "run_bytes_sync": _drive_run_bytes_sync,
}


def _drive(record: Path, method: str) -> None:
    """Drive the entry point named by *method* against the recording child."""
    cmd = command(record)
    sync_driver = _SYNC_DRIVERS.get(method)
    if sync_driver is not None:
        sync_driver(cmd)
        return
    asyncio.run(_ASYNC_DRIVERS[method](cmd))


def _assert_reads_eof(label: str, record_name: str, method: str) -> None:
    """Assert one entry point's child reads zero bytes on a held-open parent."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, record_name)
        _drive(record, method)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"{label} must read zero bytes, but the child read {observed}",
    )


_PIPELINE_HEAD_SOURCE = (
    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(repr(sys.stdin.read()))"
)


def _pipeline_head_reads_eof() -> None:
    """Assert a pipeline head reads zero bytes under a held-open parent pipe.

    The head has always been ``/dev/null``, but a change to the standalone
    default could make it inherit through shared spawn code. This asks the
    question under the same controlled parent the standalone cases use, so the
    answer does not depend on the runner's own stdin already being at EOF.
    """
    from cuprum import Program, ProgramCatalogue, ScopeConfig, scoped, sh

    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "pipeline-head")
        program = Program(sys.executable)
        catalogue = ProgramCatalogue.from_programs(program, name="stdin-pipeline")
        python = sh.make(program, catalogue=catalogue)
        head = python("-c", _PIPELINE_HEAD_SOURCE, str(record))
        tail = python("-c", "pass")
        with scoped(ScopeConfig(allowlist=frozenset([program]))):
            (head | tail).run_sync(timeout=INNER_DEADLINE_S)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"a pipeline head must read zero bytes, but the child read {observed}",
    )


#: Scenario name to ``(label, record name, entry-point method)``. The table is
#: the whole difference between the entry-point cases; the assertion and the
#: driver above are shared, so a new entry point is one row rather than another
#: near-identical function.
_ENTRY_POINTS: dict[str, tuple[str, str, str]] = {
    "run_reads_eof": ("run()", "run", "run"),
    "run_bytes_reads_eof": ("run_bytes()", "run-bytes", "run_bytes"),
    "run_sync_reads_eof": ("run_sync()", "run-sync", "run_sync"),
    "run_bytes_sync_reads_eof": (
        "run_bytes_sync()",
        "run-bytes-sync",
        "run_bytes_sync",
    ),
    "lines_reads_eof": ("lines()", "lines", "lines"),
    "start_reads_eof": ("start()", "start", "start"),
    "start_bytes_reads_eof": ("start_bytes()", "start-bytes", "start_bytes"),
}

_SCENARIOS: dict[str, cabc.Callable[[], None]] = {
    name: functools.partial(_assert_reads_eof, label, record_name, method)
    for name, (label, record_name, method) in _ENTRY_POINTS.items()
}
_SCENARIOS["pipeline_head_reads_eof"] = _pipeline_head_reads_eof


if __name__ == "__main__":
    sys.exit(main(sys.argv, _SCENARIOS))
