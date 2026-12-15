"""Shared support for tests that observe Rust-pump routing decisions.

Both the log-record tests and the metrics tests have to reach the *real*
decline paths rather than calling the recording helper directly — a helper
called by hand proves only that the helper works, not that the pump still calls
it. The triggers below therefore drive ``_pump_over_raw_fds`` and
``_try_rust_pump`` with exactly the descriptor state each seam refuses, so
deleting the call site fails every test that uses them.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import os
import sys
import threading
import time
import types
import typing as typ

import pytest

from cuprum import (
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_streams,
    _streams_rs,
)
from cuprum.pump_events import RustPumpDeclineReason
from cuprum.pump_observation import _emit_rust_pump_hold

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.pump_events import PumpEvent


class RecordingCollector:
    """Metrics collector double that keeps every call with its labels.

    ``InMemoryMetrics`` discards labels, which is exactly the dimension these
    tests exist to pin, so the label mapping is copied per call here.
    """

    def __init__(self) -> None:
        """Start with no recorded counter, histogram, or gauge calls."""
        self.counters: list[tuple[str, float, dict[str, str]]] = []
        self.histograms: list[tuple[str, float, dict[str, str]]] = []
        self.gauges: list[tuple[str, float, dict[str, str]]] = []

    def inc_counter(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a counter increment and the labels it carried."""
        self.counters.append((name, value, dict(labels)))

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a histogram observation and the labels it carried."""
        self.histograms.append((name, value, dict(labels)))

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a gauge value and the labels it carried."""
        self.gauges.append((name, value, dict(labels)))

    def counter_names(self) -> list[str]:
        """Return the names of the counters recorded, in call order."""
        return [name for name, _value, _labels in self.counters]

    def gauge_values(self, name: str) -> list[float]:
        """Return the values recorded for gauge ``name``, in call order."""
        return [value for gauge, value, _labels in self.gauges if gauge == name]


