"""Regression coverage for the pipeline entry point's live shim lookup."""

from __future__ import annotations

import contextlib
import os
import sys
import types
import typing as typ

import pytest

from cuprum import _pipeline_pump_entry, _streams_rs
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _FakeShim(types.ModuleType):
    """Stand-in for ``cuprum._streams_rs`` exposing both lookup seams."""

    rust_pump_pipeline_stream: cabc.Callable[[int, int], tuple[int, bool]]

    def _load_native(self) -> object:
        """Return this shim, mirroring the real loader's result for a double."""
        return self


def test_lookup_reads_the_current_shim_after_module_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Substituting ``sys.modules`` after import still reaches the double.

    The entry module resolves ``cuprum._streams_rs`` through the import
    system on each call. Binding it at module import would make a test that
    installs its backend after another module imported the entry point reach
    the real extension instead and fail for the missing pipeline symbol.
    """

    def pipeline(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
        """Return a recognizable verdict so identity can be asserted."""
        del reader_fd, writer_fd
        return 7, True

    fake = _FakeShim("cuprum._streams_rs")
    fake.rust_pump_pipeline_stream = pipeline
    monkeypatch.setitem(sys.modules, "cuprum._streams_rs", fake)

    assert _pipeline_pump_entry.load_pipeline_pump() is pipeline, (
        "the entry point must read the shim installed in sys.modules"
    )
    assert _pipeline_pump_entry.has_pipeline_pump() is True, (
        "the capability probe must see the substituted pipeline entry point"
    )


def test_probe_reports_false_when_native_module_cannot_be_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native extension that cannot load is reported as absent capability."""

    class _UnimportableShim(types.ModuleType):
        """Shim whose native loader raises the import failure under test."""

        def _load_native(self) -> object:
            """Fail as a missing compiled extension does."""
            msg = "native extension unavailable"
            raise ImportError(msg)

    fake = _UnimportableShim("cuprum._streams_rs")
    monkeypatch.setitem(sys.modules, "cuprum._streams_rs", fake)

    assert _pipeline_pump_entry.has_pipeline_pump() is False, (
        "the capability probe must report absence when the native module "
        "cannot be imported"
    )


def test_prepare_pipeline_call_closes_writer_when_native_load_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed native load closes the writer and records NATIVE_LOAD_FAILED."""
    monkeypatch.setattr(_streams_rs, "rust_pump_pipeline_stream", None)

    def fail_load() -> object:
        """Fail as a missing compiled extension does."""
        msg = "native extension unavailable"
        raise ImportError(msg)

    monkeypatch.setattr(_streams_rs, "_load_native", fail_load)
    reader_fd, writer_fd = os.pipe()
    events: list[PumpEvent] = []
    try:
        with observe_pump(events.append), pytest.raises(ImportError):
            _pipeline_pump_entry._prepare_pipeline_pump_call(
                reader_fd=reader_fd,
                writer_fd=writer_fd,
                buffer_size=1024,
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
