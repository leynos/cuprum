"""Capability decline tests for pump-stream dispatch.

These cases pin how dispatch handles a native pipeline entry point that is
absent or fails to load: both decline before pausing or acquiring descriptors,
emit bounded routing events, and fall back to the Python pump.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum._testing import set_rust_availability_for_testing
from cuprum.pump_events import (
    PumpEvent,
    RustPumpDeclineReason,
    RustPumpHandoffOutcome,
)
from cuprum.pump_observation import observe_pump
from cuprum.unittests._pump_stream_dispatch_support import clear_backend_caches

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")

_ABSENT_BACKEND = PipelinePumpBackend(PipelinePumpAvailability.ABSENT)


def _missing_capability_dependencies(
    calls: dict[str, int],
) -> _PumpStreamDispatchDependencies:
    """Build dependencies that record fallback work without touching FDs."""

    def extract(stream: asyncio.StreamReader | asyncio.StreamWriter | None) -> int:
        """Record descriptor extraction and return a stand-in FD."""
        del stream
        calls["extractions"] += 1
        return 7

    async def fake_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
        *,
        read_size: int,
    ) -> None:
        """Record the Python fallback pump invocation."""
        del reader, writer, read_size
        calls["python_pump"] += 1
        await asyncio.sleep(0)

    def on_rust_fd_path_attempt() -> None:
        """Record that extraction was reached before the capability veto."""
        calls["rust_fd_path_attempts"] += 1

    return _PumpStreamDispatchDependencies(
        on_rust_fd_path_attempt=on_rust_fd_path_attempt,
        raw_fd_extractor=extract,
        python_pump=fake_pump,
    )


def _forbid_native_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if capability rejection pauses or acquires descriptors."""

    def unexpected_handoff(*_args: object, **_kwargs: object) -> typ.NoReturn:
        """Fail if a missing capability still pauses or duplicates descriptors."""
        msg = "a missing pipeline capability must decline before the hand-off"
        raise AssertionError(msg)

    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        unexpected_handoff,
    )
    monkeypatch.setattr(
        _pipeline_streams,
        "_acquire_rust_pump_worker_fds",
        unexpected_handoff,
    )


def test_dispatch_declines_missing_pipeline_capability_before_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wheel without the pipeline entry falls back before touching FDs."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: True,
    )
    set_rust_availability_for_testing(is_available=True)
    calls = {"python_pump": 0, "rust_fd_path_attempts": 0, "extractions": 0}
    events: list[PumpEvent] = []
    dependencies = _missing_capability_dependencies(calls)
    _forbid_native_handoff(monkeypatch)
    reader = typ.cast("asyncio.StreamReader", object())
    writer = typ.cast("asyncio.StreamWriter", object())
    with observe_pump(events.append):
        asyncio.run(
            _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=_ABSENT_BACKEND, dependencies=dependencies
                ),
            )
        )

    assert calls == {
        "python_pump": 1,
        "rust_fd_path_attempts": 1,
        "extractions": 2,
    }, f"unexpected capability-fallback dispatch work: {calls!r}"
    assert events == [
        PumpEvent(
            phase="declined",
            reason=RustPumpDeclineReason.PIPELINE_PUMP_UNAVAILABLE,
        )
    ], "a missing pipeline capability must emit its bounded decline event"


def test_dispatch_reports_native_load_failure_separately_from_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken native installation is reported as a load failure."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: True,
    )
    set_rust_availability_for_testing(is_available=True)
    calls = {"python_pump": 0}
    events: list[PumpEvent] = []

    async def fake_pump(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
        *,
        read_size: int,
    ) -> None:
        """Record the Python fallback pump invocation."""
        del reader, writer, read_size
        calls["python_pump"] += 1
        await asyncio.sleep(0)

    dependencies = _PumpStreamDispatchDependencies(
        raw_fd_extractor=lambda _stream: 7,
        python_pump=fake_pump,
    )
    load_error = ImportError("native extension unavailable")
    backend = PipelinePumpBackend(
        PipelinePumpAvailability.LOAD_FAILED,
        load_error=load_error,
    )
    reader = typ.cast("asyncio.StreamReader", object())
    writer = typ.cast("asyncio.StreamWriter", object())
    with observe_pump(events.append):
        asyncio.run(
            _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=backend, dependencies=dependencies
                ),
            )
        )

    assert calls["python_pump"] == 1, (
        "a native load failure must still fall back to the Python pump"
    )
    assert (
        PumpEvent(
            phase="declined",
            reason=RustPumpDeclineReason.NATIVE_LOAD_FAILED,
        )
        in events
    ), f"expected the load-failure decline event, got {events!r}"
    assert (
        PumpEvent(
            phase="handoff",
            outcome=RustPumpHandoffOutcome.NATIVE_LOAD_FAILED,
        )
        in events
    ), f"expected the load-failure handoff outcome, got {events!r}"
