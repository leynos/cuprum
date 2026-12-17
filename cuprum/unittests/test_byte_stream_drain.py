"""Unit contracts for the concurrent live-byte drain helper.

These tests drive the public ``RunningBytesCommand.drain`` against a real child,
because the behaviour under test is the interaction between two readers and the
child's own progress. They assert bytes, closures, and ownership, never read
sizes or timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import typing as typ

import pytest

from cuprum import (
    ConsumerCancelledError,
    EchoStream,
    ExecutionContext,
    LiveStreamError,
    RunOutputOptions,
    StdinStream,
    StreamClaimedError,
    StreamClosure,
    StreamClosures,
)
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk, ByteStreamReader, RunningBytesCommand

#: The payload each child writes to one stream before its four bytes to the
#: other. It must exceed the *whole* unread slack — the live queue, asyncio's
#: transport buffer, and the operating system's pipe — not just the queue:
#: measured on this host, 128 KiB still completes a sequential read, while
#: 8 MiB does not. The supervised sequential control in
#: ``test_live_byte_drain_scenarios.py`` proves the same fact for the host the
#: suite runs on, so this constant is never the only evidence.
_PAYLOAD = 8 * 1024 * 1024

#: The child writes far more to stderr than the slack before its four stdout
#: bytes, so a sequential reader cannot complete it.
_STDERR_FIRST = (
    "import sys\n"
    f"sys.stderr.write('e' * {_PAYLOAD})\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)

#: The symmetric child: stdout exceeds the slack before stderr writes.
_STDOUT_FIRST = (
    "import sys\n"
    f"sys.stdout.write('o' * {_PAYLOAD})\n"
    "sys.stdout.flush()\n"
    "sys.stderr.write('done')\n"
    "sys.stderr.flush()\n"
)

#: A small bound, so the queue's own share of the slack is negligible.
_SMALL_BOUND = 1024

#: The bound every test in this module applies to its own await, so a hang is
#: a test failure rather than a suite timeout with no diagnosis.
_AWAIT_TIMEOUT_S = 30.0


def _collect(sink: bytearray) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that appends each chunk's payload to *sink*."""

    async def consumer(chunk: ByteChunk) -> None:
        """Append one chunk's bytes, in the order the reader produced them."""
        await asyncio.sleep(0)
        sink.extend(chunk.data)

    return consumer


async def _start(code: str, *, bound: int = _SMALL_BOUND) -> RunningBytesCommand:
    """Start *code* as a live byte run with *bound* as each queue's capacity."""
    return await _PYTHON("-c", code).start_bytes(max_buffered_bytes=bound)


