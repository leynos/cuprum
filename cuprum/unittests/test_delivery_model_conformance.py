"""Replay lifecycle traces through real workers with controlled sink returns."""

from __future__ import annotations

import asyncio
import io
import threading
import time
import typing as typ

import pytest

from cuprum._bounded_delivery import (
    BoundedDelivery,
    _DeliveryPayload,
    _DeliveryResources,
    _DeliveryWorker,
)
from cuprum._bounded_opening import _prepare_presentation
from cuprum._delivery_admission import _DeliveryCapacityError, _WorkerPool
from cuprum._delivery_lifecycle import _close_delivery_worker
from cuprum._delivery_startup import _DeliveryStartup
from cuprum._sink_lifecycle import _SinkBracket
from cuprum.echo_events import EchoErrorCategory, EchoStream
from cuprum.events import TerminalOutcome
from cuprum.sinks import SessionOutcome, SessionStart

if typ.TYPE_CHECKING:
    from cuprum.sinks import OutputSession


class _TraceSink(io.StringIO):
    """Expose the model's operation boundaries without depending on sleep timing."""

    def __init__(self, blocked: str) -> None:
        """Hold exactly one operation until abandonment or cancellation."""
        super().__init__()
        self.blocked = blocked
        self.entered = threading.Event()
        self.release = threading.Event()
        self.trace: list[tuple[str, threading.Thread]] = []

    def step(self, operation: str) -> None:
        """Record entry and return on the actual owner thread."""
        owner = threading.current_thread()
        self.trace.append((f"Enter{operation}", owner))
        if self.blocked == operation:
            self.entered.set()
            if not self.release.wait(10):
                message = "sink watchdog expired"
                raise TimeoutError(message)
        self.trace.append((f"{operation}Return", owner))

    def open_session(self, start: SessionStart) -> OutputSession:
        """Open a frame before returning a distinct session."""
        self.step("Open")
        return _Session(self)

    def write(self, text: str, /) -> int:
        """Observe any write attempted after abandonment."""
        self.step("Write")
        return super().write(text)

    def flush(self) -> None:
        """Observe any flush following a late write."""
        self.step("Flush")


class _Session:
    """Close the frame without closing the destination."""

    def __init__(self, log: _TraceSink) -> None:
        """Keep the original destination."""
        self.log = log

    def close(self, outcome: SessionOutcome) -> None:
        """Expose duplicate close attempts."""
        self.log.step("Close")


def _owner(sink: _TraceSink, pool: _WorkerPool) -> tuple[_SinkBracket, _DeliveryWorker]:
    """Build the representative two-unit queue against the test pool."""
    bracket = _SinkBracket.open(
        sink,
        SessionStart(label="trace", argv=()),
        stderr=io.StringIO(),
        delivery=BoundedDelivery(2, 0),
    )
    opening = bracket.opening
    assert opening is not None, "opening must be deferred until admission"
    routes = {EchoStream.STDOUT: sink, EchoStream.STDERR: sink}
    worker = _DeliveryWorker(
        routes,
        2,
        resources=_DeliveryResources(pool),
        startup=opening.bind_destinations(routes),
    )
    bracket.attach_worker(worker)
    return bracket, worker


async def _drive(
    bracket: _SinkBracket, worker: _DeliveryWorker, sink: _TraceSink
) -> None:
    """Force an active item, a full shared queue and terminal expiry."""
    opening = asyncio.create_task(
        _prepare_presentation(bracket, None, time.monotonic(), time.monotonic)
    )
    await asyncio.sleep(0)
    if sink.blocked == "Open":
        assert sink.entered.wait(2), "the opening operation must be active"
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        return
    await opening
    if sink.blocked == "Close":
        await _close_delivery_worker(worker, drain_grace_s=0)
        return
    item = _DeliveryPayload("a", 1)
    worker.admit_and_enqueue(EchoStream.STDOUT, item, flush=True)
    assert sink.entered.wait(2), "one active operation must be held"
    for stream in (EchoStream.STDERR, EchoStream.STDOUT):
        assert worker.admit_and_enqueue(stream, item, flush=True).lost_bytes == 0, (
            "queue must admit both"
        )
    assert (
        worker.admit_and_enqueue(EchoStream.STDERR, item, flush=True).lost_bytes == 1
    ), "reject overflow"
    assert worker.queued_bytes == 2, "refusal must preserve both retained charges"
    loss = await _close_delivery_worker(worker, drain_grace_s=0)
    assert {event.stream for event in loss} == {EchoStream.STDOUT, EchoStream.STDERR}, (
        "abandonment must report both streams"
    )
    assert all(
        event.error_category is EchoErrorCategory.UNDELIVERED for event in loss
    ), "active and pending operations are unconfirmed"
    assert worker.queued_bytes == 0, "abandonment must retire the queue"


