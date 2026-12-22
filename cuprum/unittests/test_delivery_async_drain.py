"""Cancellation and bounded resource use at the asynchronous drain boundary."""

from __future__ import annotations

import asyncio
import threading

import pytest

from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
from cuprum._delivery_lifecycle import _close_delivery_worker
from cuprum.echo_events import EchoErrorCategory, EchoEvent, EchoStream
from cuprum.echo_observation import observe_echo
from cuprum.unittests._sink_test_support import BlockedSink


def test_repeated_cancellation_keeps_one_drain_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation must publish outstanding loss without new cleanup threads."""
    sink = BlockedSink(wait_timeout_s=5)
    worker = _DeliveryWorker({EchoStream.STDOUT: sink}, 1)
    events: list[EchoEvent] = []

    def reject_start(_thread: threading.Thread) -> None:
        """Refuse any extra thread after presentation admission."""
        pytest.fail("drain must reuse the admitted worker")

    async def cancel_drain() -> None:
        """Interrupt the caller twice while the worker is in write."""
        task = asyncio.create_task(_close_delivery_worker(worker, drain_grace_s=0.1))
        async with asyncio.timeout(2):
            await asyncio.sleep(0)  # Let the caller install its shield.
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not await _close_delivery_worker(worker), "loss must be reported once"

    try:
        worker.admit_and_enqueue(
            EchoStream.STDOUT, _DeliveryPayload("a", 1), flush=True
        )
        assert sink.started.wait(2), "write must block before drain"
        monkeypatch.setattr(threading.Thread, "start", reject_start)
        with observe_echo(events.append):
            asyncio.run(cancel_drain())
        assert [event.error_category for event in events] == [
            EchoErrorCategory.UNDELIVERED
        ], "repeated cancellation must preserve the outstanding byte"
    finally:
        sink.release.set()
        worker.close(0)
        worker.require_thread().join(2)
