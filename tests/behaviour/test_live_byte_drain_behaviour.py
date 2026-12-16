"""Behavioural scenarios for the concurrent live-byte drain helper.

Each scenario runs its whole story inside one ``asyncio.run`` because a handle
binds asyncio primitives to the loop that spawned it. A ``Given`` step supplies
the child; each ``When`` step chooses the drain shape, so the same child can be
read two ways without the steps guessing which scenario they are inside. The
assertions are about bytes, closures, and settlement state; none depends on a
read size or a sleep for correctness.

The payload is larger than the whole unread slack — the live queue, asyncio's
transport buffer, and the operating system's pipe — so a child that fills
stderr first provably cannot progress until stderr is being read. The
supervised sequential control in ``cuprum/unittests/test_live_byte_drain_scenarios.py``
proves that fact on the host the suite runs on.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import sys
import typing as typ

from pytest_bdd import given, scenario, then, when

from cuprum import (
    ExecutionContext,
    Program,
    ProgramCatalogue,
    StdinStream,
    StreamClaimedError,
    StreamClosure,
    sh,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk, BytesCommandResult, RunningBytesCommand

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="drain-bdd")
_PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)

_PAYLOAD = 8 * 1024 * 1024
_BOUND = 1024
_AWAIT_TIMEOUT_S = 30.0

_STDERR_FIRST = (
    "import sys\n"
    f"sys.stderr.write('e' * {_PAYLOAD})\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)

_HELD = (
    "import sys\n"
    "sys.stdout.buffer.write(b'o')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'e')\n"
    "sys.stderr.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
)

_BOTH_SHORT = (
    "import sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
)


@dc.dataclass(frozen=True, slots=True)
class _Child:
    """The child one scenario runs, and whether it waits on its stdin."""

    code: str
    held: bool = False


@dc.dataclass(slots=True)
class _Observation:
    """What one drain story observed, in the order the steps assert it."""

    out: bytes = b""
    err: bytes = b""
    stdout_closure: StreamClosure | None = None
    stderr_closure: StreamClosure | None = None
    result: BytesCommandResult | None = None
    settled_at_drain: bool = False
    drain_was_pending: bool = False
    refusal: BaseException | None = None
    first_clean: bool = False


def _consumer_into(sink: bytearray) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that records each chunk's payload into *sink*."""

    async def consumer(chunk: ByteChunk) -> None:
        """Record one chunk, yielding so the sibling task can progress."""
        await asyncio.sleep(0)
        sink.extend(chunk.data)

    return consumer


def _stdin_source(released: asyncio.Event) -> StdinStream:
    """Build a producer that closes the child's stdin once *released* is set."""

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Hold the child's stdin open until the story releases it."""
        await released.wait()
        for _ in ():
            yield b""

    return StdinStream(produce())


async def _settle(handle: RunningBytesCommand, observation: _Observation) -> None:
    """Record the byte result on *observation*, letting the block settle."""
    observation.result = await handle.wait(timeout=_AWAIT_TIMEOUT_S)


async def _drain_both(child: _Child) -> _Observation:
    """Drain both streams with one consumer each, then settle."""
    out = bytearray()
    err = bytearray()
    observation = _Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(max_buffered_bytes=_BOUND)
    async with handle:
        closures = await asyncio.wait_for(
            handle.drain(stdout=_consumer_into(out), stderr=_consumer_into(err)),
            _AWAIT_TIMEOUT_S,
        )
        await _settle(handle, observation)
    observation.out = bytes(out)
    observation.err = bytes(err)
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    return observation


async def _drain_stdout_only(child: _Child) -> _Observation:
    """Deliver stdout only, leaving stderr to be consumed and discarded."""
    out = bytearray()
    observation = _Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(max_buffered_bytes=_BOUND)
    async with handle:
        closures = await asyncio.wait_for(
            handle.drain(stdout=_consumer_into(out)),
            _AWAIT_TIMEOUT_S,
        )
        await _settle(handle, observation)
    observation.out = bytes(out)
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    return observation


