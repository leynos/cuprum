"""Acquisition and drain failures around the native pump hand-off.

The hand-off acquires its worker descriptors before the buffered drain. These
tests pin the two failure paths that ordering creates. A failed acquisition
resumes the reader and falls back to the Python pump with the buffered prefix
intact. A drain that fails or is cancelled closes the unactivated pair,
resumes the reader, and re-raises the original exception, so that hop settles
without a fallback.
"""

from __future__ import annotations

import asyncio
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    ScopeConfig,
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_stream_native_drain,
    _pipeline_streams,
    scoped,
    sh,
)
from cuprum._testing import set_rust_availability_for_testing
from cuprum.adapters.pump_metrics import (
    RUST_PUMP_HANDOFF_TOTAL,
    RUST_PUMP_HELD_PAIRS,
    HeldPairCounterRegistry,
    PumpMetricsHook,
)
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump
from cuprum.unittests._pump_stream_dispatch_support import (
    SETTLED_READER,
    _FdTransport,
    _nonblocking_pipe_pair,
    _RecordingWriter,
    clear_backend_caches,
)
from cuprum.unittests._rust_pump_test_helpers import RecordingCollector, owned_fds
from tests.helpers.catalogue import python_catalogue

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")

_PREFIX = b"buffered prefix"


