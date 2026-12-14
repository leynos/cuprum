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

Each scenario is bounded by its own deadline. The owned byte handle's wait is
awaited *before* its readers are drained, because a child blocked on an
inherited pipe never closes its streams and a reader-first order would park the
scenario where no deadline could reach it.
"""

from __future__ import annotations

import asyncio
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
    import collections.abc as cabc
    from pathlib import Path


async def _run_once(record: Path) -> None:
    """Drive ``run()`` once."""
    await command(record).run(timeout=INNER_DEADLINE_S)


def _run_reads_eof() -> None:
    """Assert the asynchronous text route reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "run")
        asyncio.run(_run_once(record))
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"run() must read zero bytes, but the child read {observed}",
    )


async def _run_bytes_once(record: Path) -> None:
    """Drive ``run_bytes()`` once."""
    await command(record).run_bytes(timeout=INNER_DEADLINE_S)


def _run_bytes_reads_eof() -> None:
    """Assert the asynchronous byte route reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "run-bytes")
        asyncio.run(_run_bytes_once(record))
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"run_bytes() must read zero bytes, but the child read {observed}",
    )


def _run_sync_reads_eof() -> None:
    """Assert the synchronous text route reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "run-sync")
        command(record).run_sync(timeout=INNER_DEADLINE_S)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"run_sync() must read zero bytes, but the child read {observed}",
    )


def _run_bytes_sync_reads_eof() -> None:
    """Assert the synchronous byte route reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "run-bytes-sync")
        command(record).run_bytes_sync(timeout=INNER_DEADLINE_S)
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"run_bytes_sync() must read zero bytes, but the child read {observed}",
    )


async def _lines_once(record: Path) -> None:
    """Drive ``lines()`` to completion."""
    async for _event in command(record).lines(timeout=INNER_DEADLINE_S):
        pass


def _lines_reads_eof() -> None:
    """Assert line iteration reads zero bytes and completes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "lines")
        asyncio.run(_lines_once(record))
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"lines() must read zero bytes, but the child read {observed}",
    )


async def _start_once(record: Path) -> None:
    """Drive the owned text handle."""
    handle = await command(record).start()
    await handle.wait(timeout=INNER_DEADLINE_S)


def _start_reads_eof() -> None:
    """Assert the owned text handle reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "start")
        asyncio.run(_start_once(record))
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"start() must read zero bytes, but the child read {observed}",
    )


async def _start_bytes_once(record: Path) -> None:
    """Drive the owned byte handle, waiting before draining its readers."""
    handle = await command(record).start_bytes()
    await handle.wait(timeout=INNER_DEADLINE_S)
    async for _chunk in handle.stdout:
        pass
    async for _chunk in handle.stderr:
        pass


def _start_bytes_reads_eof() -> None:
    """Assert the owned byte handle reads zero bytes."""
    with ParentStdinPipe(), TempDir() as directory:
        record = record_path(directory, "start-bytes")
        asyncio.run(_start_bytes_once(record))
        observed = read_record(record)
    require(
        observed == EMPTY_REPR,
        f"start_bytes() must read zero bytes, but the child read {observed}",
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
        catalogue = ProgramCatalogue.from_programs(
            Program(sys.executable), name="stdin-pipeline"
        )
        program = Program(sys.executable)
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


_SCENARIOS: dict[str, cabc.Callable[[], None]] = {
    "run_reads_eof": _run_reads_eof,
    "run_bytes_reads_eof": _run_bytes_reads_eof,
    "run_sync_reads_eof": _run_sync_reads_eof,
    "run_bytes_sync_reads_eof": _run_bytes_sync_reads_eof,
    "lines_reads_eof": _lines_reads_eof,
    "start_reads_eof": _start_reads_eof,
    "start_bytes_reads_eof": _start_bytes_reads_eof,
    "pipeline_head_reads_eof": _pipeline_head_reads_eof,
}


if __name__ == "__main__":
    sys.exit(main(sys.argv, _SCENARIOS))
