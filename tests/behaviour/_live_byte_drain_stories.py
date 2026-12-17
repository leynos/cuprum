"""The held-child and contention stories for the live-byte drain scenarios.

These stories need a child the test controls through stdin, so they release,
observe, and terminate a handle around a shared helper. They live apart from
:mod:`tests.behaviour._live_byte_drain_support` so neither module nears the
400-line limit; the records, the child builders, and the timeout they use come
from there.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum import StreamClaimedError, StreamClosures
from tests.behaviour._live_byte_drain_support import (
    AWAIT_TIMEOUT_S,
    Child,
    Observation,
    _consumer_into,
    _held_handle,
    _record_closures,
)

if typ.TYPE_CHECKING:
    from cuprum import RunningBytesCommand

__all__ = [
    "closed_then_drained",
    "competing_drains",
    "drain_held_while_observing",
]


async def _finish_held(
    handle: RunningBytesCommand,
    observation: Observation,
    running: asyncio.Future[StreamClosures],
    released: asyncio.Event,
) -> None:
    """Release *handle*, join *running*, and record the closures on *observation*."""
    released.set()
    try:
        closures = await asyncio.wait_for(running, AWAIT_TIMEOUT_S)
        # The drain has returned, so the run must still be unsettled: a helper
        # that settled would show a result here.
        observation.settled_after_drain = handle.result is not None
        await asyncio.wait_for(handle.wait(timeout=AWAIT_TIMEOUT_S), AWAIT_TIMEOUT_S)
        _record_closures(observation, closures)
    finally:
        released.set()
        await handle.terminate()


async def drain_held_while_observing(child: Child) -> Observation:
    """Start a drain on a held child, record its state, then release and finish.

    Parameters
    ----------
    child : Child
        The child the story runs.

    Returns
    -------
    Observation
        What the story observed.
    """
    released = asyncio.Event()
    observation = Observation()
    handle = await _held_handle(child, released)
    async with handle:
        running = asyncio.ensure_future(
            handle.drain(stdout=_consumer_into(bytearray()))
        )
        await asyncio.sleep(0.05)
        observation.settled_at_drain = handle.result is not None
        observation.drain_was_pending = not running.done()
        await _finish_held(handle, observation, running, released)
    return observation


async def competing_drains(child: Child) -> Observation:
    """Start a drain, then attempt a second while the first owns the readers.

    The second drain is bounded, and the handle is owned by an ``async with``
    block from before either drain starts. If the ownership check ever stops
    refusing, the second drain would wait for EOF while the child waits for
    stdin, so the bound is what turns a regression into a failure instead of a
    hung suite, and the block is what still stops the child on that failure.

    Returns
    -------
    Observation
        The refusal, plus the winning drain's closures and clean-end flag.
    """
    released = asyncio.Event()
    observation = Observation()
    handle = await _held_handle(child, released)
    async with handle:
        first = asyncio.ensure_future(handle.drain(stdout=_consumer_into(bytearray())))
        await asyncio.sleep(0.05)
        try:
            await asyncio.wait_for(handle.drain(), AWAIT_TIMEOUT_S)
        except StreamClaimedError as error:
            observation.refusal = error
        await _finish_held(handle, observation, first, released)
    return observation


async def closed_then_drained(child: Child) -> Observation:
    """Close stdout before draining both streams.

    Parameters
    ----------
    child : Child
        The child the story runs.

    Returns
    -------
    Observation
        The recorded stderr, both closures, and the settled result.
    """
    released = asyncio.Event()
    err = bytearray()
    observation = Observation()
    handle = await _held_handle(child, released)
    try:
        await handle.stdout.aclose()
        released.set()
        closures = await asyncio.wait_for(
            handle.drain(stderr=_consumer_into(err)),
            AWAIT_TIMEOUT_S,
        )
        observation.result = await asyncio.wait_for(
            handle.wait(timeout=AWAIT_TIMEOUT_S),
            AWAIT_TIMEOUT_S,
        )
        _record_closures(observation, closures)
    finally:
        released.set()
        await handle.terminate()
    observation.err = bytes(err)
    return observation