def test_acquisition_failure_skips_drain_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed acquisition resumes the reader before the Python pump runs."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    set_rust_availability_for_testing(is_available=True)
    drain_calls = 0

    async def record_drain(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Record an unexpected buffered drain."""
        del reader, writer
        nonlocal drain_calls
        drain_calls += 1
        await asyncio.sleep(0)

    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", record_drain)
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        lambda **_kwargs: None,
    )

    async def exercise() -> tuple[int, int, int, bytes, bool]:
        """Drive dispatch with a reader whose acquisition must fail."""
        reader = asyncio.StreamReader()
        reader_transport = _FdTransport(read_fd)
        reader.set_transport(typ.cast("asyncio.BaseTransport", reader_transport))
        reader.feed_data(_PREFIX)
        reader.feed_eof()
        writer = _RecordingWriter(write_fd)
        await _pipeline_streams._pump_stream_dispatch(
            reader,
            typ.cast("asyncio.StreamWriter", writer),
        )
        return (
            reader_transport.pause_calls,
            reader_transport.resume_calls,
            drain_calls,
            bytes(writer.written),
            writer.eof,
        )

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        pauses, resumes, drains, delivered, eof = asyncio.run(exercise())

    assert pauses == 1, "the reader must be paused"
    assert resumes == 1, (
        "a failed acquisition must resume the reader before the fallback"
    )
    assert drains == 0, "a failed acquisition must not drain the buffer"
    assert delivered == _PREFIX, (
        "the Python pump must deliver the still-buffered prefix"
    )
    assert eof, "the Python pump must signal downstream EOF"


class _DrainFailureHarness:
    """Drive a drain failure over an acquired pair and record its release."""

    def __init__(
        self,
        error: BaseException,
        *,
        shutdown_signal: BaseException | None = None,
    ) -> None:
        """Capture the failure and the seams that observe cleanup."""
        self.error = error
        self.shutdown_signal = shutdown_signal
        self.resume_calls = 0
        self.acquired: list[int] = []
        self.events: list[PumpEvent] = []
        self.collector = RecordingCollector()
        self.registry = HeldPairCounterRegistry()
        self.held_during_drain: float | None = None
        self.close_worker_fd = mock.Mock(
            wraps=_pipeline_stream_native_drain._close_native_pump_worker_fd
        )
        self._original_open = (
            _pipeline_stream_native_cleanup._open_native_pump_worker_fds
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the pause, drain-failure, and recording seams."""
        monkeypatch.setattr(
            _pipeline_streams,
            "_pause_reader_transport",
            self.pause_reader,
        )
        monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", self.fail_drain)
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_open_native_pump_worker_fds",
            self.record_open,
        )
        # The drain module resolves the close helper, so patching the
        # cleanup module's re-export would miss the consumer.
        monkeypatch.setattr(
            _pipeline_stream_native_drain,
            "_close_native_pump_worker_fd",
            self.close_worker_fd,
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

    def record_open(
        self,
        **kwargs: int,
    ) -> _pipeline_stream_fds._NativePumpWorkerFds | None:
        """Record the worker pair the acquisition actually opened."""
        worker_fds = self._original_open(**kwargs)
        if worker_fds is not None:
            self.acquired.extend([worker_fds.reader_fd, worker_fds.writer_fd])
        return worker_fds

    async def fail_drain(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Raise the parametrized drain failure."""
        del reader, writer
        await asyncio.sleep(0)
        self.held_during_drain = self._latest_held_pairs()
        raise self.error

    def _latest_held_pairs(self) -> float | None:
        """Return the held-pair gauge as the drain sees it."""
        values = self.collector.gauge_values(RUST_PUMP_HELD_PAIRS)
        return values[-1] if values else None

    def raise_shutdown_signal(self, event: PumpEvent) -> None:
        """Raise the configured shutdown signal from the drain outcome."""
        signal = self.shutdown_signal
        if signal is not None and event.phase == "handoff":
            raise signal

    def run(self) -> None:
        """Run the hand-off over a private pipe and assert its rollback."""
        observed: list[BaseException] = []

        async def exercise(
            handoff: _pipeline_stream_native_cleanup._RustPumpHandoff,
        ) -> None:
            """Record the exception the hand-off raises inside the loop."""
            try:
                await _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=handoff,
                )
            except BaseException as exc:
                observed.append(exc)
                raise

        with (
            owned_fds() as (reader_fd, writer_fd),
            observe_pump(self.events.append),
            observe_pump(PumpMetricsHook(self.collector, registry=self.registry)),
            observe_pump(self.raise_shutdown_signal),
        ):
            handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
                reader_fd=reader_fd,
                writer_fd=writer_fd,
                cleanup_grace_s=0.5,
            )
            expected = self.shutdown_signal or self.error
            with pytest.raises(type(expected)):
                asyncio.run(exercise(handoff))
            # ``asyncio.run`` rebuilds a cancelled task's exception, so identity
            # is asserted where the hand-off actually raises it.
            assert len(observed) == 1, "the drain failure must be observed exactly once"
            assert observed[0] is expected, (
                "the drain failure must propagate unchanged inside the loop"
            )
            if self.shutdown_signal is not None:
                assert observed[0].__context__ is self.error, (
                    "the drain error must stay reachable as the raised context"
                )
            self._assert_released(reader_fd, writer_fd)
        assert self.resume_calls == 1, "the failure must resume the paused reader once"

    def _assert_released(self, reader_fd: int, writer_fd: int) -> None:
        """Assert the unactivated pair closed once and the transports survived."""
        expected = (
            RustPumpHandoffOutcome.DRAIN_CANCELLED
            if isinstance(self.error, asyncio.CancelledError)
            else RustPumpHandoffOutcome.DRAIN_FAILED
        )
        assert len(self.acquired) == 2, "acquisition must open both worker descriptors"
        assert self.close_worker_fd.call_args_list == [
            mock.call(self.acquired[0]),
            mock.call(self.acquired[1]),
        ], "the unactivated pair must be closed exactly once in reader-first order"
        for fd in self.acquired:
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)
        os.fstat(reader_fd)
        os.fstat(writer_fd)
        assert self.held_during_drain == pytest.approx(1.0), (
            "the acquired pair must be reported as held while the drain runs"
        )
        assert self.collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
            "the hold must be released exactly once, after the pair is closed"
        )
        assert [event.outcome for event in self.events if event.phase == "handoff"] == [
            expected
        ], "the drain failure must settle the hop with its own bounded outcome"
        assert self.collector.counters == [
            (
                RUST_PUMP_HANDOFF_TOTAL,
                1.0,
                {"outcome": expected},
            )
        ], "the drain failure must increment one bounded hand-off metric"


@pytest.mark.parametrize(
    "error",
    [OSError("drain failed"), asyncio.CancelledError()],
    ids=["oserror", "cancelled"],
)
def test_drain_failure_closes_acquired_pair_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """A drain failure releases the acquired pair and re-raises unchanged."""
    harness = _DrainFailureHarness(error)
    harness.install(monkeypatch)

    harness.run()


def test_drain_failure_observer_shutdown_signal_takes_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown signal from a pump observer outranks the drain error."""
    harness = _DrainFailureHarness(
        OSError("drain failed"),
        shutdown_signal=KeyboardInterrupt(),
    )
    harness.install(monkeypatch)

    harness.run()


def test_blocking_setup_failure_releases_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused activation releases the held pair and keeps the fallback."""
    collector = RecordingCollector()
    registry = HeldPairCounterRegistry()
    events: list[PumpEvent] = []

    def refuse_blocking(**_kwargs: int) -> typ.NoReturn:
        """Refuse the blocking switch the real activation must roll back."""
        msg = "blocking mode refused"
        raise OSError(msg)

    monkeypatch.setattr(
        _pipeline_stream_fds,
        "_set_stream_fds_blocking",
        refuse_blocking,
    )

    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        with (
            observe_pump(events.append),
            observe_pump(PumpMetricsHook(collector, registry=registry)),
        ):
            handled = asyncio.run(
                _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=handoff,
                )
            )

    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a refused activation must keep the Python fallback"
    )
    assert collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
        "the activation exit must release the hold exactly once"
    )
    assert [event.outcome for event in events if event.phase == "handoff"] == [
        RustPumpHandoffOutcome.BLOCKING_SETUP_FAILED
    ], "the activation refusal must report its own bounded outcome"


def test_submission_releases_the_hold_before_native_work_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hold ends when activation hands the pair to the completion callback."""
    collector = RecordingCollector()
    registry = HeldPairCounterRegistry()
    held_at_submission: list[float | None] = []

    def record_submission(
        *,
        state: _pipeline_stream_native_cleanup._RustPumpState,
    ) -> None:
        """Record the hold and release the pair the callback would own."""
        held_at_submission.append(
            (collector.gauge_values(RUST_PUMP_HELD_PAIRS) or [None])[-1]
        )
        _pipeline_stream_native_drain._close_native_pump_worker_fd(state.reader_fd)
        _pipeline_stream_native_drain._close_native_pump_worker_fd(state.writer_fd)

    # The seam is awaited, so the synchronous double is wrapped rather than
    # given a dummy await just to satisfy the coroutine contract.
    monkeypatch.setattr(
        _pipeline_streams,
        "_run_rust_pump_with_blocking_fds",
        mock.AsyncMock(side_effect=record_submission),
    )

    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        with observe_pump(PumpMetricsHook(collector, registry=registry)):
            handled = asyncio.run(
                _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=handoff,
                )
            )

    assert handled is not _pipeline_streams._RustHopResult.DECLINED, (
        "an activation that succeeds must report the hand-off"
    )
    assert held_at_submission == [0.0], (
        "the coordinator must hold nothing once the worker owns the pair"
    )
    assert collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
        "the submission exit must release the hold exactly once"
    )