@pytest.mark.parametrize("blocked", ["Open", "Write", "Flush", "Close"])
@pytest.mark.timeout(20)
def test_abandonment_trace(blocked: str) -> None:
    """A surviving worker keeps its slot until the single close returns."""
    pool = _WorkerPool(1)
    sink = _TraceSink(blocked)
    bracket, worker = _owner(sink, pool)
    outcome = SessionOutcome(outcome=TerminalOutcome.CANCELLED)
    try:
        asyncio.run(_drive(bracket, worker, sink))
        bracket.close(outcome=outcome)
        bracket.close(outcome=outcome)
        assert sink.entered.wait(2), "the selected operation must still be held"
        expected_abandoned = int(blocked != "Close")
        assert pool.sample() == (1, expected_abandoned, 0), (
            "only outstanding opening or data delivery counts as abandoned"
        )
        with pytest.raises(_DeliveryCapacityError):
            pool.start(lambda: None)
    finally:
        sink.release.set()
        bracket.close(outcome=outcome)
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), (
        "eventual retirement must terminate the owner"
    )
    operations = ["Open"]
    if blocked in {"Write", "Flush"}:
        operations.append("Write")
    if blocked == "Flush":
        operations.append("Flush")
    operations.append("Close")
    expected = [
        (step, worker.require_thread())
        for op in operations
        for step in (f"Enter{op}", f"{op}Return")
    ]
    assert sink.trace == expected, "only the entered call and one close may finish"
    assert not sink.closed, "the caller retains destination ownership"
    replacement = pool.start(lambda: None)
    replacement.join(2)
    assert not replacement.is_alive(), "exit must permit the next generation"


@pytest.mark.parametrize("decline", [False, True])
@pytest.mark.timeout(20)
def test_claim_before_startup_returns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, *, decline: bool
) -> None:
    """Hold the owner after claim, before its startup callback returns."""
    pool = _WorkerPool(1)
    sink = _TraceSink("Handoff")
    run = _DeliveryStartup.run

    def hold_claim(startup: _DeliveryStartup[object]) -> bool:
        """Expose the interval between a successful claim and writer entry."""
        claimed = run(startup)
        if claimed:
            sink.step("Handoff")
        return claimed

    monkeypatch.setattr(_DeliveryStartup, "run", hold_claim)
    if decline:
        monkeypatch.setattr(sink, "open_session", lambda _start: None)
    bracket, worker = _owner(sink, pool)
    outcome = SessionOutcome(TerminalOutcome.CANCELLED)
    try:
        asyncio.run(_prepare_presentation(bracket, None, 0.0, time.monotonic))
        assert sink.entered.wait(2), "hold the worker after the caller claims opening"
        result = worker.close(0)
        bracket.close(outcome=outcome)
        assert not result.undelivered_bytes, "nothing was queued during opening"
        assert pool.sample() == (1, 0, 0), "a claimed opening is no longer pending"
    finally:
        sink.release.set()
        bracket.close(outcome=outcome)
        worker.close(0)
        if worker.has_worker:
            worker.require_thread().join(2)
    assert pool.sample() == (0, 0, 0), "the worker must exit after handoff"
    closes = [op for op, _ in sink.trace if op == "EnterClose"]
    assert len(closes) == int(not decline), "only an accepted session closes"
    assert "presentation_delivery_failed" not in caplog.messages, "no loss to report"
