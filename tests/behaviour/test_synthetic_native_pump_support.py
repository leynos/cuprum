"""Regression coverage for the scoped synthetic native-pump test path."""

from __future__ import annotations

import asyncio
import os
import typing as typ

from cuprum import _pipeline_streams
from cuprum._pipeline_dispatch_hooks import make_pump_dispatch_plan
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump
from tests.behaviour._synthetic_native_pump_support import (
    force_synthetic_native_pump_path,
)

if typ.TYPE_CHECKING:
    import pytest


class _ClosedWriteTransport:
    """Minimal transport accepted by a test-only ``StreamWriter``."""

    def is_closing(self) -> bool:
        """Prevent the writer finalizer from trying to close an owned transport."""
        return True


class _ClosingReadTransport:
    """Minimal transport reporting a reader whose transport is closing."""

    def is_closing(self) -> bool:
        """Report the closing state a real hand-off would decline."""
        return True


class _ClosableWriter(asyncio.StreamWriter):
    """Writer double whose transport needs neither closing nor flushing."""

    def __init__(self) -> None:
        """Create a writer double whose transport needs no real cleanup."""
        self._transport = typ.cast("asyncio.BaseTransport", _ClosedWriteTransport())

    def write_eof(self) -> None:
        """Accept the end-of-file signal without touching a transport."""

    def close(self) -> None:
        """Accept the close request without touching a transport."""

    async def wait_closed(self) -> None:
        """Complete immediately; no transport is waiting to close."""


def test_synthetic_path_reaches_submission_and_restores_windows_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic pipes bypass only the scoped Windows platform guard."""
    submissions: list[_pipeline_streams._RustPumpHandoff] = []

    async def record_submission(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
        *,
        handoff: _pipeline_streams._RustPumpHandoff,
        **_kwargs: object,
    ) -> bool:
        """Record native submission without performing synchronous I/O."""
        del reader, writer
        submissions.append(handoff)
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: False,
    )
    monkeypatch.setattr(_pipeline_streams, "_run_rust_pump", record_submission)
    assert _pipeline_streams._native_pump_supported_on_platform() is False, (
        "the simulated Windows predicate must decline real native pumping"
    )

    with force_synthetic_native_pump_path(monkeypatch) as dependencies:
        assert _pipeline_streams._native_pump_supported_on_platform() is True, (
            "only the scoped synthetic path may bypass the Windows guard"
        )

        async def dispatch_synthetic_streams() -> None:
            """Construct enough stream identity for the test-only FD extractor."""
            reader = asyncio.StreamReader()
            writer = asyncio.StreamWriter(
                typ.cast("asyncio.WriteTransport", _ClosedWriteTransport()),
                typ.cast("asyncio.StreamReaderProtocol", object()),
                reader,
                asyncio.get_running_loop(),
            )
            await _pipeline_streams._pump_stream_dispatch(
                reader,
                writer,
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=PipelinePumpBackend(
                        PipelinePumpAvailability.AVAILABLE,
                        pump=lambda _reader_fd, _writer_fd: (0, False),
                    ),
                    dependencies=dependencies,
                ),
            )

        asyncio.run(dispatch_synthetic_streams())

    assert len(submissions) == 1, "synthetic descriptors must reach submission"
    assert _pipeline_streams._native_pump_supported_on_platform() is False, (
        "the production Windows predicate must be restored after the context"
    )


def test_synthetic_path_permits_a_closing_reader_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic descriptors overrule a closing reader that would decline."""
    events: list[PumpEvent] = []

    def pump(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
        """Close the writer duplicate and report a clean transfer."""
        del reader_fd
        os.close(writer_fd)
        return 0, False

    with force_synthetic_native_pump_path(monkeypatch) as dependencies:

        async def dispatch_closing_reader() -> None:
            """Dispatch a closing reader through the synthetic descriptor path."""
            reader = asyncio.StreamReader()
            reader.set_transport(
                typ.cast("asyncio.BaseTransport", _ClosingReadTransport())
            )
            writer = _ClosableWriter()
            with observe_pump(events.append):
                await _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=PipelinePumpBackend(
                            PipelinePumpAvailability.AVAILABLE,
                            pump=pump,
                        ),
                        dependencies=dependencies,
                    ),
                )

        asyncio.run(dispatch_closing_reader())

    assert (
        PumpEvent(
            phase="handoff",
            outcome=RustPumpHandoffOutcome.SUBMITTED,
        )
        in events
    ), (
        "synthetic descriptors must bypass the production closing-reader decline, "
        f"got {events!r}"
    )
