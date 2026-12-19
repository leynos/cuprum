"""Support harness for native-pump acquisition and hold-signal tests.

Driving a shutdown signal through the native hand-off's hold seams needs the
same pause, acquisition, submission, and restore spies across tests. Keeping
that coordination here leaves the behavioural module focused on the assertions
each scenario makes.
"""

from __future__ import annotations

import asyncio
import os
import typing as typ

import pytest

from cuprum import (
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum.adapters.pump_metrics import (
    RUST_PUMP_HELD_PAIRS,
    HeldPairCounterRegistry,
    PumpMetricsHook,
)
from cuprum.pump_observation import observe_pump
from cuprum.unittests._pump_fd_test_support import owned_fds
from cuprum.unittests._pump_metrics_test_helpers import RecordingCollector
from cuprum.unittests._pump_stream_dispatch_support import SETTLED_READER

if typ.TYPE_CHECKING:
    from cuprum.pump_events import PumpEvent


def assert_fds_closed(fds: list[int]) -> None:
    """Assert every descriptor in ``fds`` has been closed."""
    for fd in fds:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)


class HoldSignalHarness:
    """Drive a shutdown signal raised by a hold observer through the hand-off."""

    def __init__(self, *, delta: int) -> None:
        """Capture the hold transition whose observer raises the signal."""
        self.delta = delta
        self.resume_calls = 0
        self.submissions = 0
        self.restores = 0
        self.acquired: list[int] = []
        self.events: list[PumpEvent] = []
        self.collector = RecordingCollector()
        self.registry = HeldPairCounterRegistry()
        self._original_open = (
            _pipeline_stream_native_cleanup._open_native_pump_worker_fds
        )
        self._original_restore = (
            _pipeline_stream_native_cleanup._restore_rust_pump_state
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the pause, drain, submission, and rollback seams."""
        monkeypatch.setattr(
            _pipeline_streams,
            "_pause_reader_transport",
            self.pause_reader,
        )
        monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", self.drain)
        monkeypatch.setattr(
            _pipeline_streams,
            "_run_rust_pump_with_blocking_fds",
            self.record_submission,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_open_native_pump_worker_fds",
            self.record_open,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_restore_rust_pump_state",
            self.record_restore,
        )

    def pause_reader(
        self,
        reader: asyncio.StreamReader,
    ) -> _pipeline_stream_fds._ReaderPause:
        """Return a pause whose resume records restoration of the reader."""
        del reader
        return _pipeline_stream_fds._ReaderPause(resume=self.resume)

    def resume(self) -> None:
        """Record restoration of the paused reader."""
        self.resume_calls += 1

    async def drain(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Complete the buffered drain so the hand-off reaches activation."""
        del reader, writer
        await asyncio.sleep(0)

    async def record_submission(
        self,
        *,
        state: _pipeline_stream_native_cleanup._RustPumpState,
        **_kwargs: object,
    ) -> None:
        """Record a submission that a shutdown signal must prevent."""
        del state
        self.submissions += 1

    def record_open(
        self,
        **kwargs: int,
    ) -> _pipeline_stream_fds._NativePumpWorkerFds | None:
        """Record the worker pair the acquisition actually opened."""
        worker_fds = self._original_open(**kwargs)
        if worker_fds is not None:
            self.acquired.extend([worker_fds.reader_fd, worker_fds.writer_fd])
        return worker_fds

    def record_restore(
        self,
        state: _pipeline_stream_native_cleanup._RustPumpState,
    ) -> None:
        """Record the blocking-mode restoration a rollback performs."""
        self.restores += 1
        self._original_restore(state)

    def raise_signal(self, event: PumpEvent) -> None:
        """Raise the shutdown signal on the configured hold transition."""
        if event.phase == "handoff_hold" and event.held_delta == self.delta:
            raise KeyboardInterrupt

    def run(self) -> None:
        """Run the hand-off and assert the signal left nothing stranded."""
        with owned_fds() as (reader_fd, writer_fd):
            handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
                reader_fd=reader_fd,
                writer_fd=writer_fd,
                cleanup_grace_s=0.5,
            )
            with (
                observe_pump(self.raise_signal),
                observe_pump(PumpMetricsHook(self.collector, registry=self.registry)),
                observe_pump(self.events.append),
                pytest.raises(KeyboardInterrupt),
            ):
                asyncio.run(
                    _pipeline_streams._run_rust_pump(
                        reader=SETTLED_READER,
                        writer=None,
                        handoff=handoff,
                        dispatch=make_pump_dispatch_plan(
                            pipeline_backend=PipelinePumpBackend(
                                PipelinePumpAvailability.ABSENT
                            ),
                            dependencies=_PumpStreamDispatchDependencies(),
                        ),
                    )
                )
            os.fstat(reader_fd)
            os.fstat(writer_fd)

        assert self.resume_calls == 1, "the signal must resume the paused reader once"
        assert self.submissions == 0, "the signal must prevent the submission"
        assert len(self.acquired) == 2, "acquisition must open both worker descriptors"
        assert_fds_closed(self.acquired)
        assert self.collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
            "the release must still reach the metrics hook registered after the "
            "observer that raised"
        )
