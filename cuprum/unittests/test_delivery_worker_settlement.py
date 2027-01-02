"""One admitted worker owns finalization through actual termination."""

from __future__ import annotations

import threading

import pytest

from cuprum._bounded_delivery import _DeliveryResources, _DeliveryWorker
from cuprum._delivery_admission import _WorkerPool
from cuprum._sink_lifecycle import _SinkBracket
from cuprum.events import TerminalOutcome
from cuprum.sh import BoundedDelivery
from cuprum.sinks.base import SessionOutcome
from cuprum.unittests._sink_test_support import BlockedSink


class _Session:
    """Hold finalization until the destination lease can settle."""

    def __init__(self) -> None:
        """Create explicit entry and release coordination."""
        self.log = BlockedSink()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.thread: threading.Thread | None = None
        self.closes = 0
        self.output_at_close: list[str] = []

    def close(self, outcome: SessionOutcome) -> None:
        """Record the owner and wait for controlled eventual completion."""
        self.output_at_close.append(self.log.getvalue())
        self.closes += 1
        self.thread = threading.current_thread()
        self.entered.set()
        if not self.release.wait(5):
            message = "test finalization watchdog"
            raise TimeoutError(message)


class _DeferredSession(_Session):
    """Return from close before the adapter has finished its deferred work."""

    def close(self, outcome: SessionOutcome) -> None:
        """Register a deferred terminal action."""
        self.closes += 1

    def wait_settled(self) -> None:
        """Keep the original worker charged after close returns."""
        self.thread = threading.current_thread()
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError


@pytest.mark.parametrize("session_type", [_Session, _DeferredSession])
def test_original_worker_stays_charged_until_finalization_exits(
    session_type: type[_Session],
) -> None:
    """Public abandonment cannot free capacity while a lease retains work."""
    pool = _WorkerPool(1)
    worker = _DeliveryWorker({}, 1, resources=_DeliveryResources(pool))
    worker.start()
    session = session_type()
    bracket = _SinkBracket(session, delivery=BoundedDelivery(128, 0.0))
    bracket.attach_worker(worker)
    outcome = SessionOutcome(outcome=TerminalOutcome.EXIT_ZERO, exit_code=0)
    try:
        worker.close(0)
        bracket.close_bounded(outcome=outcome)
        assert session.entered.wait(2), "the owner must begin finalization"
        assert session.thread is worker.require_thread(), (
            "finalization must reuse the worker"
        )
        with pytest.raises(RuntimeError, match="capacity"):
            pool.start(lambda: None)
        bracket.close_bounded(outcome=outcome)
        assert session.closes == 1, "repeated close must retain one owner"
    finally:
        session.release.set()
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), (
        "the original worker must eventually exit"
    )
    replacement = pool.start(lambda: None)
    replacement.join(2)
    assert not replacement.is_alive(), "actual exit must restore capacity"


def test_close_wait_cannot_start_settlement() -> None:
    """A premature waiter cannot spend any of the later drain allowance."""
    from cuprum._delivery_settlement import _DeliverySettlement

    times = iter((1.0, 4.0))
    settlement = _DeliverySettlement(clock=times.__next__)
    with pytest.raises(RuntimeError, match="has not started"):
        settlement.wait_close(0)
    assert settlement.start_or_consume(5) == 5, "reserve the whole allowance"
    assert settlement.start_or_consume(5) == 2, "retain the original expiry"


def test_zero_wait_does_not_consume_or_extend_previous_grace() -> None:
    """An event-loop close has zero wait even before the deadline passes."""
    from cuprum._delivery_settlement import _DeliverySettlement

    times = iter((1.0, 2.0, 3.0))
    settlement = _DeliverySettlement(clock=times.__next__)
    assert settlement.start_or_consume(5) == 5, "start with the full allowance"
    assert settlement.start_or_consume(0) == 0, "a cancelled drain cannot wait"
    assert settlement.start_or_consume(5) == 3, "keep the original deadline"


def test_direct_session_close_drains_within_remaining_allowance() -> None:
    """A direct close leaves the loop free to unblock the active FIFO writer."""
    import asyncio

    from cuprum._bounded_delivery import _DeliveryPayload
    from cuprum.echo_events import EchoStream

    session = _Session()
    session.release.set()
    stream = EchoStream.STDOUT
    worker = _DeliveryWorker({stream: session.log}, 1)
    worker.start()
    bracket = _SinkBracket(session, delivery=BoundedDelivery(128, 2.0))
    bracket.attach_worker(worker)
    outcome = SessionOutcome(outcome=TerminalOutcome.EXIT_ZERO, exit_code=0)

    async def close() -> None:
        """Release only after the caller has yielded to the loop during close."""
        asyncio.get_running_loop().call_soon(session.log.release.set)
        await bracket.aclose(outcome=outcome)

    try:
        worker.admit_and_enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert session.log.started.wait(2), "the first write must be in flight"
        worker.admit_and_enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        assert worker.queued_bytes == 1, "the second write must be pending"
        asyncio.run(close())
        assert session.output_at_close == ["ab"], "both writes must precede close"
        assert session.closes == 1, "close must settle under the same deadline"
        assert not worker.undelivered_bytes, "neither write should be abandoned"
    finally:
        session.log.release.set()
        bracket.close_bounded(outcome=outcome, grace=0)
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "the delivery owner must exit"
    assert session.log.getvalue() == "ab", "no further writes may follow close"
    assert session.output_at_close == ["ab"], "the worker must never repeat close"