def _assert_fds_closed(fds: list[int]) -> None:
    """Assert every descriptor in ``fds`` has been closed."""
    for fd in fds:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)


class _HoldSignalHarness:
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
                    )
                )
            os.fstat(reader_fd)
            os.fstat(writer_fd)

        assert self.resume_calls == 1, "the signal must resume the paused reader once"
        assert self.submissions == 0, "the signal must prevent the submission"
        assert len(self.acquired) == 2, "acquisition must open both worker descriptors"
        _assert_fds_closed(self.acquired)
        assert self.collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
            "the release must still reach the metrics hook registered after the "
            "observer that raised"
        )


def test_a_shutdown_signal_at_acquisition_releases_the_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal raised while the acquisition is published closes the pair."""
    harness = _HoldSignalHarness(delta=1)
    harness.install(monkeypatch)

    harness.run()

    assert harness.restores == 0, "no blocking mode was engaged to restore"
    assert [event.outcome for event in harness.events if event.phase == "handoff"] == [
        RustPumpHandoffOutcome.HOLD_OBSERVER_SHUTDOWN
    ], "a hold observer shutdown is not a drain failure"


def test_a_shutdown_signal_at_release_rolls_back_the_activated_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal raised after activation restores the pair before it travels."""
    harness = _HoldSignalHarness(delta=-1)
    harness.install(monkeypatch)

    harness.run()

    assert harness.restores == 1, (
        "the activated pair must have its blocking mode restored before the "
        "signal travels"
    )
    assert [event.outcome for event in harness.events if event.phase == "handoff"] == [
        RustPumpHandoffOutcome.SUBMISSION_ABANDONED
    ], "an abandoned submission must settle with its own bounded outcome"


