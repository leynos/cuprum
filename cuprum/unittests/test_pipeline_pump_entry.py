"""Coverage for the pipeline entry point's explicit backend resolution."""

from __future__ import annotations

import contextlib
import os
import typing as typ

import pytest

from cuprum import _pipeline_pump_entry
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _NativeWithPipeline:
    """Native-module double exposing a recognizable pipeline entry point."""

    def __init__(
        self,
        pipeline: cabc.Callable[[int, int], tuple[int, bool]] | None,
    ) -> None:
        """Attach the pipeline entry point under test, if any."""
        if pipeline is not None:
            self.rust_pump_pipeline_stream = pipeline


def _pipeline_entry(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
    """Return a recognizable verdict so identity can be asserted."""
    del reader_fd, writer_fd
    return 7, True


def test_backend_resolution_reads_the_loader_per_call() -> None:
    """Resolution invokes the supplied loader for every backend request."""
    calls = 0

    def load_native() -> object:
        """Return the native double while counting resolution calls."""
        nonlocal calls
        calls += 1
        return _NativeWithPipeline(_pipeline_entry)

    backend = _pipeline_pump_entry.resolve_pipeline_pump_backend(
        native_loader=load_native
    )

    assert (
        backend.availability is _pipeline_pump_entry.PipelinePumpAvailability.AVAILABLE
    ), "a native module with the pipeline entry must resolve as available"
    assert backend.pump is _pipeline_entry, (
        "resolution must return the loader's current pipeline entry point"
    )
    assert _pipeline_pump_entry.load_pipeline_pump(native_loader=load_native) is (
        _pipeline_entry
    ), "the direct loader must use the same resolved backend"
    assert calls == 2, f"each resolution must invoke the loader, got {calls} calls"


def test_probe_reports_absent_when_wheel_lacks_pipeline_entry() -> None:
    """An older wheel without the pipeline symbol resolves as absent."""
    backend = _pipeline_pump_entry.resolve_pipeline_pump_backend(
        native_loader=lambda: _NativeWithPipeline(None)
    )

    assert (
        backend.availability is _pipeline_pump_entry.PipelinePumpAvailability.ABSENT
    ), "a native module without the pipeline attribute must resolve as absent"
    with pytest.raises(TypeError, match="no pipeline pump entry point"):
        _pipeline_pump_entry.load_pipeline_pump(
            native_loader=lambda: _NativeWithPipeline(None)
        )


def test_probe_reports_load_failure_separately_from_absent() -> None:
    """A native extension that cannot load is not disguised as an old wheel."""
    error = ImportError("native extension unavailable")

    def fail_load() -> object:
        """Fail as a missing compiled extension does."""
        raise error

    backend = _pipeline_pump_entry.resolve_pipeline_pump_backend(
        native_loader=fail_load
    )

    assert (
        backend.availability
        is _pipeline_pump_entry.PipelinePumpAvailability.LOAD_FAILED
    ), "an import failure must be reported as a load failure"
    assert backend.load_error is error, (
        "the resolved backend must retain the original import failure"
    )
    with pytest.raises(ImportError, match="native extension unavailable"):
        _pipeline_pump_entry.load_pipeline_pump(native_loader=fail_load)


def test_prepare_pipeline_call_closes_writer_when_native_load_fails() -> None:
    """A failed native load closes the writer and records NATIVE_LOAD_FAILED."""

    def fail_load() -> object:
        """Fail as a missing compiled extension does."""
        msg = "native extension unavailable"
        raise ImportError(msg)

    reader_fd, writer_fd = os.pipe()
    events: list[PumpEvent] = []
    try:
        with observe_pump(events.append), pytest.raises(ImportError):
            _pipeline_pump_entry._prepare_pipeline_pump_call(
                reader_fd=reader_fd,
                writer_fd=writer_fd,
                buffer_size=1024,
                native_loader=fail_load,
            )
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(writer_fd)
    finally:
        os.close(reader_fd)
        with contextlib.suppress(OSError):
            os.close(writer_fd)

    assert events == [
        PumpEvent(
            phase="handoff",
            outcome=RustPumpHandoffOutcome.NATIVE_LOAD_FAILED,
        )
    ], (
        "a failed load on the direct pipeline entry must record its bounded "
        f"hand-off outcome, got {events!r}"
    )


def test_prepare_pipeline_call_closes_writer_when_entry_is_absent() -> None:
    """An older wheel refuses the pipeline entry and closes the writer."""
    reader_fd, writer_fd = os.pipe()
    events: list[PumpEvent] = []
    try:
        with observe_pump(events.append), pytest.raises(TypeError):
            _pipeline_pump_entry._prepare_pipeline_pump_call(
                reader_fd=reader_fd,
                writer_fd=writer_fd,
                buffer_size=1024,
                native_loader=lambda: _NativeWithPipeline(None),
            )
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(writer_fd)
    finally:
        os.close(reader_fd)
        with contextlib.suppress(OSError):
            os.close(writer_fd)

    assert events == [
        PumpEvent(
            phase="handoff",
            outcome=RustPumpHandoffOutcome.NATIVE_LOAD_FAILED,
        )
    ], (
        "a wheel without the pipeline entry must close the writer and record "
        f"the bounded hand-off outcome, got {events!r}"
    )
