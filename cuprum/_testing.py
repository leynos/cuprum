"""Test-only re-exports of internal helpers.

Cuprum keeps most implementation details private to allow changes without
breaking user code. Some unit tests still need access to internal helpers to
validate tricky edge cases (process/pipe coordination, stream handling, etc.).

This module provides a single, explicit surface for those tests so they do not
depend on incidental re-exports from public modules like ``cuprum.sh``.
"""

from __future__ import annotations

import typing as typ

from cuprum._backend import _check_rust_available, set_rust_availability_for_testing
from cuprum._context_policy import _merge_env
from cuprum._pipeline_config import _prepare_pipeline_config
from cuprum._pipeline_dispatch_hooks import (
    configure_pump_stream_dispatch_for_testing,
    reset_pump_stream_dispatch_for_testing,
)
from cuprum._pipeline_internals import (
    _MIN_PIPELINE_STAGES,
    _collect_hooks,
    _enforce_allowlist,
    _run_pipeline,
)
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


"""Test-only re-exports of internal helpers.
Cuprum keeps most implementation details private to allow changes without
breaking user code. Some unit tests still need access to internal helpers to
validate tricky edge cases (process/pipe coordination, stream handling, etc.).
This module provides a single, explicit surface for those tests so they do not
depend on incidental re-exports from public modules like ``cuprum.sh``.
"""
if typ.TYPE_CHECKING:
    import asyncio


"""Test-only re-exports of internal helpers.
Cuprum keeps most implementation details private to allow changes without
breaking user code. Some unit tests still need access to internal helpers to
validate tricky edge cases (process/pipe coordination, stream handling, etc.).
This module provides a single, explicit surface for those tests so they do not
depend on incidental re-exports from public modules like ``cuprum.sh``.
"""
if typ.TYPE_CHECKING:
    import asyncio
"""Test-only re-exports of internal helpers.
Cuprum keeps most implementation details private to allow changes without
breaking user code. Some unit tests still need access to internal helpers to
validate tricky edge cases (process/pipe coordination, stream handling, etc.).
This module provides a single, explicit surface for those tests so they do not
depend on incidental re-exports from public modules like ``cuprum.sh``.
"""
if typ.TYPE_CHECKING:
    import asyncio


def force_python_pump_fallback() -> dict[str, int]:
    """Force dispatch fallback to the Python pump and count fallback calls.

    Returns
    -------
    dict[str, int]
        Mutable counter updated each time the Python pump fallback runs.
    """
    call_counter = {"calls": 0}

    async def counted_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Count this fallback invocation and delegate to the Python pump."""
        call_counter["calls"] += 1
        await _pump_stream(reader, writer)

    configure_pump_stream_dispatch_for_testing(
        force_fd_extraction_failure=True,
        python_pump=counted_pump,
    )
    return call_counter


_EXPORTS = {
    "configure_pump_stream_dispatch_for_testing": (
        configure_pump_stream_dispatch_for_testing
    ),
    "force_python_pump_fallback": force_python_pump_fallback,
    "reset_pump_stream_dispatch_for_testing": reset_pump_stream_dispatch_for_testing,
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