class _UnexpectedActivationFailure:
    """Fail state construction after blocking activation, as a fault would."""

    def __init__(self) -> None:
        """Start with no recorded resume, close, or blocking observation."""
        self.resume_calls = 0
        self.acquired: list[int] = []
        self.close_calls: dict[int, int] = {}
        self.blocking_at_close: dict[int, bool] = {}
        self.construction_failure = RuntimeError("activation failed unexpectedly")
        self._original_open = (
            _pipeline_stream_native_cleanup._open_native_pump_worker_fds
        )
        self._original_close = (
            _pipeline_stream_native_drain._close_native_pump_worker_fd
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the pause, drain, acquisition, close, and state seams."""
        monkeypatch.setattr(
            _pipeline_streams,
            "_pause_reader_transport",
            lambda _reader: _pipeline_stream_fds._ReaderPause(resume=self.resume),
        )
        monkeypatch.setattr(
            _pipeline_streams,
            "_drain_reader_buffer",
            # The drain reports whether the prefix found the downstream gone;
            # this act models a clean prefix, so the answer is an explicit
            # False rather than an AsyncMock's truthy sentinel.
            mock.AsyncMock(return_value=False),
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_open_native_pump_worker_fds",
            self.record_open,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_drain,
            "_close_native_pump_worker_fd",
            self.record_close,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_RustPumpState",
            self.fail_construction,
        )

    def resume(self) -> None:
        """Record restoration of the paused reader."""
        self.resume_calls += 1

    def record_open(
        self,
        **kwargs: int,
    ) -> _pipeline_stream_fds._NativePumpWorkerFds | None:
        """Record the pair, starting it non-blocking as asyncio leaves it."""
        worker_fds = self._original_open(**kwargs)
        if worker_fds is not None:
            for worker_fd in (worker_fds.reader_fd, worker_fds.writer_fd):
                os.set_blocking(worker_fd, False)
                self.acquired.append(worker_fd)
        return worker_fds

    def record_close(self, worker_fd: int) -> None:
        """Observe the mode a close sees, then close the descriptor once."""
        self.blocking_at_close[worker_fd] = os.get_blocking(worker_fd)
        self.close_calls[worker_fd] = self.close_calls.get(worker_fd, 0) + 1
        self._original_close(worker_fd)

    def fail_construction(self, *args: object, **kwargs: object) -> typ.NoReturn:
        """Raise where the state object is built, after blocking activation."""
        del args, kwargs
        raise self.construction_failure


def test_a_state_construction_failure_rolls_back_the_activated_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after blocking activation restores and closes the pair once."""
    failure = _UnexpectedActivationFailure()
    failure.install(monkeypatch)
    collector = RecordingCollector()
    registry = HeldPairCounterRegistry()

    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        with (
            observe_pump(PumpMetricsHook(collector, registry=registry)),
            pytest.raises(RuntimeError) as raised,
        ):
            asyncio.run(
                _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=handoff,
                )
            )

    assert raised.value is failure.construction_failure, (
        "the construction failure must reach the caller unchanged"
    )
    assert failure.resume_calls == 1, (
        "a state construction failure must resume the reader"
    )
    assert len(failure.acquired) == 2, "acquisition must open both worker descriptors"
    _assert_fds_closed(failure.acquired)
    assert failure.close_calls == dict.fromkeys(failure.acquired, 1), (
        "each owned descriptor must close exactly once"
    )
    assert failure.blocking_at_close == dict.fromkeys(failure.acquired, False), (
        "the rollback must restore the modes blocking activation changed"
    )
    assert collector.gauge_values(RUST_PUMP_HELD_PAIRS) == [1.0, 0.0], (
        "a state construction failure must still release the hold"
    )


def test_acquisition_failure_keeps_public_pipeline_output_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed acquisition falls back without disturbing the public pipeline.

    The hop is forced onto the native backend and its acquisition seam is made
    to decline, so the end-to-end run proves the Python fallback carries the
    payload and both stages complete rather than that the private seam merely
    returns ``False``.
    """
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    set_rust_availability_for_testing(is_available=True)
    open_worker_fds = mock.Mock(return_value=None)
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        open_worker_fds,
    )
    catalogue, python_program = python_catalogue()
    python = sh.make(python_program, catalogue=catalogue)
    producer = python("-c", "import sys; sys.stdout.write('buffered prefix')")
    consumer = python(
        "-c",
        "import sys; sys.stdout.write(sys.stdin.read().upper())",
    )

    with scoped(ScopeConfig(allowlist=frozenset([python_program]))):
        result = (producer | consumer).run_sync(timeout=5.0)

    assert open_worker_fds.call_count == 1, (
        "the hop must reach the acquisition seam, or this test proves nothing"
    )
    assert open_worker_fds.call_args_list[0].kwargs, (
        "acquisition must be asked for the hand-off's descriptors"
    )
    assert result.stdout == "BUFFERED PREFIX", (
        "the Python fallback must deliver the pipeline payload unchanged"
    )
    assert [stage.exit_code for stage in result.stages] == [0, 0], (
        "both stages must complete despite the failed acquisition"
    )