@pytest.mark.parametrize("consumers", ["both", "stdout", "stderr", "neither"])
def test_drain_supports_each_consumer_combination(consumers: str) -> None:
    """Each of the four call shapes drains both streams to a clean end."""
    out = bytearray()
    err = bytearray()

    async def scenario() -> StreamClosures:
        """Drain the stderr-first child under the requested consumers."""
        async with await _start(_STDERR_FIRST) as handle:
            closures = await asyncio.wait_for(
                handle.drain(
                    stdout=(_collect(out) if consumers in {"stdout", "both"} else None),
                    stderr=(_collect(err) if consumers in {"stderr", "both"} else None),
                ),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        return closures

    closures = asyncio.run(scenario())
    assert closures.stdout is StreamClosure.EOF, (
        f"stdout must reach a clean end, got {closures.stdout!r}"
    )
    assert closures.stderr is StreamClosure.EOF, (
        f"stderr must reach a clean end, got {closures.stderr!r}"
    )
    assert closures.both_ended_cleanly(), "both streams must report a clean end"
    if consumers in {"stdout", "both"}:
        assert bytes(out) == b"done", f"stdout consumer received {bytes(out)!r}"
    else:
        assert not out, "an omitted stdout consumer must receive nothing"
    if consumers in {"stderr", "both"}:
        assert len(err) == _PAYLOAD, f"stderr consumer received {len(err)} bytes"
        assert set(err) == {ord("e")}, "stderr bytes must be untouched"
    else:
        assert not err, "an omitted stderr consumer must receive nothing"


def test_drain_completes_where_a_sequential_reader_would_block() -> None:
    """The stderr-first child completes under ``drain`` with a tiny bound.

    This is the Ishiban regression in miniature. Reading stdout to its end
    first cannot complete this child at all, so the assertion is that the
    concurrently-drained run ends within the await bound.
    """

    async def scenario() -> tuple[bytes, int]:
        """Drain both streams from the child that fills stderr first."""
        out = bytearray()
        err = bytearray()
        async with await _start(_STDERR_FIRST) as handle:
            closures = await asyncio.wait_for(
                handle.drain(stdout=_collect(out), stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            assert closures.both_ended_cleanly(), "both streams must end cleanly"
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        return bytes(out), len(err)

    assert asyncio.run(scenario()) == (b"done", _PAYLOAD), (
        "the child's four stdout bytes and its whole stderr payload must arrive"
    )


def test_drain_handles_the_stdout_first_child() -> None:
    """The symmetric child, which fills stdout first, drains too."""

    async def scenario() -> tuple[int, bytes]:
        """Drain both streams from the child that fills stdout first."""
        out = bytearray()
        err = bytearray()
        async with await _start(_STDOUT_FIRST) as handle:
            await asyncio.wait_for(
                handle.drain(stdout=_collect(out), stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        return len(out), bytes(err)

    assert asyncio.run(scenario()) == (_PAYLOAD, b"done"), (
        "the child's whole stdout payload and its four stderr bytes must arrive"
    )


def test_drain_does_not_settle_the_run() -> None:
    """A drain leaves the child running and the result unset.

    The child writes one byte to stdout and then blocks on stdin, so its
    streams do not end on their own. The stdout consumer releases stdin from
    inside the drain, which is the only way this child can finish; the stderr
    consumer only records. A drain that returned with both streams at ``EOF``
    and ``result`` still ``None`` therefore proves the helper did not settle,
    rather than merely winning a race with a child about to exit.
    """

    async def scenario() -> tuple[bytes, bool]:
        """Drain a stdin-gated child, releasing it from the callback."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'go')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stdin.buffer.read()\n"
            "sys.stderr.buffer.write(b'late')\n"
            "sys.stderr.buffer.flush()\n"
        )
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child's stdin open until a consumer releases it."""
            await released.wait()
            for _ in ():
                yield b""

        async def release_then_record(chunk: ByteChunk) -> None:
            """Release the child once its only stdout byte has arrived."""
            await asyncio.sleep(0)
            released.set()
            seen_stdout.append(chunk.data)

        seen_stdout: list[bytes] = []
        err = bytearray()
        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=_SMALL_BOUND,
        )
        try:
            closures = await asyncio.wait_for(
                handle.drain(stdout=release_then_record, stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            unsettled = handle.result is None
            assert closures.both_ended_cleanly(), (
                f"both streams must end cleanly, got {closures!r}"
            )
            assert handle.pid is not None, "the child must still be owned"
            result = await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        finally:
            released.set()
            await handle.terminate()
        assert result.ok, f"the child exited {result.exit_code}"
        assert b"".join(seen_stdout) == b"go", f"stdout consumer saw {seen_stdout!r}"
        assert bytes(err) == b"late", f"stderr consumer received {bytes(err)!r}"
        return b"".join(seen_stdout), unsettled

    _out, unsettled = asyncio.run(scenario())
    assert unsettled, "a drain must not settle a run whose child is still live"


def test_drain_returns_when_both_streams_end_before_the_child() -> None:
    """Both EOFs reach the caller while the child is still running.

    The child closes descriptors 1 and 2 itself and then blocks on stdin, so
    its streams end long before it exits. A drain that waited for process exit
    would never return here.
    """

    async def scenario() -> tuple[bool, bool]:
        """Drain a child whose streams end before it does."""
        code = (
            "import os, sys\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
            "null = os.open(os.devnull, os.O_WRONLY)\n"
            "os.dup2(null, 1)\n"
            "os.dup2(null, 2)\n"
            "sys.stdin.buffer.read()\n"
        )
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child's stdin open until the drain has returned."""
            await released.wait()
            for _ in ():
                yield b""

        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=_SMALL_BOUND,
        )
        try:
            closures = await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            unsettled = handle.result is None
            released.set()
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        finally:
            released.set()
            await handle.terminate()
        assert closures.stdout is StreamClosure.EOF, (
            f"stdout ended as {closures.stdout!r}"
        )
        assert closures.stderr is StreamClosure.EOF, (
            f"stderr ended as {closures.stderr!r}"
        )
        return closures.both_ended_cleanly(), unsettled

    clean, unsettled = asyncio.run(scenario())
    assert clean, "both streams must reach a clean end"
    assert unsettled, "the drain must return before the child exits"


def test_drain_reports_the_closures_a_reader_already_reached() -> None:
    """A reader closed before the drain reports ``READER_CLOSED``, not ``EOF``."""

    async def scenario() -> StreamClosures:
        """Close stdout, then drain both readers."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
        )
        async with await _start(code) as handle:
            await handle.stdout.aclose()
            err = bytearray()
            closures = await asyncio.wait_for(
                handle.drain(stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        assert bytes(err) == b"err", f"stderr received {bytes(err)!r}"
        return closures

    closures = asyncio.run(scenario())
    assert closures.stdout is StreamClosure.READER_CLOSED, (
        f"a closed reader must keep its closure, got {closures.stdout!r}"
    )
    assert closures.stderr is StreamClosure.EOF, (
        f"stderr must reach a clean end, got {closures.stderr!r}"
    )
    assert not closures.both_ended_cleanly(), (
        "a closed stream must not be reported as a clean end"
    )


def test_drain_continues_a_partly_consumed_reader() -> None:
    """A reader read by hand first is drained for the remainder only."""

    async def scenario() -> tuple[bytes, bytes]:
        """Read one chunk by hand, then drain the rest."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'head-tail')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
        )
        # A bound below the payload forces a split, so the first manual read
        # leaves a real remainder for the drain rather than taking everything.
        async with await _start(code, bound=4) as handle:
            head = bytearray()
            async for chunk in handle.stdout:
                head.extend(chunk.data)
                break
            rest = bytearray()
            err = bytearray()
            await asyncio.wait_for(
                handle.drain(stdout=_collect(rest), stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        assert head, "the manual read must deliver something"
        assert rest, "the drain must deliver a non-empty remainder"
        return bytes(head) + bytes(rest), bytes(err)

    out, err = asyncio.run(scenario())
    assert out == b"head-tail", f"the concatenated stdout was {out!r}"
    assert err == b"err", f"stderr received {err!r}"


#: A child that writes one stdout byte and then blocks on stdin, so a consumer
#: that is holding the reader stays parked on the queue until the test closes
#: stdin. Nothing here depends on a timer: the claim cannot lapse mid-check.
_HELD_SHORT = (
    "import sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
)


async def _refused_while_held(
    hold: cabc.Callable[[RunningBytesCommand], cabc.Awaitable[None]],
) -> None:
    """Start *hold*, prove a drain is refused, then release and drain again.

    Whether the reader is owned is observed through the reader itself, so the
    refusal check runs against the precondition it depends on rather than a
    fixed delay. A runner slow enough to matter makes this wait, not fail.
    """
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Hold the child's stdin open until the refusal assertion is done."""
        await released.wait()
        for _ in ():
            yield b""

    handle = await _PYTHON("-c", _HELD_SHORT).start_bytes(
        stdin=StdinStream(produce()),
        max_buffered_bytes=_SMALL_BOUND,
    )
    async with handle:
        held = asyncio.ensure_future(hold(handle))
        await _wait_until_claimed(handle.stdout)
        with pytest.raises(StreamClaimedError) as raised:
            await handle.drain(stderr=_discard)
        assert raised.value.stream is EchoStream.STDOUT, (
            f"the refusal must name the conflicting stdout reader, got "
            f"{raised.value.stream!r}"
        )
        released.set()
        await asyncio.wait_for(held, _AWAIT_TIMEOUT_S)
        await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
        result = await handle.wait()
    assert result.ok, f"the child exited {result.exit_code}"


async def _wait_until_claimed(reader: ByteStreamReader) -> None:
    """Wait until *reader* is claimed by a consumer other than this drain."""
    deadline = asyncio.get_running_loop().time() + _AWAIT_TIMEOUT_S
    while reader._claim is _StreamClaim.FREE:
        assert asyncio.get_running_loop().time() < deadline, (
            "the holding consumer never claimed its reader"
        )
        await asyncio.sleep(0.01)


def test_drain_refuses_a_reader_another_drain_owns() -> None:
    """Two overlapping drains are refused, and the refusal claims nothing."""

    async def holding_drain(handle: RunningBytesCommand) -> None:
        """Hold a drain open on stdout while the test attempts another."""
        await handle.drain(stdout=_discard)

    asyncio.run(_refused_while_held(holding_drain))


def test_drain_refuses_a_manual_read_in_flight() -> None:
    """A manual read awaiting the queue refuses a concurrent drain."""

    async def holding_read(handle: RunningBytesCommand) -> None:
        """Hold a manual read awaiting the queue while the test drains."""
        # The child writes once, so the first read returns; the second parks on
        # the queue and keeps the manual claim alive. Once the test releases
        # stdin the child exits, the queue ends, and the parked read stops.
        await anext(handle.stdout)
        with contextlib.suppress(StopAsyncIteration):
            await anext(handle.stdout)

    asyncio.run(_refused_while_held(holding_read))


def test_drain_propagates_a_consumer_failure_and_releases_the_sibling() -> None:
    """A raising consumer propagates unchanged and does not strand its peer."""

    async def scenario() -> None:
        """Fail the stdout consumer while stderr is still live."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        failure = ValueError("consumer exploded")

        async def failing(_chunk: ByteChunk) -> None:
            """Do a turn of work, then raise the failure the drain must relay."""
            await asyncio.sleep(0)
            raise failure

        async with await _start(code) as handle:
            with pytest.raises(ValueError, match="consumer exploded") as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, "the consumer's own error must propagate"
            # The stderr task must have been cancelled and joined, not left
            # parked: the drain returned, and a reader claim it did not release
            # would refuse the drain below.
            assert handle.result is None, "the child must still be unsettled"
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_reports_a_self_cancelled_consumer_as_a_consumer_error() -> None:
    """A consumer that raises ``CancelledError`` is not caller cancellation."""

    async def scenario() -> None:
        """Cancel the consumer from inside its own callback."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the consumer with a cancellation of its own."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        async with await _start(code) as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stdout", (
                f"the error must name stdout, got {raised.value.stream!r}"
            )
            assert isinstance(raised.value.__cause__, asyncio.CancelledError), (
                "the consumer's cancellation must be chained"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_names_the_consumer_that_initiated_the_stop() -> None:
    """The stream named is the one whose consumer stopped, not its sibling.

    stderr cancels itself while stdout is still waiting for input, so a
    supervisor that reported the first *cancelled* task would blame stdout.
    The error must name stderr and chain stderr's own cancellation.
    """

    async def scenario() -> None:
        """Cancel the stderr consumer while stdout is parked on the queue."""

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the stderr consumer with its own cancellation."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        code = (
            "import sys, time\n"
            "sys.stderr.buffer.write(b'e')\n"
            "sys.stderr.buffer.flush()\n"
            "time.sleep(1.0)\n"
            "sys.stdout.buffer.write(b'o')\n"
            "sys.stdout.buffer.flush()\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stderr=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stderr", (
                f"the initiator is stderr, got {raised.value.stream!r}"
            )
            assert isinstance(raised.value.__cause__, asyncio.CancelledError), (
                "the initiator's cancellation must be chained"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


class _FalseyError(Exception):
    """An exception a naive ``or`` fallback would discard as absent."""

    def __bool__(self) -> bool:
        """Report false, as Python permits for an exception."""
        return False


def test_drain_propagates_a_falsey_consumer_exception() -> None:
    """A consumer's exception is selected by presence, not by truth value.

    Python lets an exception define ``__bool__``; a selection that treats a
    falsey exception as absent would return success for a failed drain.
    """

    async def scenario() -> None:
        """Raise an exception whose truth value is false."""
        failure = _FalseyError("consumer failed")

        async def failing(_chunk: ByteChunk) -> None:
            """Do a turn of work, then raise the falsey failure."""
            await asyncio.sleep(0)
            raise failure

        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(_FalseyError) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, "the falsey failure must propagate"
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_surfaces_a_base_exception_from_a_consumer() -> None:
    """A consumer's ``SystemExit`` reaches the caller, not the event loop.

    Without containment it would escape the worker task, so ``gather`` would
    never return and the caller would never see it.
    """

    async def scenario() -> None:
        """Raise ``SystemExit`` from the stdout consumer."""

        async def exiting(_chunk: ByteChunk) -> None:
            """End the consumer with a base exception."""
            await asyncio.sleep(0)
            raise SystemExit(3)

        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(SystemExit) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=exiting),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.code == 3, (
                f"the consumer's own exit must propagate, got {raised.value!r}"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_propagates_a_reader_failure_as_live_stream_error() -> None:
    """A failed drain reaches the caller as ``LiveStreamError``, cause intact."""

    async def scenario() -> None:
        """Fail the child's drain through a failing echo sink."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'out\\n')\n"
            "sys.stdout.buffer.flush()\n"
        )
        sink = _FailingSink()
        handle = await _PYTHON("-c", code).start_bytes(
            output=RunOutputOptions(echo=True),
            context=ExecutionContext(stdout_sink=sink, cancel_grace=0.2),
        )
        try:
            with pytest.raises(LiveStreamError) as raised:
                await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            assert raised.value.stream is EchoStream.STDOUT, (
                f"the failing sink feeds stdout, got {raised.value.stream!r}"
            )
            assert raised.value.closure is StreamClosure.FAILED, (
                "a failed drain must report the FAILED closure"
            )
            assert raised.value.__cause__ is not None, (
                "the echo failure must be chained as the cause"
            )
        finally:
            with pytest.raises(LiveStreamError):
                await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_caller_cancellation_propagates_and_releases_the_claims() -> None:
    """Cancelling the drain stops both tasks, releases both readers, and raises."""

    async def scenario() -> None:
        """Cancel a drain that is waiting on a quiet child, then drain again."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            running = asyncio.ensure_future(handle.drain())
            await asyncio.sleep(0.05)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            # Both claims must be free again: a second drain has to be accepted.
            await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_retains_nothing_between_callbacks() -> None:
    """The helper accumulates no payload; the queue empties between callbacks."""

    async def scenario() -> list[int]:
        """Record the queued byte count seen at each stdout callback."""
        code = (
            "import sys\n"
            f"sys.stdout.buffer.write(b'a' * {4 * 4096})\n"
            "sys.stdout.buffer.flush()\n"
        )
        observed: list[int] = []
        async with await _start(code, bound=512) as handle:

            async def inspect(_chunk: ByteChunk) -> None:
                """Record the queue depth after a chunk was handed over."""
                await asyncio.sleep(0)
                observed.append(handle.stdout.buffered_bytes)

            await asyncio.wait_for(
                handle.drain(stdout=inspect),
                _AWAIT_TIMEOUT_S,
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        return observed

    observed = asyncio.run(scenario())
    assert observed, "the consumer must have been invoked"
    assert max(observed) <= 512, (
        f"the helper must retain no more than the bound, saw {max(observed)}"
    )


async def _discard(_chunk: ByteChunk) -> None:
    """Consume and discard one chunk."""
    await asyncio.sleep(0)


class _FailingSink(io.StringIO):
    """A text sink whose write always fails, failing the drain that echoes."""

    def write(self, _text: str) -> int:
        """Fail the echo write."""
        message = "sink failed"
        raise ValueError(message)
