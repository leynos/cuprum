"""Drivers that route hops through the native Rust pump's real entry seams."""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum import _pipeline_stream_fds, _pipeline_streams
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum.pump_events import RustPumpDeclineReason
from cuprum.unittests._pump_backend_test_helpers import (
    close_writer_and_succeed,
    fake_pump_backend,
)
from cuprum.unittests._pump_blocking_mode_test_helpers import NoopGuard
from cuprum.unittests._pump_fd_test_support import owned_fds

if typ.TYPE_CHECKING:
    import pytest


def _force_pause(
    monkeypatch: pytest.MonkeyPatch,
    *,
    decline_reason: RustPumpDeclineReason | None,
) -> None:
    """Force the reader-pause seam to return ``decline_reason``."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        lambda _reader: _pipeline_stream_fds._ReaderPause(
            decline_reason=decline_reason,
        ),
    )


def force_pause_outcome(
    monkeypatch: pytest.MonkeyPatch,
    *,
    decline_reason: RustPumpDeclineReason | None = None,
) -> None:
    """Force the reader-pause seam to the given outcome."""
    _force_pause(monkeypatch, decline_reason=decline_reason)


def allow_pause(monkeypatch: pytest.MonkeyPatch, *, may_hand_off: bool) -> None:
    """Force the reader-pause seam to the given hand-off verdict."""
    # A permitted hand-off names no decline; a refused one must name a reason,
    # because the verdict is derived from it and a refusal without a reason
    # would be unrepresentable rather than merely unhelpful.
    decline_reason = None if may_hand_off else RustPumpDeclineReason.READER_PAUSE_FAILED
    _force_pause(monkeypatch, decline_reason=decline_reason)


def run_raw_fd_pump(
    pipeline_backend: PipelinePumpBackend | None = None,
) -> _pipeline_streams._RustHopResult:
    """Drive ``_pump_over_raw_fds`` over a pipe this helper owns."""
    reader = typ.cast("asyncio.StreamReader", object())
    with owned_fds() as (reader_fd, writer_fd):
        return asyncio.run(
            _pipeline_streams._pump_over_raw_fds(
                reader=reader,
                writer=None,
                handoff=_pipeline_streams._RustPumpHandoff(
                    reader_fd=reader_fd,
                    writer_fd=writer_fd,
                    cleanup_grace_s=0.5,
                ),
                dispatch=make_pump_dispatch_plan(
                    pipeline_backend=(
                        pipeline_backend
                        if pipeline_backend is not None
                        else PipelinePumpBackend(PipelinePumpAvailability.ABSENT)
                    ),
                    dependencies=_PumpStreamDispatchDependencies(),
                ),
            )
        )


def hand_off_successfully(
    monkeypatch: pytest.MonkeyPatch,
) -> _pipeline_streams._RustHopResult:
    """Drive a hop that the Rust pump accepts and completes.

    Every seam the decline paths exercise is made to succeed, so the hop
    reaches the pump and returns without a decline. This is the negative
    control: whatever a declined hop records, this must not.

    Returns
    -------
    bool
        Whether the raw-descriptor pump handled the transfer.
    """
    allow_pause(monkeypatch, may_hand_off=True)
    monkeypatch.setattr(
        _pipeline_stream_fds._BlockingModeGuard,
        "engage",
        lambda **_kwargs: NoopGuard(),
    )
    return run_raw_fd_pump(fake_pump_backend(close_writer_and_succeed))