class SlottedGaugeCollector:
    """A gauge collector with no ``__weakref__`` slot."""

    __slots__ = ("gauges",)

    def __init__(self) -> None:
        """Start with no recorded gauge values."""
        self.gauges: list[float] = []

    def inc_counter(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore counter increments."""
        del name, value, labels

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore histogram observations."""
        del name, value, labels

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record the reported value."""
        del name, labels
        self.gauges.append(value)


class NestedHoldEmitter:
    """Emit a matching hold from inside a delivery it was armed for.

    Pump hooks run inline on the emitting thread, so a hook that emits nests a
    second emission inside the delivery of the first. :meth:`arm` decides, for
    the calling thread only, whether that thread's deliveries through this hook
    nest a hold; arming from the thread that will emit keeps one worker's
    decision from leaking into a delivery paused on another thread. The
    thread-local guard keeps the nested emission from nesting again.
    """

    def __init__(self) -> None:
        """Start without a pending nesting decision."""
        self._pending = threading.local()
        self._nesting = threading.local()

    def arm(self, *, nest: bool) -> None:
        """Decide whether this thread's deliveries nest a hold from now on."""
        self._pending.nest = nest

    def __call__(self, event: PumpEvent) -> None:
        """Emit a hold of the same direction, once, without recursion."""
        delta = event.held_delta
        if not getattr(self._pending, "nest", False) or delta is None:
            return
        if getattr(self._nesting, "active", False):
            return
        self._nesting.active = True
        try:
            _emit_rust_pump_hold(delta)
        finally:
            self._nesting.active = False


class PausingHook:
    """Pause one armed delivery so another thread can emit in between.

    Pump hooks run inline on the thread delivering the event, so a hook that
    blocks holds the delivery open between the hooks registered after it. A
    test arms the hook on the thread about to emit, waits for :attr:`paused`,
    lets another thread finish an emission of its own, and then calls
    :meth:`release`; the remaining hooks then see the event that was held.
    """

    def __init__(self) -> None:
        """Start with no armed pause and both handshake events clear."""
        self._armed = threading.local()
        self.paused = threading.Event()
        self.resume = threading.Event()

    def arm(self) -> None:
        """Pause the next delivery on the calling thread, once."""
        self._armed.pause = True

    def wait_paused(self, timeout: float) -> bool:
        """Wait for the armed delivery to reach this hook.

        Returns
        -------
        bool
            Whether the delivery paused before ``timeout`` elapsed.
        """
        return self.paused.wait(timeout=timeout)

    def release(self) -> None:
        """Let a paused delivery continue and clear the handshake."""
        self.paused.clear()
        self.resume.set()

    def is_open(self) -> bool:
        """Whether a release is still unclaimed, so an armed delivery cannot block."""
        return self.resume.is_set()

    def reset(self) -> None:
        """Close the handshake so a later replay starts with the gate shut.

        Cleaning up a failed replay releases the gate, which leaves the resume
        event set. Without this reset a delivery armed by the next replay would
        find that event already set and run straight through the gate, so the
        planned interleaving would not happen.
        """
        self.paused.clear()
        self.resume.clear()

    def __call__(self, event: PumpEvent) -> None:
        """Hold the armed delivery until the test releases it."""
        del event
        if not getattr(self._armed, "pause", False):
            return
        self._armed.pause = False
        self.paused.set()
        assert self.resume.wait(timeout=10.0), "the test must release the delivery"
        self.resume.clear()


@dc.dataclass(slots=True)
class ControllableMonotonicClock:
    """A monotonic clock double advanced explicitly by a timing test."""

    value: float = 0.0

    def __call__(self) -> float:
        """Return the current simulated monotonic time."""
        return self.value

    def advance(self, seconds: float) -> None:
        """Advance simulated time by a non-negative test-controlled duration."""
        self.value += seconds

    def advance_to(self, instant: float) -> None:
        """Set the simulated time to an absolute ``instant``.

        Absolute placement, unlike :meth:`advance`, does not accumulate: a test
        that drives a double more than once lands on the same instant every
        time, so the bound it is testing cannot drift with the attempt count.
        """
        self.value = instant


@dc.dataclass(slots=True)
class HeldNativePump:
    """Worker double held past cancellation grace until a test releases it."""

    started: threading.Event = dc.field(default_factory=threading.Event)
    release: threading.Event = dc.field(default_factory=threading.Event)
    finished: threading.Event = dc.field(default_factory=threading.Event)

    def __call__(self, reader_fd: int, writer_fd: int) -> int:
        """Hold native descriptor ownership until ``release`` is set."""
        del reader_fd, writer_fd
        self.started.set()
        deadline = time.monotonic() + 5.0
        if not self.release.wait(timeout=max(0.0, deadline - time.monotonic())):
            msg = "held native worker was not released before its deadline"
            raise TimeoutError(msg)
        self.finished.set()
        return 0


def fail_engage(**_kwargs: object) -> object:
    """Refuse to switch the descriptors to blocking mode."""
    msg = "blocking mode is unavailable for this descriptor pair"
    raise OSError(msg)


def fail_engage_with_value_error(**_kwargs: object) -> object:
    """Refuse the descriptors with ``ValueError`` rather than ``OSError``.

    Injected rather than provoked: on CPython ``os.set_blocking`` reports a bad
    descriptor as ``OSError``. The refusal is doubled anyway because
    ``_restore_stream_fd_blocking`` already suppresses ``ValueError``, so the
    module treats it as a possible outcome of the same call; the two halves of
    that lifecycle have to agree, or a ``ValueError`` would escape the decline
    seam and crash a hop the fallback could have carried.

    Raises
    ------
    ValueError
        Always, to model a blocking-mode refusal.
    """
    msg = "I/O operation on closed file"
    raise ValueError(msg)


@contextlib.contextmanager
def owned_fds() -> cabc.Iterator[tuple[int, int]]:
    """Yield a private pipe's descriptors, closing both on exit.

    The pump seams are doubled out in every path below, but only by
    convention: ``_pause_reader_transport`` reports ``may_hand_off=True`` for a
    reader with no transport, so a caller that forgets one patch reaches
    ``_BlockingModeGuard.engage`` for real. Against descriptors 1 and 2 that is
    an ``fcntl`` on the test runner's own stdout and stderr, and the damage
    surfaces far from here. Descriptors this helper owns make the same mistake
    harmless.

    Yields
    ------
    tuple[int, int]
        Reader and writer descriptors for a private pipe.
    """
    reader_fd, writer_fd = os.pipe()
    try:
        yield reader_fd, writer_fd
    finally:
        for fd in (reader_fd, writer_fd):
            # The Rust pump closes the writer on return, so a real hand-off may
            # already have taken one of these.
            with contextlib.suppress(OSError):
                os.close(fd)


def force_pause_outcome(
    monkeypatch: pytest.MonkeyPatch,
    *,
    decline_reason: RustPumpDeclineReason | None = None,
) -> None:
    """Force the reader-pause seam to the given outcome."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        lambda _reader: _pipeline_stream_fds._ReaderPause(
            decline_reason=decline_reason,
        ),
    )


class PauseOnlyTransport:
    """A transport offering ``pause_reading`` but no ``resume_reading``."""

    def __init__(self) -> None:
        """Start with no calls recorded."""
        self.pause_calls = 0

    def pause_reading(self) -> None:
        """Record a pause that could never be undone."""
        self.pause_calls += 1


class TransportOnlyReader:
    """Minimal ``StreamReader`` stand-in exposing a ``transport`` attribute."""

    def __init__(self, transport: object) -> None:
        """Wrap ``transport`` as the reader's public transport."""
        self.transport = transport


def allow_pause(monkeypatch: pytest.MonkeyPatch, *, may_hand_off: bool) -> None:
    """Force the reader-pause seam to the given hand-off verdict."""
    # A permitted hand-off names no decline; a refused one must name a reason,
    # because the verdict is derived from it and a refusal without a reason
    # would be unrepresentable rather than merely unhelpful.
    decline_reason = None if may_hand_off else RustPumpDeclineReason.READER_PAUSE_FAILED
    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        lambda _reader: _pipeline_stream_fds._ReaderPause(
            decline_reason=decline_reason
        ),
    )


