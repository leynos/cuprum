"""Execute one cell and return everything it observed.

The runner is the only place a real child is spawned for this suite. It builds
the commands, registers one hook per recorder so no two hooks share state,
installs an injected wall clock that advances by one per read, and returns a
``CellRun`` — the raw material the checks judge.

The work is split across neighbouring modules so each stays within the
repository's file-size ceiling. The recorders, hooks, and clocks live in
:mod:`tests.helpers.event_parity.runner_hooks`; the command, context, and
result plumbing lives in :mod:`tests.helpers.event_parity.runner_support`; the
run's types live in :mod:`tests.helpers.event_parity.runner_types`, which this
module re-exports so every existing import keeps working.
"""

from __future__ import annotations

import pathlib
import tempfile
import typing as typ

from tests.helpers.event_parity import checks, matrix
from tests.helpers.event_parity.runner_hooks import _Recorder, _StepClock
from tests.helpers.event_parity.runner_support import (
    _hook_is_active,
    _prepare,
    _read_witnesses,
    _result_capture,
    _run_under_clock,
)
from tests.helpers.event_parity.runner_types import (
    CellRun,
    JournalEntry,
    StageWitness,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types

    from cuprum.events import ExecEvent


def fresh_workdir() -> pathlib.Path:
    """Return a new temporary directory for one cell's children.

    Returns
    -------
    pathlib.Path
        An empty directory outside the repository.
    """
    return pathlib.Path(tempfile.mkdtemp(prefix="event-parity-"))


def _active_events(
    recorders: cabc.Mapping[str, _Recorder],
    kind: matrix.HookKind,
) -> dict[str, tuple[ExecEvent, ...]]:
    """Return only the recorders whose hook the cell registers.

    Returns
    -------
    dict[str, tuple[ExecEvent, ...]]
        The recorded events, keyed by hook name.
    """
    return {
        name: record.events()
        for name, record in recorders.items()
        if _hook_is_active(kind, name)
    }


def run_cell(
    cell: matrix.Cell,
    workdir: pathlib.Path,
    clock_modules: cabc.Sequence[types.ModuleType],
) -> CellRun:
    """Run one cell and return everything it observed.

    Parameters
    ----------
    cell:
        The combination to run.
    workdir:
        An empty directory the children run in.
    clock_modules:
        The observation modules whose ``time`` name is replaced with the
        injected clock. The caller supplies them because which module owns the
        pipeline clock differs between historical trees.

    Returns
    -------
    CellRun
        The events, journal, clock readings, callback deliveries, captured and
        echoed text, and per-stage witnesses.
    """
    staged = _prepare(cell, workdir)
    clock = _StepClock()
    results = _run_under_clock(clock_modules, (clock, _StepClock(base=0.0)), staged)
    witnesses = _read_witnesses(workdir, staged.stages)
    return CellRun(
        cell=cell,
        workdir=workdir,
        events_by_hook=_active_events(staged.recorders, cell.hook),
        journal=tuple(staged.journal.entries),
        clock_readings=tuple(clock.readings),
        callback_lines=tuple(staged.journal.callback_lines),
        echoed=(staged.stdout_sink.getvalue(), staged.stderr_sink.getvalue()),
        started_at=tuple(result.started_at for result in results if result is not None),
        captured=tuple(_result_capture(result) for result in results),
        witnesses=witnesses,
        results=results,
        expectation=checks.build_expectation(cell, workdir, staged.scripts, witnesses),
    )


__all__ = [
    "CellRun",
    "JournalEntry",
    "StageWitness",
    "fresh_workdir",
    "run_cell",
]
