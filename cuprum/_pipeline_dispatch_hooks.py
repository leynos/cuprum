"""Explicit dependency values for inter-stage stream dispatch.

Dispatch must be able to reach a raw descriptor extractor, a Python fallback
pump, and optional routing observers without depending on mutable module state.
Callers construct one immutable dependency record at the edge (or in a test)
and pass it down to the dispatch helpers. The production defaults live on
:class:`_PumpStreamDispatchDependencies`; tests supply only the values their
scenario needs.

:class:`_PumpStreamDispatchPlan` bundles those dependencies with the resolved
pipeline backend and per-edge transfer settings, so each dispatch helper takes
one explicit plan rather than an ever-growing parameter list.
"""

from __future__ import annotations

import collections.abc as cabc
import dataclasses as dc
import typing as typ

from cuprum._pipeline_native_pump_types import _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE
from cuprum._pipeline_pump_entry import (
    PipelinePumpBackend,
    resolve_pipeline_pump_backend,
)
from cuprum._pipeline_stream_fds import _extract_stream_fd, _ReaderPause
from cuprum._streams_pump import _pump_stream

if typ.TYPE_CHECKING:
    import asyncio

    class _PythonPump(typ.Protocol):
        """Callable that carries a hop for the pure-Python pump path."""

        def __call__(
            self,
            reader: asyncio.StreamReader | None,
            writer: asyncio.StreamWriter | None,
            *,
            read_size: int,
        ) -> cabc.Awaitable[None]:
            """Pump one hop using ``read_size`` bytes per read."""


type _RawFdExtractor = cabc.Callable[
    [asyncio.StreamReader | asyncio.StreamWriter | None], int | None
]
type _RustFdPathObserver = cabc.Callable[[], None]


@dc.dataclass(frozen=True, slots=True)
class _PumpStreamDispatchDependencies:
    """Values that vary by caller for one inter-stage dispatch."""

    raw_fd_extractor: _RawFdExtractor = _extract_stream_fd
    python_pump: _PythonPump = _pump_stream
    on_rust_fd_path_attempt: _RustFdPathObserver | None = None
    force_fd_extraction_failure: bool = False
    permit_closing_reader: bool = False


@dc.dataclass(frozen=True, slots=True)
class _PumpStreamDispatchPlan:
    """Resolved backend, dependencies, and transfer settings for dispatch."""

    pipeline_backend: PipelinePumpBackend
    dependencies: _PumpStreamDispatchDependencies = dc.field(
        default_factory=_PumpStreamDispatchDependencies
    )
    cleanup_grace_s: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE
    read_size: int | None = None


def make_pump_dispatch_plan(
    *,
    pipeline_backend: PipelinePumpBackend | None = None,
    dependencies: _PumpStreamDispatchDependencies | None = None,
    cleanup_grace_s: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    read_size: int | None = None,
) -> _PumpStreamDispatchPlan:
    """Build a dispatch plan, resolving production defaults at the edge.

    Parameters
    ----------
    pipeline_backend : PipelinePumpBackend | None
        Resolved native capability; ``None`` probes the installed extension.
    dependencies : _PumpStreamDispatchDependencies | None
        Dispatch dependencies; ``None`` uses the production defaults.
    cleanup_grace_s : float
        Native-pump cleanup grace for each hop created from this plan.
    read_size : int | None
        Explicit read size, or ``None`` to use the task-local active size.

    Returns
    -------
    _PumpStreamDispatchPlan
        The immutable plan for one pipeline edge or dispatch test.
    """
    return _PumpStreamDispatchPlan(
        pipeline_backend=(
            resolve_pipeline_pump_backend()
            if pipeline_backend is None
            else pipeline_backend
        ),
        dependencies=(
            _PumpStreamDispatchDependencies() if dependencies is None else dependencies
        ),
        cleanup_grace_s=cleanup_grace_s,
        read_size=read_size,
    )


def _permit_test_owned_descriptor_handoff(
    reader_pause: _ReaderPause,
    *,
    permit_closing_reader: bool,
) -> _ReaderPause:
    """Overrule a closing-reader decline when the caller supplies descriptors.

    Callers that lend descriptors out of band, such as the synthetic native
    pump test support, no longer invalidate the hand-off when a reader whose
    transport is already closing. A real hand-off derives the worker
    descriptor from the transport's descriptor and keeps the decline.

    Returns
    -------
    _ReaderPause
        A permitted verdict for a closing reader under the seam, or
        ``reader_pause`` unchanged.
    """
    if reader_pause.closing_transport and permit_closing_reader:
        # Nothing was paused, so the permitted verdict carries no resume.
        return _ReaderPause()
    return reader_pause


__all__ = [
    "_PumpStreamDispatchDependencies",
    "_PumpStreamDispatchPlan",
    "_permit_test_owned_descriptor_handoff",
    "make_pump_dispatch_plan",
]
