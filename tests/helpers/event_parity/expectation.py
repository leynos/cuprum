"""The fixed expectation one cell's run is judged against.

Split from :mod:`tests.helpers.event_parity.spec` so each module stays within
the repository's file-size ceiling. ``build_expectation`` fixes every literal a
run must produce — programme, argv, cwd, env, the two mode spellings, the base
tags, and each stage's expected lines and pipeline tags — so a rule compares an
event against what the *workload* says rather than against the run itself.
"""

from __future__ import annotations

import os
import sys
import typing as typ
from pathlib import Path

from cuprum.context.env_overlay import EnvMode
from tests.helpers.event_parity import matrix, workload
from tests.helpers.event_parity.spec import Expectation, StageExpectation

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import StageWitness


def _stage_count(cell: matrix.Cell) -> int:
    """Return how many stages a cell's subject runs.

    Returns
    -------
    int
        The number of children the cell spawns.
    """
    return workload.stage_count(cell.subject.value)


def _stage_lines(
    subject: str,
    stage: int,
    stream: str,
) -> tuple[str, ...]:
    """Return the lines one (stage, stream) delivers as *line events*.

    A pipeline's interior stdout is relayed into the next stage and discarded
    there, so it produces no line event even though the child wrote it.

    Returns
    -------
    tuple[str, ...]
        The lines this (stage, stream) must deliver as line events.
    """
    interior_stdout = (
        subject == matrix.Subject.PIPELINE.value and stage == 0 and stream == "stdout"
    )
    if interior_stdout:
        return ()
    return workload.literal_lines(subject, stage)[stream]


def build_expectation(
    cell: matrix.Cell,
    workdir: Path,
    scripts: cabc.Sequence[str],
    witnesses: cabc.Sequence[StageWitness],
) -> Expectation:
    """Build the literal expectation for one completed cell.

    Parameters
    ----------
    cell:
        The cell that ran.
    workdir:
        The directory the children ran in.
    scripts:
        The ``-c`` scripts, one per stage, in stage order.
    witnesses:
        The witnesses the children wrote, in stage order.

    Returns
    -------
    Expectation
        The literals every emitted event is judged against.
    """
    program = str(Path(sys.executable))
    subject = cell.subject.value
    witness_pids = [witness.pid for witness in witnesses]
    stages = tuple(
        StageExpectation(
            index=index,
            argv=(program, "-I", "-c", script),
            pid=witness_pids[index] if index < len(witness_pids) else None,
            stdout=_stage_lines(subject, index, "stdout"),
            stderr=_stage_lines(subject, index, "stderr"),
            pipeline_tags=(
                {"pipeline_stage_index": index, "pipeline_stages": len(scripts)}
                if subject == matrix.Subject.PIPELINE.value
                else None
            ),
        )
        for index, script in enumerate(scripts)
    )
    return Expectation(
        program=program,
        project="runtime-tests",
        cwd=Path(os.path.realpath(workdir)),
        env={workload.PARITY_VARIABLE: workload.PARITY_VALUE},
        capture_mode="bytes" if cell.is_byte_mode else "text",
        # ``ExecutionContext`` defaults to ``EnvMode.OVERLAY`` and the harness
        # supplies no per-call policy, so every run composes OVERLAY with the
        # ambient context's mode and reports it as the literal "overlay".
        env_mode=EnvMode.OVERLAY.value,
        tags={
            "project": "runtime-tests",
            "capture": cell.mode.capture,
            "echo": cell.mode.echo,
            "echo_stdout": cell.mode.echo,
            "echo_stderr": cell.mode.echo,
        },
        is_silent=cell.is_silent,
        stages=stages,
    )
