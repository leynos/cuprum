"""The pipeline entry point: pump one hop, stopping at a downstream close.

The standalone pump in :mod:`cuprum._streams_rs` drains its source to end of
input, which is the contract its existing callers rely on. A pipeline hop needs
the opposite: once its consumer has gone, holding the upstream read end open is
what keeps a still-writing producer alive. This module owns that second entry
point, including the capability probe an older wheel needs, so the two
contracts stay visibly separate rather than sharing one function whose
behaviour depends on a flag.

Both entry points share the argument validation, descriptor hand-off, GIL
release, and error mapping in :mod:`cuprum._streams_rs`; only the terminal
result differs. The native pipeline pump is resolved from the loader on each
probe rather than cached module state, so an unavailable or unloadable
extension is reported as an explicit capability result to the dispatcher.
"""

from __future__ import annotations

import collections.abc as cabc
import dataclasses as dc
import enum

from cuprum import _streams_rs
from cuprum._constants import NATIVE_PUMP_BUFFER_SIZE
from cuprum.pump_events import RustPumpHandoffOutcome

type _NativeLoader = cabc.Callable[[], object]


class PipelinePumpAvailability(enum.Enum):
    """Whether the installed extension can pump a pipeline hop.

    ``ABSENT`` is an older wheel that lacks the entry point and must fall
    back per hop. ``LOAD_FAILED`` is an environment failure: it is kept
    distinct so dispatch can report ``NATIVE_LOAD_FAILED`` instead of
    disguising a broken installation as an old wheel.
    """

    AVAILABLE = "available"
    ABSENT = "absent"
    LOAD_FAILED = "load_failed"


@dc.dataclass(frozen=True, slots=True)
class PipelinePumpBackend:
    """Resolved pipeline pump and its availability for one dispatch hop."""

    availability: PipelinePumpAvailability
    pump: cabc.Callable[[int, int], tuple[int, bool]] | None = None
    load_error: ImportError | None = None

    def __post_init__(self) -> None:
        """Reject a capability state that contradicts its payload."""
        if (
            self.availability is PipelinePumpAvailability.AVAILABLE
            and self.pump is None
        ):
            msg = "an available pipeline backend must carry its pump entry point"
            raise ValueError(msg)
        if (
            self.availability is PipelinePumpAvailability.LOAD_FAILED
            and self.load_error is None
        ):
            msg = "a failed pipeline backend must retain its load error"
            raise ValueError(msg)

    def require_pump(self) -> cabc.Callable[[int, int], tuple[int, bool]]:
        """Return the available pump or raise its capability-specific error.

        ``LOAD_FAILED`` re-raises the original import failure so callers that
        own descriptors take the native-load-failure cleanup path; an absent
        entry point raises :class:`TypeError`, matching
        :func:`load_pipeline_pump`.

        Returns
        -------
        collections.abc.Callable[[int, int], tuple[int, bool]]
            The native pipeline pump taking ``(reader_fd, writer_fd)``.

        Raises
        ------
        ImportError
            If the installed native extension could not be loaded.
        TypeError
            If the installed extension has no pipeline pump entry point.
        """
        if self.availability is PipelinePumpAvailability.LOAD_FAILED:
            if self.load_error is not None:
                raise self.load_error
            msg = "the Rust pipeline extension could not be loaded"
            raise ImportError(msg)
        pump = self.pump
        if self.availability is not PipelinePumpAvailability.AVAILABLE or pump is None:
            msg = "the installed Rust extension has no pipeline pump entry point"
            raise TypeError(msg)
        return pump


def _optional_pipeline_pump(
    native_loader: _NativeLoader,
) -> cabc.Callable[[int, int], tuple[int, bool]] | None:
    """Return the loaded pipeline entry point, or ``None`` if the wheel lacks it."""
    native = native_loader()
    pump = getattr(native, "rust_pump_pipeline_stream", None)
    return pump if callable(pump) else None