def decline_on_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose platform cannot safely use the native pump."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: False,
    )
    reader = typ.cast("asyncio.StreamReader", object())
    asyncio.run(_pipeline_streams._try_rust_pump(reader, None))


def decline_on_missing_fds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose streams expose no raw descriptors."""
    monkeypatch.setattr(
        _pipeline_streams,
        "_native_pump_supported_on_platform",
        lambda: True,
    )
    reader = typ.cast("asyncio.StreamReader", object())
    asyncio.run(_pipeline_streams._try_rust_pump(reader, None))


def decline_on_pause_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose reader transport cannot be paused."""
    allow_pause(monkeypatch, may_hand_off=False)
    run_raw_fd_pump()


def _decline_on_blocking_refusal(
    monkeypatch: pytest.MonkeyPatch,
    engage: cabc.Callable[..., object],
) -> None:
    """Route a hop whose blocking seam refuses via ``engage``.

    Asserts the fallback signal as well as driving the path, because a refusal
    that escaped as an exception would never reach the decline seam at all —
    and a caller that then crashed would leave the log and counter assertions
    downstream with nothing to disprove.
    """
    allow_pause(monkeypatch, may_hand_off=True)
    monkeypatch.setattr(_pipeline_stream_fds._BlockingModeGuard, "engage", engage)
    handled = run_raw_fd_pump()
    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a blocking-mode refusal must decline the fast path and fall back to "
        f"the Python pump, found handled={handled!r}"
    )


def decline_on_blocking_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose descriptors cannot be made blocking."""
    _decline_on_blocking_refusal(monkeypatch, fail_engage)


def decline_on_blocking_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose blocking toggle refuses with ``ValueError``."""
    _decline_on_blocking_refusal(monkeypatch, fail_engage_with_value_error)


def decline_on_duplicate_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route a hop whose worker descriptors cannot be duplicated.

    This is the seam the intermittent native hand-off hang lived on. The
    descriptors are extracted and then re-opened for the worker, so a
    transport that asyncio closes in between makes the re-open fail — an
    ``ENOENT`` from ``/proc/self/fd``, or a ``dup`` refusal off Linux. The
    trigger doubles that refusal out rather than provoking the race, because
    a test that waits for a genuine race reports flaky, not failing.
    """
    allow_pause(monkeypatch, may_hand_off=True)
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        lambda **_kwargs: None,
    )
    handled = run_raw_fd_pump()
    assert handled is _pipeline_streams._RustHopResult.DECLINED, (
        "a duplicate-setup failure must decline the fast path and fall back to "
        f"the Python pump, found handled={handled!r}"
    )


def run_raw_fd_pump() -> _pipeline_streams._RustHopResult:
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
            )
        )


class _NoopGuard:
    """Blocking-mode guard double whose restore does nothing."""

    def restore(self) -> None:
        """Restore nothing; the descriptors here are placeholders."""


class RecordingGuard:
    """Blocking-mode guard double that records restoration ordering."""

    def __init__(self, events: list[str]) -> None:
        """Store the shared ordering log."""
        self.events = events

    def restore(self) -> None:
        """Record restoration after worker settlement."""
        self.events.append("restored")


@dc.dataclass(slots=True)
class PumpTransfer:
    """Synchronization state for a cancellation transfer."""

    events: list[str]
    started: threading.Event
    release: threading.Event


async def run_fake_pump(
    pump: cabc.Callable[[int, int], int],
    *,
    events: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run a fake Rust pump over descriptors owned by this helper."""
    install_fake_pump(monkeypatch, pump)
    with owned_fds() as (reader_fd, writer_fd):
        state = _pipeline_stream_native_cleanup._RustPumpState(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            blocking_mode_guard=typ.cast(
                "_pipeline_stream_fds._BlockingModeGuard", RecordingGuard(events)
            ),
            resume_reader=None,
        )
        await _pipeline_streams._run_rust_pump_with_blocking_fds(state=state)


