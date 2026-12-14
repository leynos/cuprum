"""Preparing and running one cell: commands, context, clocks, and results.

The runner splits its work here. This module builds the commands, execution
context, and output options a cell runs with, dispatches the run to the right
public entry point, and installs the injected clocks around it. The recorders
and hooks it wires live in :mod:`tests.helpers.event_parity.runner_hooks`.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import io
import types
import typing as typ

from cuprum import ScopeConfig, scoped, sh
from cuprum.sh import ExecutionContext
from tests.helpers.catalogue import build_python_catalogue_env
from tests.helpers.event_parity import matrix, workload
from tests.helpers.event_parity.runner_dispatch import (
    _run_inputs,
    _RunInputs,
    _scripts,
)
from tests.helpers.event_parity.runner_hooks import (
    _HookSet,
    _observe_hooks,
    _Recorder,
    _StepClock,
)
from tests.helpers.event_parity.runner_types import StageWitness, _Journal

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from cuprum.catalogue import ProgramCatalogue
    from cuprum.events import ExecHook
    from cuprum.sh import BytesCommandResult, CommandResult, SafeCmd


def _context(
    workdir: pathlib.Path,
    stdout_sink: typ.IO[str],
    stderr_sink: typ.IO[str],
    *,
    lines_iterated: bool,
) -> ExecutionContext:
    """Build the execution context every child of a cell runs under.

    Returns
    -------
    ExecutionContext
        The context with the cell's directory, environment, and sinks.
    """
    return ExecutionContext(
        cwd=workdir,
        env={workload.PARITY_VARIABLE: workload.PARITY_VALUE},
        stdout_sink=stdout_sink,
        stderr_sink=stderr_sink,
        tags={workload.LINES_TAG: True} if lines_iterated else None,
    )


def _read_witnesses(
    workdir: pathlib.Path,
    stages: int,
) -> tuple[StageWitness, ...]:
    """Read every witness a cell's children wrote, in stage order.

    Returns
    -------
    tuple[StageWitness, ...]
        One witness per child that wrote one.
    """
    witnesses: list[StageWitness] = []
    for stage in range(stages):
        path = workload.witness_path(workdir, stage)
        if not path.exists():
            continue
        record = workload.read_witness(path)
        witnesses.append(
            StageWitness(
                pid=typ.cast("int", record["pid"]),
                cwd=typ.cast("str", record["cwd"]),
                parity=typ.cast("str | None", record.get("parity")),
                saw_peer=bool(record.get("saw_peer", False)),
            )
        )
    return tuple(witnesses)


def _result_capture(
    result: CommandResult | BytesCommandResult | None,
) -> tuple[str | None, str | None]:
    """Return one result's captured text, or ``(None, None)``.

    A byte run returns its child's own bytes; decoding them reproduces the text
    a text run would have captured, so the mode rule can compare either mode by
    the same expected text. ``None`` on a single stream stays ``None``, which
    is how "not captured" and "captured and empty" stay distinguishable.

    This is the *decoded* view. A byte run's raw bytes are kept separately by
    :func:`_result_capture_raw`, because decoding with ``errors="replace"``
    maps every undecodable byte to the same replacement character, so two
    distinct invalid bytes compare equal here.

    Returns
    -------
    tuple[str | None, str | None]
        The stdout and stderr text, each ``None`` when not captured.
    """
    if result is None:
        return (None, None)
    return (
        _decoded_or_none(result.stdout),
        _decoded_or_none(result.stderr),
    )


def _result_capture_raw(
    result: CommandResult | BytesCommandResult | None,
) -> tuple[bytes | None, bytes | None]:
    """Return one result's captured payload as raw bytes, or ``(None, None)``.

    A byte run's payload is already bytes; a text run's is encoded back so the
    same comparison can read either. Kept separate from the decoded view so a
    byte-mode cell is compared against the workload's own bytes, where two
    different invalid bytes cannot collapse to one replacement character.

    Returns
    -------
    tuple[bytes | None, bytes | None]
        The stdout and stderr bytes, each ``None`` when not captured.
    """
    if result is None:
        return (None, None)
    return (
        _encoded_or_none(result.stdout),
        _encoded_or_none(result.stderr),
    )


def _decoded_or_none(payload: str | bytes | None) -> str | None:
    """Return one captured payload as text, or ``None`` when it was not captured.

    Returns
    -------
    str | None
        The decoded text, or ``None`` when the stream was not captured.
    """
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    return payload.decode("utf-8", errors="replace")


def _encoded_or_none(payload: str | bytes | None) -> bytes | None:
    """Return one captured payload as bytes, or ``None`` when it was not captured.

    Returns
    -------
    bytes | None
        The payload's own bytes, or ``None`` when the stream was not captured.
    """
    return None if payload is None else _encoded(payload)


def _encoded(payload: str | bytes) -> bytes:
    """Return one captured payload as bytes.

    Returns
    -------
    bytes
        The payload's own bytes, encoding a text run's value.
    """
    return payload.encode("utf-8") if isinstance(payload, str) else payload


@dc.dataclass(slots=True)
class _Staged:
    """Everything one cell's run needs, prepared before the clock is installed.

    Splitting preparation from execution states that the clock must be
    installed only once all of this exists: the observation modules read their
    ``time`` name when a run starts, not when the harness is imported.

    Attributes
    ----------
    cell:
        The cell being run.
    scripts:
        One ``-c`` script per stage.
    stages:
        How many stages the cell runs.
    catalogue:
        The interpreter catalogue the commands were built against.
    commands:
        The commands to run.
    context:
        The execution context every child runs under.
    journal:
        The journal the line callback writes into.
    stdout_sink:
        The sink echoed stdout is mirrored to.
    stderr_sink:
        The sink echoed stderr is mirrored to.
    recorders:
        One recorder per hook name.
    hooks:
        The hooks the cell registers.

    """

    cell: matrix.Cell
    scripts: tuple[str, ...]
    stages: int
    catalogue: ProgramCatalogue
    commands: tuple[SafeCmd, ...]
    context: ExecutionContext
    journal: _Journal
    stdout_sink: io.StringIO
    stderr_sink: io.StringIO
    recorders: dict[str, _Recorder]
    hooks: tuple[ExecHook, ...]

    def inputs(self) -> _RunInputs:
        """Return the bundled inputs the run helpers take.

        Returns
        -------
        _RunInputs
            The cell, commands, context, and journal, bundled.
        """
        return _RunInputs(
            cell=self.cell,
            commands=self.commands,
            context=self.context,
            journal=self.journal,
        )


def _prepare(cell: matrix.Cell, workdir: pathlib.Path) -> _Staged:
    """Build the commands, context, hooks, and journal one cell runs with.

    Returns
    -------
    _Staged
        Everything the run needs, before the clock is installed.
    """
    env = build_python_catalogue_env()
    scripts = _scripts(cell)
    stages = workload.stage_count(cell.subject.value)
    stdout_sink, stderr_sink = io.StringIO(), io.StringIO()
    journal = _Journal()
    recorders = {"sync": _Recorder(), "async": _Recorder(), "awaitable": _Recorder()}
    hooks = _observe_hooks(
        _HookSet(
            recorders=recorders,
            journal=journal,
            all_exited=asyncio.Event(),
            exit_count=stages,
        ),
        cell.hook,
    )
    return _Staged(
        cell=cell,
        scripts=scripts,
        stages=stages,
        catalogue=env.catalogue,
        commands=workload.build_interpreter_commands(env, *scripts),
        context=_context(
            workdir,
            stdout_sink,
            stderr_sink,
            lines_iterated=cell.subject is matrix.Subject.LINES,
        ),
        journal=journal,
        stdout_sink=stdout_sink,
        stderr_sink=stderr_sink,
        recorders=recorders,
        hooks=hooks,
    )


def _run_under_clock(
    clock_modules: cabc.Sequence[types.ModuleType],
    clocks: tuple[_StepClock, _StepClock],
    staged: _Staged,
) -> tuple[CommandResult | BytesCommandResult | None, ...]:
    """Install the injected clocks, run the cell, and restore the modules.

    Returns
    -------
    tuple[CommandResult | BytesCommandResult | None, ...]
        One result per stage the run produced. A byte-mode cell's result is a
        ``BytesCommandResult``.
    """
    wall, monotonic = clocks
    saved: list[tuple[types.ModuleType, object]] = [
        (module, module.time) for module in clock_modules
    ]
    try:
        for module in clock_modules:
            # Replacing the clock module's ``time`` name is the injection seam
            # the production code reads; ty cannot see it on a bare module
            # object, so the write is scoped-ignored with this reason.
            module.time = types.SimpleNamespace(  # ty: ignore[unresolved-attribute] - injection seam
                time=wall, monotonic=monotonic, perf_counter=monotonic
            )
        with contextlib.ExitStack() as stack:
            stack.enter_context(_pinned_backend())
            stack.enter_context(
                scoped(ScopeConfig(allowlist=staged.catalogue.allowlist))
            )
            for hook in staged.hooks:
                stack.enter_context(sh.observe(hook))
            return _run_inputs(staged.inputs())
    finally:
        for module, original in saved:
            # Restoring the same seam, for the reason above.
            module.time = original  # ty: ignore[unresolved-attribute] - injection seam


@contextlib.contextmanager
def _pinned_backend() -> cabc.Iterator[None]:
    """Pin the pure-Python stream backend for one cell, then restore the prior one.

    The backend is resolved from ``CUPRUM_STREAM_BACKEND`` and cached for the
    process, so a cell run would otherwise depend on the ambient environment and
    on whether the optional extension happens to be installed: an ``auto``
    resolution would choose Rust where the extension is present and Python where
    it is not (plan D11). Pinning makes every cell run the pure-Python pump, as
    the historical trees do.

    The seam is the parser that reads the variable, not ``os.environ``: it is
    replaced to answer ``PYTHON`` for the duration and restored on exit, and the
    resolver caches are cleared on both edges so neither the pinned choice leaks
    into a later test nor an earlier choice leaks into this cell. Nothing in the
    process environment is read or written, so the repository's rule against
    in-process environment mutation does not apply.
    """
    from cuprum import _backend

    # The replacement deliberately has a different signature from the
    # production parser (it ignores the environment), so a scoped ignore is the
    # honest way to say "this is a seam", as fault_support does for its own.
    original = _backend._read_backend_env

    def pinned() -> _backend.StreamBackend:
        """Report the pure-Python backend whatever the environment says."""
        return _backend.StreamBackend.PYTHON

    _backend._read_backend_env = pinned  # ty: ignore[invalid-assignment] - seam
    _clear_backend_caches()
    try:
        yield
    finally:
        _backend._read_backend_env = original
        _clear_backend_caches()


def _clear_backend_caches() -> None:
    """Clear the two cached backend resolutions after the seam changes."""
    from cuprum import _backend

    _backend._check_rust_available.cache_clear()
    _backend.get_stream_backend.cache_clear()


def _hook_is_active(kind: matrix.HookKind, name: str) -> bool:
    """Whether one named recorder has a hook registered for this cell.

    Returns
    -------
    bool
        ``True`` when the cell registers the recorder's hook.

    Raises
    ------
    ValueError
        If ``kind`` is not one this harness defines.
    """
    match kind:
        case matrix.HookKind.SYNC:
            return name == "sync"
        case matrix.HookKind.ASYNC:
            return name == "async"
        case matrix.HookKind.AWAITABLE:
            return name == "awaitable"
        case matrix.HookKind.MIXED:
            return name in {"sync", "awaitable"}
        case _:
            msg = f"unknown hook kind: {kind!r}"
            raise ValueError(msg)


__all__ = [
    "_hook_is_active",
    "_prepare",
    "_read_witnesses",
    "_result_capture",
    "_run_under_clock",
]