def load_pipeline_pump(
    *,
    native_loader: _NativeLoader | None = None,
) -> cabc.Callable[[int, int], tuple[int, bool]]:
    """Return the pipeline entry point, raising if this wheel predates it.

    Parameters
    ----------
    native_loader : collections.abc.Callable[[], object] | None
        Loader for the native module; ``None`` uses the production loader
        wired at this edge.

    Returns
    -------
    collections.abc.Callable[[int, int], tuple[int, bool]]
        The callable taking ``(reader_fd, writer_fd)`` and returning the bytes
        written and whether the transfer ended on a downstream close.

    Raises
    ------
    ImportError
        If the installed native extension could not be loaded.
    TypeError
        If the installed extension predates the pipeline entry point.
    """
    backend = resolve_pipeline_pump_backend(native_loader=native_loader)
    if (
        backend.availability is PipelinePumpAvailability.AVAILABLE
        and backend.pump is not None
    ):
        return backend.pump
    if backend.availability is PipelinePumpAvailability.LOAD_FAILED:
        if backend.load_error is not None:
            raise backend.load_error
        msg = "the Rust pipeline extension could not be loaded"
        raise ImportError(msg)
    msg = "the installed Rust extension has no pipeline pump entry point"
    raise TypeError(msg)


def resolve_pipeline_pump_backend(
    *,
    native_loader: _NativeLoader | None = None,
) -> PipelinePumpBackend:
    """Resolve the installed pipeline backend without hiding load failures.

    Parameters
    ----------
    native_loader : collections.abc.Callable[[], object] | None
        Loader for the native module; ``None`` uses the shared
        ``_streams_rs`` loader wired at the production edge.

    Returns
    -------
    PipelinePumpBackend
        ``AVAILABLE`` with the callable, ``ABSENT`` for an older wheel, or
        ``LOAD_FAILED`` when the native module cannot be imported.
    """
    loader = _streams_rs._load_native if native_loader is None else native_loader
    try:
        pump = _optional_pipeline_pump(loader)
    except ImportError as exc:
        return PipelinePumpBackend(
            PipelinePumpAvailability.LOAD_FAILED,
            load_error=exc,
        )
    if pump is None:
        return PipelinePumpBackend(PipelinePumpAvailability.ABSENT)
    return PipelinePumpBackend(PipelinePumpAvailability.AVAILABLE, pump)


def rust_pump_pipeline_stream(
    reader_fd: int,
    writer_fd: int,
    *,
    buffer_size: int = NATIVE_PUMP_BUFFER_SIZE,
) -> tuple[int, bool]:
    """Pump one pipeline hop, stopping when the downstream stops reading.

    Unlike :func:`rust_pump_stream`, which drains the source to end of input,
    this stops at a downstream close so the coordinator that still owns the
    reader can release it and a still-writing producer meets a broken pipe.

    Parameters
    ----------
    reader_fd : int
        Descriptor to read from, validated and converted as
        :func:`rust_pump_stream` does.
    writer_fd : int
        Descriptor to write to, transferred to the native boundary exactly as
        :func:`rust_pump_stream` transfers it.
    buffer_size : int, optional
        Bytes per read/write cycle. Defaults to ``NATIVE_PUMP_BUFFER_SIZE``.

    Returns
    -------
    tuple[int, bool]
        The bytes written, and whether the transfer ended on a downstream
        close rather than at end of input.

    If the installed extension predates this entry point, the call refuses
    rather than silently draining the source:
    :func:`resolve_pipeline_pump_backend` reports that state for dispatch.
    Every other failure propagates unchanged from the shared preparation and
    writer-transfer helpers.
    """
    prepared = _prepare_pipeline_pump_call(
        reader_fd=reader_fd,
        writer_fd=writer_fd,
        buffer_size=buffer_size,
    )
    return _streams_rs._pump_pipeline_through_transferred_writer(prepared, writer_fd)


def _prepare_pipeline_pump_call(
    *,
    reader_fd: int,
    writer_fd: int,
    buffer_size: int,
    native_loader: _NativeLoader | None = None,
) -> _streams_rs._PreparedPipelinePumpCall:
    """Prepare the pipeline entry point, closing the writer on any refusal."""
    backend = resolve_pipeline_pump_backend(native_loader=native_loader)
    try:
        native_pump = backend.require_pump()
    except BaseException:
        _streams_rs._close_writer_after_pre_native_failure(writer_fd)
        _streams_rs._emit_rust_pump_handoff_outcome(
            RustPumpHandoffOutcome.NATIVE_LOAD_FAILED
        )
        raise
    prepared = _streams_rs._prepare_rust_pump_call(
        reader_fd=reader_fd,
        writer_fd=writer_fd,
        buffer_size=buffer_size,
    )
    return _streams_rs._PreparedPipelinePumpCall(
        native_pump=native_pump,
        reader=prepared.reader,
        buffer_size=prepared.buffer_size,
    )


__all__ = [
    "PipelinePumpAvailability",
    "PipelinePumpBackend",
    "load_pipeline_pump",
    "resolve_pipeline_pump_backend",
    "rust_pump_pipeline_stream",
]