async def cancel_fake_pump(
    transfer: PumpTransfer,
    pump: cabc.Callable[[int, int], int],
    *,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel a live fake worker, then release it for callback cleanup."""
    install_fake_pump(monkeypatch, pump)
    with owned_fds() as (reader_fd, writer_fd):
        state = _pipeline_stream_native_cleanup._RustPumpState(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            blocking_mode_guard=typ.cast(
                "_pipeline_stream_fds._BlockingModeGuard",
                RecordingGuard(transfer.events),
            ),
            resume_reader=None,
        )
        task = asyncio.create_task(
            _pipeline_streams._run_rust_pump_with_blocking_fds(state=state),
        )
        started = await asyncio.to_thread(transfer.started.wait, 5.0)
        assert started, "the worker did not start, so cancellation was not mid-transfer"
        task.cancel()
        await asyncio.sleep(0)
        transfer.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task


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
        lambda **_kwargs: _NoopGuard(),
    )
    install_fake_pump(monkeypatch, close_writer_and_succeed)
    return run_raw_fd_pump()


class _FakeStreamsModule(types.ModuleType):
    """A ``cuprum._streams_rs`` stand-in declaring the pump entry point.

    A bare ``ModuleType`` has no such attribute to assign to, so the assignment
    needs either a type suppression or this declaration. ``setattr`` is not the
    third option: the lint suite rejects it for a constant attribute name.
    """

    rust_pump_stream: cabc.Callable[[int, int], int]
    rust_pump_pipeline_stream: cabc.Callable[[int, int], tuple[int, bool]]

    def has_pipeline_pump(self) -> bool:
        """Report the pipeline entry point as present, as this stub provides it."""
        return True


def install_fake_pump(
    monkeypatch: pytest.MonkeyPatch,
    pump: cabc.Callable[[int, int], int | tuple[int, bool]],
) -> None:
    """Replace both native pump entry points with ``pump``.

    A double may report either the standalone byte count or the pipeline's
    ``(bytes_written, downstream_closed)`` pair. A bare count is reported as a
    clean transfer; a scenario that needs a close returns the pair.
    """
    fake_streams_rs = _FakeStreamsModule("cuprum._streams_rs")

    def pipeline(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> tuple[int, bool]:
        """Report the double's result in the pipeline entry point's shape."""
        del buffer_size
        result = pump(reader_fd, writer_fd)
        return result if isinstance(result, tuple) else (result, False)

    def standalone(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> int:
        """Report the byte count the standalone entry point returns."""
        del buffer_size
        result = pump(reader_fd, writer_fd)
        return result[0] if isinstance(result, tuple) else result

    fake_streams_rs.rust_pump_stream = standalone
    fake_streams_rs.rust_pump_pipeline_stream = pipeline
    monkeypatch.setitem(sys.modules, "cuprum._streams_rs", fake_streams_rs)
    # The entry module consults these before the loaded extension, so the
    # substituted backend has to be visible there too.
    monkeypatch.setattr(_streams_rs, "rust_pump_pipeline_stream", pipeline)
    monkeypatch.setattr(_streams_rs, "has_pipeline_pump", lambda: True)


def install_pipeline_pump(
    monkeypatch: pytest.MonkeyPatch,
    pump: cabc.Callable[[int, int], int | None],
) -> None:
    """Replace the pipeline entry point with an int-returning ``pump``.

    These doubles predate the pipeline entry point and report only a byte
    count, so the close verdict is supplied here as ``False``: a scenario that
    needs a close states it with :func:`install_fake_pump` instead. Patching
    only ``rust_pump_stream`` would leave the real pipeline callable in place,
    which is the wheel the test suite may not have built.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to substitute the entry point.
    pump : collections.abc.Callable[[int, int], int]
        Double reporting the bytes written.
    """
    import cuprum._streams_rs as streams_rs

    def pipeline_pump(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> tuple[int, bool]:
        """Report the double's byte count with a clean-transfer verdict."""
        del buffer_size
        written = pump(reader_fd, writer_fd)
        return (0 if written is None else written), False

    monkeypatch.setattr(streams_rs, "rust_pump_stream", pump)
    monkeypatch.setattr(streams_rs, "rust_pump_pipeline_stream", pipeline_pump)
    monkeypatch.setattr(streams_rs, "has_pipeline_pump", lambda: True)


def close_writer_and_succeed(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
    """Complete a pump, closing the writer it adopts as the real worker does.

    The native worker borrows its reader and owns its writer: the writer is
    closed before the call returns, while Python keeps the reader and closes it
    after the worker settles. A double that merely returns therefore leaks one
    descriptor per successful hop — invisible in a single call, but unbounded
    across the acts of a stateful test, and it holds a real pipe end open.

    Returns
    -------
    tuple[int, bool]
        The byte count a completing pump reports, which is zero here, and
        whether the transfer ended on a downstream close. A clean transfer
        reports ``False``: the post-close window only exists for a hop that
        stopped short, and claiming a close here would have every clean hop
        settle a reader that is already at end of input.
    """
    del reader_fd
    os.close(writer_fd)
    return 0, False


async def cancel_mid_transfer(
    worker_started: threading.Event,
    release: threading.Event,
) -> None:
    """Start the pump, cancel it mid-transfer, then release the worker."""
    with owned_fds() as (reader_fd, writer_fd):
        await _drive_cancelled_pump(
            worker_started,
            release,
            reader_fd=reader_fd,
            writer_fd=writer_fd,
        )


async def _drive_cancelled_pump(
    worker_started: threading.Event,
    release: threading.Event,
    *,
    reader_fd: int,
    writer_fd: int,
) -> None:
    """Cancel an in-flight pump over ``reader_fd``/``writer_fd``."""
    state = _pipeline_stream_native_cleanup._RustPumpState(
        reader_fd=reader_fd,
        writer_fd=writer_fd,
        blocking_mode_guard=typ.cast(
            "_pipeline_stream_fds._BlockingModeGuard", _NoopGuard()
        ),
        resume_reader=None,
    )
    task = asyncio.create_task(
        _pipeline_streams._run_rust_pump_with_blocking_fds(state=state),
    )
    # `Event.wait` reports timeout by returning False rather than raising, so a
    # discarded result would let the cancellation land before the worker ever
    # started — passing without exercising mid-transfer cancellation at all.
    started = await asyncio.to_thread(worker_started.wait, 5.0)
    assert started, (
        "the pump worker did not start within 5s, so the cancellation below "
        "would not be mid-transfer"
    )
    task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    try:
        await task
    except asyncio.CancelledError:
        return
    msg = "the cancelled hop must report the cancellation to its caller"
    raise AssertionError(msg)


def run_failing_pump_on_a_cancelled_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel a hop whose Rust worker then fails, so the failure is recovered."""
    release = threading.Event()
    worker_started = threading.Event()

    def failing_pump(reader_fd: int, writer_fd: int) -> int:
        """Fail after the cancellation has been delivered."""
        del reader_fd, writer_fd
        worker_started.set()
        deadline = time.monotonic() + 5.0
        if not release.wait(timeout=max(0.0, deadline - time.monotonic())):
            msg = "cancelled native worker was not released before its deadline"
            raise TimeoutError(msg)
        msg = "the pump failed while the hop was being cancelled"
        raise OSError(msg)

    install_fake_pump(monkeypatch, failing_pump)
    asyncio.run(cancel_mid_transfer(worker_started, release))


DECLINE_PATHS: tuple[
    tuple[str, cabc.Callable[[pytest.MonkeyPatch], None], str], ...
] = (
    ("unsupported_platform", decline_on_unsupported_platform, "platform_unsupported"),
    ("missing_fds", decline_on_missing_fds, "raw_fd_unavailable"),
    ("pause_failure", decline_on_pause_failure, "reader_pause_failed"),
    ("blocking_failure", decline_on_blocking_failure, "blocking_mode_unavailable"),
    (
        "blocking_value_error",
        decline_on_blocking_value_error,
        "blocking_mode_unavailable",
    ),
    (
        "duplicate_failure",
        decline_on_duplicate_failure,
        "duplicate_fds_unavailable",
    ),
)
"""Each real decline path paired with the ``reason`` it must report.

Two paths share ``blocking_mode_unavailable`` because the blocking seam can
refuse in two ways, and only one of them was originally caught: a hop that met
``ValueError`` there crashed instead of declining, so the reason is pinned for
both refusals rather than for the exception type that happened to be handled.

``duplicate_fds_unavailable`` is separate for the opposite reason: it used to
be a *fatal* hand-off, published as ``duplicate_writer_failed`` and re-raised,
so the reason name is what stops it drifting back to a raise.
"""
