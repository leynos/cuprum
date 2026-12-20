"""Explicit dependency values for inter-stage stream dispatch.

Dispatch must be able to reach a raw descriptor extractor, a Python fallback
pump, and optional routing observers without depending on mutable module state.
Callers construct one immutable dependency record at the edge (or in a test)
and pass it down to the dispatch helpers. The production defaults live on
:class:`_PumpStreamDispatchDependencies`; tests supply only the values their
scenario needs.

:class:`_PumpStreamDispatchPlan` bundles those dependencies with an optional
pipeline backend and per-edge transfer settings, so each dispatch helper takes
one explicit plan rather than an ever-growing parameter list. A deferred
backend is resolved only when a hop reaches the Rust pipeline capability
check, so Python-selected dispatch never imports the native extension.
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
    """Optional backend, dependencies, and transfer settings for dispatch."""

    pipeline_backend: PipelinePumpBackend | None = None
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
    """Build a dispatch plan without loading the native backend eagerly.

    Parameters
    ----------
    pipeline_backend : PipelinePumpBackend | None
        Explicit native capability. ``None`` defers the probe until a hop
        actually needs the Rust pipeline pump, so Python dispatch never imports
        the native extension.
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
        pipeline_backend=pipeline_backend,
        dependencies=(
            _PumpStreamDispatchDependencies() if dependencies is None else dependencies
        ),
        cleanup_grace_s=cleanup_grace_s,
        read_size=read_size,
    )


def _resolve_dispatch_backend(
    dispatch: _PumpStreamDispatchPlan,
) -> PipelinePumpBackend:
    """Return the plan's explicit backend or probe the native extension.

    Resolution is deferred until a hop reaches the Rust capability check, so a
    Python-selected dispatch never imports the native extension.

    Parameters
    ----------
    dispatch : _PumpStreamDispatchPlan
        Dispatch plan whose backend may be deferred.

    Returns
    -------
    PipelinePumpBackend
        The explicit backend, or the current production capability probe.
    """
    if dispatch.pipeline_backend is not None:
        return dispatch.pipeline_backend
    return resolve_pipeline_pump_backend()


def _with_pipeline_backend(
    dispatch: _PumpStreamDispatchPlan,
    pipeline_backend: PipelinePumpBackend,
) -> _PumpStreamDispatchPlan:
    """Return ``dispatch`` carrying a resolved backend for the active hop."""
    if dispatch.pipeline_backend is pipeline_backend:
        return dispatch
    return dc.replace(dispatch, pipeline_backend=pipeline_backend)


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
    "_resolve_dispatch_backend",
    "_with_pipeline_backend",
    "make_pump_dispatch_plan",
]