async def _drain_held_while_observing(child: _Child) -> _Observation:
    """Start a drain on a held child, record its state, then release and finish."""
    released = asyncio.Event()
    observation = _Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(
        stdin=_stdin_source(released),
        context=ExecutionContext(cancel_grace=0.2),
    )
    try:
        running = asyncio.ensure_future(
            handle.drain(stdout=_consumer_into(bytearray()))
        )
        await asyncio.sleep(0.05)
        observation.settled_at_drain = handle.result is not None
        observation.drain_was_pending = not running.done()
        released.set()
        closures = await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
        await asyncio.wait_for(handle.wait(timeout=_AWAIT_TIMEOUT_S), _AWAIT_TIMEOUT_S)
    finally:
        released.set()
        await handle.terminate()
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    observation.first_clean = closures.both_ended_cleanly()
    return observation


async def _competing_drains(child: _Child) -> _Observation:
    """Start a drain, then attempt a second while the first owns the readers."""
    released = asyncio.Event()
    observation = _Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(
        stdin=_stdin_source(released),
        context=ExecutionContext(cancel_grace=0.2),
    )
    try:
        first = asyncio.ensure_future(handle.drain(stdout=_consumer_into(bytearray())))
        await asyncio.sleep(0.05)
        try:
            await handle.drain()
        except StreamClaimedError as error:
            observation.refusal = error
        released.set()
        closures = await asyncio.wait_for(first, _AWAIT_TIMEOUT_S)
        await asyncio.wait_for(handle.wait(timeout=_AWAIT_TIMEOUT_S), _AWAIT_TIMEOUT_S)
    finally:
        released.set()
        await handle.terminate()
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    observation.first_clean = closures.both_ended_cleanly()
    return observation


async def _closed_then_drained(child: _Child) -> _Observation:
    """Close stdout before draining both streams."""
    err = bytearray()
    observation = _Observation()
    async with await _PYTHON("-c", child.code).start_bytes() as handle:
        await handle.stdout.aclose()
        closures = await asyncio.wait_for(
            handle.drain(stderr=_consumer_into(err)),
            _AWAIT_TIMEOUT_S,
        )
        await _settle(handle, observation)
    observation.err = bytes(err)
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    return observation


@given(
    "a child that fills stderr before it writes stdout",
    target_fixture="child",
)
def given_stderr_first() -> _Child:
    """Return the child that fills stderr first."""
    return _Child(_STDERR_FIRST)


@given(
    "a child that writes one byte and then waits to be stopped",
    target_fixture="child",
)
def given_held() -> _Child:
    """Return the child that stays live on its own stdin."""
    return _Child(_HELD, held=True)


@given(
    "a child that writes to stdout and stderr and exits",
    target_fixture="child",
)
def given_both_short() -> _Child:
    """Return the child that writes both streams and exits at once."""
    return _Child(_BOTH_SHORT)


@when(
    "the caller drains both streams with one consumer each",
    target_fixture="observation",
)
def when_drain_both(child: _Child) -> _Observation:
    """Drain both streams with one consumer each."""
    return asyncio.run(_drain_both(child))


@when(
    "the caller drains stdout with a consumer and omits stderr",
    target_fixture="observation",
)
def when_drain_stdout_only(child: _Child) -> _Observation:
    """Drain stdout with a consumer and omit stderr."""
    return asyncio.run(_drain_stdout_only(child))


@when("the caller drains both streams", target_fixture="observation")
def when_drain_held(child: _Child) -> _Observation:
    """Drain a held child's streams, recording the state while it runs."""
    return asyncio.run(_drain_held_while_observing(child))


@when(
    "the caller starts a drain and then attempts another",
    target_fixture="observation",
)
def when_competing_drains(child: _Child) -> _Observation:
    """Race a second drain against the first."""
    return asyncio.run(_competing_drains(child))


@when(
    "the caller closes stdout and then drains both streams",
    target_fixture="observation",
)
def when_closed_then_drained(child: _Child) -> _Observation:
    """Close stdout, then drain both streams."""
    return asyncio.run(_closed_then_drained(child))


@then("both streams report EOF")
def then_both_report_eof(observation: _Observation) -> None:
    """Assert both streams reached their own clean end."""
    assert observation.stdout_closure is StreamClosure.EOF, (
        f"stdout ended as {observation.stdout_closure!r}"
    )
    assert observation.stderr_closure is StreamClosure.EOF, (
        f"stderr ended as {observation.stderr_closure!r}"
    )


