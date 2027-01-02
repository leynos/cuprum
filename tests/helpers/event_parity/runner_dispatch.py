"""Dispatching a cell's subject to the public entry point that runs it.

A cell's subject decides how the run is started: a single command's ``run``, a
two-stage pipeline, a byte-mode run, a concurrent pair, or ``lines()``. Each
path returns the same shape, one result per stage, so ``run_cell`` handles
them uniformly.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum.sh import ExecutionContext, RunOutputOptions
from tests.helpers.event_parity import matrix, workload
from tests.helpers.event_parity.runner_hooks import _line_callback

if typ.TYPE_CHECKING:
    from cuprum.sh import BytesCommandResult, CommandResult, SafeCmd
    from tests.helpers.event_parity.runner_types import _Journal


@dc.dataclass(frozen=True, slots=True)
class _RunInputs:
    """The inputs one cell's run needs beyond the cell itself.

    Bundling them keeps the run helpers' signatures small and states that they
    travel together: the commands to run, the execution context, and the
    journal the line callback writes into.

    Attributes
    ----------
    cell:
        The cell being run.
    commands:
        The commands to run, one per stage.
    context:
        The execution context every child runs under.
    journal:
        The journal the line callback and the ``lines()`` iterator write into.

    """

    cell: matrix.Cell
    commands: tuple[SafeCmd, ...]
    context: ExecutionContext
    journal: _Journal


def _output_options(inputs: _RunInputs) -> RunOutputOptions:
    """Build the run's output options from the cell's mode.

    Returns
    -------
    RunOutputOptions
        The capture, echo, and callback settings for the run.
    """
    return RunOutputOptions(
        capture=inputs.cell.mode.capture,
        echo=inputs.cell.mode.echo,
        # The parity oracle treats every echoed byte as functional evidence.
        delivery=None,
        on_line=_line_callback(inputs.cell, inputs.journal),
    )


def _run_concurrent(inputs: _RunInputs) -> tuple[CommandResult, ...]:
    """Run the cell's commands concurrently and return each stage's result.

    Returns
    -------
    tuple[CommandResult, ...]
        One result per command, in submission order.
    """
    from cuprum.concurrent import ConcurrentConfig, run_concurrent_sync

    config = ConcurrentConfig(
        capture=inputs.cell.mode.capture,
        echo=inputs.cell.mode.echo,
        # The parity oracle treats every echoed byte as functional evidence.
        delivery=None,
        context=inputs.context,
    )
    return tuple(run_concurrent_sync(*inputs.commands, config=config).results)


def _run_commands(inputs: _RunInputs) -> tuple[CommandResult | BytesCommandResult, ...]:
    """Run one or more commands and return one result per stage.

    A byte-mode cell returns the public ``BytesCommandResult``; every other
    cell returns a ``CommandResult``. Both carry the fields the checks read —
    the captured payload and ``started_at`` — so one return type covers both.

    Returns
    -------
    tuple[CommandResult | BytesCommandResult, ...]
        One result per stage the run produced.
    """
    if inputs.cell.is_concurrent:
        return _run_concurrent(inputs)
    output = _output_options(inputs)
    if inputs.cell.subject is matrix.Subject.PIPELINE:
        pipeline = inputs.commands[0] | inputs.commands[1]
        return tuple(pipeline.run_sync(output=output, context=inputs.context).stages)
    command = inputs.commands[0]
    if inputs.cell.subject is matrix.Subject.BYTES:
        # Retained so T4 can compare this run's start reading, and so the mode
        # rule can compare the byte result's own captured bytes with the mode.
        return (command.run_bytes_sync(output=output, context=inputs.context),)
    return (command.run_sync(output=output, context=inputs.context),)


def _run_lines(inputs: _RunInputs) -> tuple[CommandResult | None, ...]:
    """Iterate a command's lines through the public driver.

    Returns
    -------
    tuple[CommandResult | None, ...]
        The single run's result, once iteration completes.
    """
    output = _output_options(inputs)
    command = inputs.commands[0]

    async def drive() -> CommandResult | None:
        """Iterate the stream to its end and return the run's result."""
        async with command.lines(output=output, context=inputs.context) as stream:
            async for event in stream:
                inputs.journal.iterated_lines.append(event)
            return stream.result

    return (asyncio.run(drive()),)


def _scripts(cell: matrix.Cell) -> tuple[str, ...]:
    """Return the child scripts one cell runs.

    Returns
    -------
    tuple[str, ...]
        One ``-c`` script per child the cell spawns, in stage order.

    Raises
    ------
    ValueError
        If the cell's subject is not one this harness runs.
    """
    match cell.subject:
        case matrix.Subject.COMMAND | matrix.Subject.LINES:
            return (workload.command_script(),)
        case matrix.Subject.PIPELINE:
            return (workload.first_stage_script(), workload.second_stage_script())
        case matrix.Subject.BYTES:
            return (workload.bytes_script(),)
        case matrix.Subject.CONCURRENT:
            return (workload.concurrent_script(0), workload.concurrent_script(1))
        case _:
            msg = f"unknown subject: {cell.subject!r}"
            raise ValueError(msg)


def _run_inputs(
    inputs: _RunInputs,
) -> tuple[CommandResult | BytesCommandResult | None, ...]:
    """Dispatch one cell's subject to its runner.

    Returns
    -------
    tuple[CommandResult | None, ...]
        One result per stage, or the single line-iteration result.
    """
    if inputs.cell.subject is matrix.Subject.LINES:
        return _run_lines(inputs)
    return _run_commands(inputs)
