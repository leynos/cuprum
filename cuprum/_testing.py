"""Test-only re-exports of internal helpers.

Cuprum keeps most implementation details private to allow changes without
breaking user code. Some unit tests still need access to internal helpers to
validate tricky edge cases (process/pipe coordination, stream handling, etc.).

This module provides a single, explicit surface for those tests so they do not
depend on incidental re-exports from public modules like ``cuprum.sh``.
"""

from __future__ import annotations

import typing as typ

from cuprum import _pipeline_collect
from cuprum._backend import _check_rust_available, set_rust_availability_for_testing
from cuprum._context_policy import _merge_env
from cuprum._pipeline_config import _prepare_pipeline_config
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_internals import (
    _MIN_PIPELINE_STAGES,
    _collect_hooks,
    _enforce_allowlist,
    _run_pipeline,
)
from cuprum._pipeline_native_pump_types import _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE
from cuprum._pipeline_records import _StageWaitContext
from cuprum._pipeline_spawn import _spawn_pipeline_processes
from cuprum._pipeline_streams import _pump_stream_dispatch
from cuprum._pipeline_wait import _PipelineWaitResult, _wait_for_pipeline
from cuprum._process_lifecycle import _terminate_process
from cuprum._stream_line_boundaries import _split_complete_lines, _strip_line_ending
from cuprum._streams import (
    _READ_SIZE,
    _close_stream_writer,
    _consume_stream,
    _pump_stream,
    _RelayDiagnostics,
    _StreamConfig,
    _write_chunk,
)
from cuprum.sh import _resolve_timeout

if typ.TYPE_CHECKING:
    import asyncio

    from cuprum._pipeline_pump_entry import PipelinePumpBackend
    from cuprum._pipeline_types import _StageObservation


class _MonkeyPatchLike(typ.Protocol):
    """Minimal patch-manager surface this module needs for dispatch overrides."""

    def setattr(self, target: object, name: str, value: object) -> None:
        """Replace ``name`` on ``target`` with ``value`` for the test scope."""


def install_pump_dispatch_overrides(
    monkeypatch: _MonkeyPatchLike,
    *,
    pipeline_backend: PipelinePumpBackend | None = None,
    dependencies: _PumpStreamDispatchDependencies | None = None,
) -> None:
    """Inject explicit dispatch values at the public pipeline edge for a test.

    Production defers the pipeline backend probe until a hop actually needs
    the Rust pipeline pump, so Python dispatch never imports the native
    extension. Tests that need a synthetic descriptor extractor or fallback
    pump pass the explicit values here, so no mutable production seam is
    consulted.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Patch manager that scopes the replacement to one test.
    pipeline_backend : PipelinePumpBackend | None
        Optional explicit backend; ``None`` defers to production resolution
        when a Rust hop reaches dispatch.
    dependencies : _PumpStreamDispatchDependencies | None
        Optional explicit dispatch dependencies; ``None`` keeps the defaults.
    """
    original = _pipeline_collect._create_pipe_tasks

    def create_with_overrides(
        processes: list[asyncio.subprocess.Process],
        observations: tuple[_StageObservation, ...] = (),
        native_pump_cleanup_grace: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    ) -> list[asyncio.Task[None]]:
        """Create pipe tasks with the test's explicit dispatch values."""
        return original(
            processes,
            observations,
            native_pump_cleanup_grace,
            dispatch=make_pump_dispatch_plan(
                pipeline_backend=pipeline_backend,
                dependencies=dependencies,
                cleanup_grace_s=native_pump_cleanup_grace,
            ),
        )

    monkeypatch.setattr(
        _pipeline_collect,
        "_create_pipe_tasks",
        create_with_overrides,
    )


def force_python_pump_fallback(
    monkeypatch: _MonkeyPatchLike,
) -> dict[str, int]:
    """Force dispatch fallback to the Python pump and count fallback calls.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Patch manager that scopes the override to one test.

    Returns
    -------
    dict[str, int]
        Mutable counter updated each time the Python pump fallback runs.
    """
    call_counter = {"calls": 0}

    async def counted_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
        *,
        read_size: int,
    ) -> None:
        """Count this fallback invocation and delegate to the Python pump."""
        call_counter["calls"] += 1
        await _pump_stream(reader, writer, read_size=read_size)

    def no_raw_fd(
        _stream: asyncio.StreamReader | asyncio.StreamWriter | None,
    ) -> None:
        """Report no raw descriptor so dispatch falls back to Python."""

    install_pump_dispatch_overrides(
        monkeypatch,
        dependencies=_PumpStreamDispatchDependencies(
            raw_fd_extractor=no_raw_fd,
            python_pump=counted_pump,
        ),
    )
    return call_counter


_EXPORTS = {
    "force_python_pump_fallback": force_python_pump_fallback,
    "install_pump_dispatch_overrides": install_pump_dispatch_overrides,
    "set_rust_availability_for_testing": set_rust_availability_for_testing,
    "_check_rust_available": _check_rust_available,
    "_MIN_PIPELINE_STAGES": _MIN_PIPELINE_STAGES,
    "_merge_env": _merge_env,
    "_PipelineWaitResult": _PipelineWaitResult,
    "_StageWaitContext": _StageWaitContext,
    "_prepare_pipeline_config": _prepare_pipeline_config,
    "_pump_stream_dispatch": _pump_stream_dispatch,
    "_collect_hooks": _collect_hooks,
    "_enforce_allowlist": _enforce_allowlist,
    "_run_pipeline": _run_pipeline,
    "_spawn_pipeline_processes": _spawn_pipeline_processes,
    "_terminate_process": _terminate_process,
    "_wait_for_pipeline": _wait_for_pipeline,
    "_READ_SIZE": _READ_SIZE,
    "_close_stream_writer": _close_stream_writer,
    "_consume_stream": _consume_stream,
    "_RelayDiagnostics": _RelayDiagnostics,
    "_pump_stream": _pump_stream,
    "_split_complete_lines": _split_complete_lines,
    "_StreamConfig": _StreamConfig,
    "_strip_line_ending": _strip_line_ending,
    "_write_chunk": _write_chunk,
    "_resolve_timeout": _resolve_timeout,
}

__all__ = list(_EXPORTS)
del _EXPORTS