@then("each consumer received exactly its stream's bytes")
def then_bytes_match(observation: _Observation) -> None:
    """Assert each consumer received exactly what its stream carried."""
    assert observation.out == b"done", f"stdout consumer received {observation.out!r}"
    assert len(observation.err) == _PAYLOAD, (
        f"stderr consumer received {len(observation.err)} bytes"
    )


@then("the settled byte result still carries both streams")
def then_capture_matches(observation: _Observation) -> None:
    """Assert the capture is independent of the live consumers."""
    assert observation.result is not None, "the run must have settled"
    assert observation.result.stdout == b"done", "capture lost the stdout bytes"
    captured_err = observation.result.stderr
    assert captured_err is not None, "capture has no stderr payload"
    assert len(captured_err) == _PAYLOAD, (
        f"capture kept {len(captured_err)} of {_PAYLOAD} stderr bytes"
    )


@then("the stderr consumer received nothing")
def then_omitted_consumer_is_empty(observation: _Observation) -> None:
    """Assert an omitted consumer receives no chunk at all."""
    assert observation.err == b"", (
        f"an omitted consumer must receive nothing, got {len(observation.err)} bytes"
    )


@then("the stdout consumer received the child's four bytes")
def then_stdout_consumer_received_four(observation: _Observation) -> None:
    """Assert the delivered stdout is the child's own four bytes."""
    assert observation.out == b"done", f"stdout consumer received {observation.out!r}"


@then("the run has not settled")
def then_not_settled(observation: _Observation) -> None:
    """Assert a drain does not settle the run."""
    assert not observation.settled_at_drain, "a drain must not settle the run"


@then("the child is still running")
def then_child_running(observation: _Observation) -> None:
    """Assert the drain was still in flight while the child was live."""
    assert observation.drain_was_pending, (
        "the drain must still have been running when the child was observed live"
    )
    assert observation.first_clean, (
        "the child must have ended only after the test released its stdin"
    )


@then("the second drain raises StreamClaimedError")
def then_second_drain_is_refused(observation: _Observation) -> None:
    """Assert the competing drain is refused rather than silently sharing."""
    assert isinstance(observation.refusal, StreamClaimedError), (
        f"expected StreamClaimedError, got {observation.refusal!r}"
    )


@then("the first drain still reaches a clean end")
def then_first_drain_finishes(observation: _Observation) -> None:
    """Assert the winning drain is unaffected by the refusal."""
    assert observation.first_clean, "the winning drain must reach a clean end"


@then("stdout reports READER_CLOSED")
def then_stdout_closed(observation: _Observation) -> None:
    """Assert a reader closed before the drain keeps that closure."""
    assert observation.stdout_closure is StreamClosure.READER_CLOSED, (
        f"stdout ended as {observation.stdout_closure!r}"
    )


@then("stderr reports EOF")
def then_stderr_eof(observation: _Observation) -> None:
    """Assert the still-live stream drains to its own clean end."""
    assert observation.stderr_closure is StreamClosure.EOF, (
        f"stderr ended as {observation.stderr_closure!r}"
    )
    assert observation.err == b"err", f"stderr received {observation.err!r}"


@scenario(
    "../features/live_byte_drain.feature",
    "The safe default drains both streams to their ends",
)
def test_safe_default_drains_both() -> None:
    """Declare and gate the two-consumer scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "A one-consumer drain still services the unwanted stream",
)
def test_one_consumer_drain() -> None:
    """Declare and gate the single-consumer scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "Draining leaves the child running",
)
def test_draining_leaves_the_child_running() -> None:
    """Declare and gate the no-settlement scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "A second drain is refused while one owns the readers",
)
def test_second_drain_is_refused() -> None:
    """Declare and gate the competing-drain scenario."""


@scenario(
    "../features/live_byte_drain.feature",
    "Draining reports a stream that was already closed",
)
def test_draining_reports_a_closed_stream() -> None:
    """Declare and gate the closed-stream scenario."""
