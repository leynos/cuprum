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
result differs. Every symbol is looked up on that module at call time, so a
caller that substitutes the native backend still reaches these functions.
"""

from __future__ import annotations

import typing as typ

from cuprum import _streams_rs
from cuprum._constants import NATIVE_PUMP_BUFFER_SIZE
from cuprum.pump_events import RustPumpHandoffOutcome

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types


def _live_shim() -> types.ModuleType:
    """Return the shim module currently installed under its import name.

    ``import cuprum._streams_rs`` yields whatever object the import system
    has bound, and a caller that substitutes ``sys.modules`` is asking for
    that substitute. Reading the live entry rather than a module-level import
    keeps this module honest about which backend it is talking to.

    Returns
    -------
    types.ModuleType
        The module the import system currently serves for that name.
    """
    import importlib

    return importlib.import_module("cuprum._streams_rs")


def load_pipeline_pump() -> cabc.Callable[[int, int], tuple[int, bool]]:
    """Return the pipeline entry point, raising if this wheel predates it.

    Going through ``_load_native`` rather than importing the name keeps the
    loader the single seam that decides whether the extension is available:
    a failure to load stays a load failure, and a test that replaces the
    loader observes every entry point consistently.

    Returns
    -------
    collections.abc.Callable[[int, int], tuple[int, bool]]
        The callable taking ``(reader_fd, writer_fd)`` and returning the bytes
        written and whether the transfer ended on a downstream close.

    Raises
    ------
    TypeError
        If the installed extension predates the pipeline entry point.
    """
    # A test that substitutes this module's own attribute is asking for that
    # callable, and a bound attribute is also what every other entry point in
    # this module uses. Consult it first, then fall back to the loaded
    # extension so the loader stays the seam for a real installation.
    # Import the shim module on every call rather than holding the reference
    # imported at module load: a missing shim must surface as a load failure
    # here, which is the contract the caller's rollback relies on.
    native_shim = _live_shim()

    # A substituted module attribute is the caller's stand-in for this
    # installation; a real substitution also covers the raw backend, which is
    # what an older wheel would lack. The shim is imported per call so a
    # missing module still surfaces here as a load failure.
    substituted = getattr(native_shim, "rust_pump_pipeline_stream", None)
    if callable(substituted):
        return substituted
    native = native_shim._load_native()
    pipeline_pump = getattr(native, "rust_pump_pipeline_stream", None)
    if not callable(pipeline_pump):
        msg = "the installed Rust extension has no pipeline pump entry point"
        raise TypeError(msg)
    return pipeline_pump


def has_pipeline_pump() -> bool:
    """Report whether the installed extension has the pipeline entry point.

    An older wheel predates it, and a mixed installation must fall back rather
    than silently keep the standalone pump's draining contract on a hop that
    needs the stopping one. Probing is therefore a capability check, not a
    pre-flight for an error the caller could catch: a missing symbol is a
    normal, expected state.

    Returns
    -------
    bool
        ``True`` when ``rust_pump_pipeline_stream`` is present. A module that
        cannot be imported at all reports ``False``, because the caller's
        fallback path needs no distinction between "absent" and "unusable".
    """
    # A substituted wrapper attribute is the caller's answer for this
    # installation; otherwise ask the loaded extension, which is what a real
    # older wheel would lack.
    try:
        native_shim = _live_shim()
    except ImportError:
        return False

    forced = getattr(native_shim, "has_pipeline_pump", None)
    if forced is not None:
        return bool(forced())
    if getattr(native_shim, "rust_pump_pipeline_stream", None) is not None:
        return True
    try:
        native = native_shim._load_native()
    except ImportError:
        return False
    return callable(getattr(native, "rust_pump_pipeline_stream", None))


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
    rather than silently draining the source: probe :func:`has_pipeline_pump`
    first when the wheel's vintage is not known. Every other failure
    propagates unchanged from the shared preparation and writer-transfer
    helpers.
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
) -> _streams_rs._PreparedPipelinePumpCall:
    """Prepare the pipeline entry point, closing the writer on any refusal."""
    native_pump = _streams_rs.rust_pump_pipeline_stream
    if native_pump is None:
        try:
            native = _streams_rs._load_native()
        except BaseException:
            _streams_rs._close_writer_after_pre_native_failure(writer_fd)
            _streams_rs._emit_rust_pump_handoff_outcome(
                RustPumpHandoffOutcome.NATIVE_LOAD_FAILED
            )
            raise
        native_pump = getattr(native, "rust_pump_pipeline_stream", None)
    if not callable(native_pump):
        _streams_rs._close_writer_after_pre_native_failure(writer_fd)
        _streams_rs._emit_rust_pump_handoff_outcome(
            RustPumpHandoffOutcome.NATIVE_LOAD_FAILED
        )
        msg = "the installed Rust extension has no pipeline pump entry point"
        raise TypeError(msg)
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
    "has_pipeline_pump",
    "load_pipeline_pump",
    "rust_pump_pipeline_stream",
]
