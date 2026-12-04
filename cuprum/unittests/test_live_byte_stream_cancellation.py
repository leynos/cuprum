"""Cancellation, teardown, and producer failure on a live byte handle."""

from __future__ import annotations

import asyncio
import os
import typing as typ

import pytest

from cuprum import (
    ExecutionContext,
    StdinSourceError,
    StdinStream,
    StreamClosure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


from cuprum.unittests._live_byte_stream_support import (
    _FD_DIRECTORY,
    _PYTHON,
    _mark_teardown_started,
    _open_fd_count,
    _wait_for_marker,
)


@pytest.mark.timeout(20)
def test_a_cancelled_waiter_leaves_the_settlement_running() -> None:
    """Cancelling one waiter does not cancel the handle's settlement."""

    async def scenario() -> None:
        """Cancel a waiter, then stop the child through the handle."""
        handle = await _PYTHON("-c", "import time; time.sleep(30)").start_bytes()
        waiter = asyncio.create_task(handle.wait())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        result = await handle.kill()
        if os.name == "posix":
            assert result.exit_code == -9, f"the child ended as {result.exit_code}"
        else:
            assert result.exit_code != 0, (
                f"a killed child must not report success, got {result.exit_code}"
            )
        assert handle.result is not None, "the settlement must still be recorded"
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        assert pending == [], f"owned tasks were left pending: {pending!r}"

    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_repeated_cancellation_during_teardown_still_settles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the owning context again during teardown still settles once."""
    counting = _FD_DIRECTORY.is_dir()

    async def scenario() -> None:
        """Cancel the owning context again while its teardown is running."""
        marker = tmp_path / "ready"
        code = (
            "import pathlib, signal, sys, time\n"
            "try:\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "except (AttributeError, ValueError):\n"
            "    pass\n"
            "pathlib.Path(sys.argv[1]).write_text('ready')\n"
            "time.sleep(30)\n"
        )
        before = _open_fd_count() if counting else None
        handle = await _PYTHON("-c", code, str(marker)).start_bytes(
            context=ExecutionContext(cancel_grace=0.5),
        )
        await asyncio.wait_for(
            asyncio.to_thread(_wait_for_marker, marker),
            timeout=10.0,
        )

        async def hold() -> None:
            """Own the handle until cancellation tears the block down."""
            async with handle:
                await asyncio.sleep(30)

        started = _mark_teardown_started(monkeypatch)
        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.05)
        holder.cancel()
        # Wait for teardown's own first step rather than a fixed offset: the
        # repeats below therefore land while teardown is running, on every
        # platform.
        await asyncio.wait_for(started.wait(), timeout=10.0)
        assert not holder.done(), "teardown must still be running"
        for _ in range(2):
            holder.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(holder, timeout=10.0)
        assert handle.result is not None, "the settlement must still be recorded"
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        assert pending == [], f"owned tasks were left pending: {pending!r}"
        if counting:
            assert _open_fd_count() == before, "the cancellation leaked a descriptor"

    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_cancellation_with_blocked_stdin_finalizes_the_producer() -> None:
    """Cancelling a wait while the producer is blocked still finalizes it."""

    async def scenario() -> None:
        """Block a producer, cancel the waiter, then stop the child."""
        finalized = asyncio.Event()
        pulled = asyncio.Event()
        resumed = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Offer more than the pipe can take, so the writer blocks in drain."""
            await asyncio.sleep(0)
            pulled.set()
            try:
                yield b"x" * (4 * 1024 * 1024)
                resumed.set()
                yield b"y"
            finally:
                finalized.set()

        handle = await _PYTHON("-c", "import time; time.sleep(30)").start_bytes(
            stdin=StdinStream(produce()),
            context=ExecutionContext(cancel_grace=0.2),
        )
        waiter = asyncio.create_task(handle.wait())
        await asyncio.wait_for(pulled.wait(), timeout=10.0)
        await asyncio.sleep(0.2)
        assert not resumed.is_set(), (
            "the writer must still be blocked in the oversized chunk's write"
        )
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        result = await handle.terminate(grace=0.2)
        await asyncio.wait_for(finalized.wait(), timeout=5.0)
        if os.name == "posix":
            assert result.exit_code in {-15, -9}, (
                f"the child ended as {result.exit_code}"
            )
        else:
            assert result.exit_code != 0, (
                f"a terminated child must not report success, got {result.exit_code}"
            )

    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_a_failing_stdin_producer_keeps_its_error_and_truncates_readers() -> None:
    """A producer failure stays a ``StdinSourceError`` and fails no reader."""

    async def scenario() -> None:
        """Fail the producer after one chunk and inspect the settlement."""

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Yield one chunk, then fail the producer contract."""
            yield b"first"
            await asyncio.sleep(0)
            message = "producer failed"
            raise RuntimeError(message)

        handle = await _PYTHON("-c", "import time; time.sleep(30)").start_bytes(
            stdin=StdinStream(produce()),
            context=ExecutionContext(cancel_grace=0.2),
        )
        with pytest.raises(StdinSourceError) as raised:
            await handle.wait()
        cause = raised.value.__cause__
        assert isinstance(cause, RuntimeError), (
            f"the producer's error must be chained, got {cause!r}"
        )
        assert str(cause) == "producer failed", (
            f"the chained cause must be the producer's, got {cause!r}"
        )
        for reader in (handle.stdout, handle.stderr):
            assert reader.closure in {
                StreamClosure.EOF,
                StreamClosure.TRUNCATED_BY_SETTLEMENT,
            }, f"a producer failure must not fail a reader, got {reader.closure!r}"

    asyncio.run(scenario())


@pytest.mark.skipif(
    not _FD_DIRECTORY.is_dir(),
    reason="counting open descriptors requires procfs",
)
@pytest.mark.timeout(20)
def test_cancellation_with_blocked_output_reaps_the_child() -> None:
    """Cancelling the owning context while a live put is blocked still settles.

    Nothing reads the queue and no wait starts a settlement, so the drain is
    genuinely parked on a full queue when the cancellation arrives. Teardown
    itself has to release it.
    """

    async def scenario() -> None:
        """Fill a small queue, cancel the holder, and assert cleanup."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 131072)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(30)\n"
        )
        before = _open_fd_count()
        handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=1024)

        async def hold() -> None:
            """Own the handle without consuming, until cancellation teardown."""
            async with handle:
                await asyncio.sleep(30)

        holder = asyncio.create_task(hold())
        deadline = asyncio.get_running_loop().time() + 10.0
        while not handle.stdout.capacity_waiting:
            assert asyncio.get_running_loop().time() < deadline, (
                "the drain must park on the full live queue"
            )
            await asyncio.sleep(0.01)
        assert handle.result is None, "nothing must settle before the cancellation"
        assert not handle.stdout.at_eof, "the reader must still be live"
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        assert handle.result is not None, "teardown must settle the handle"
        if os.name == "posix":
            assert handle.result.exit_code in {-15, -9}, (
                f"the child ended as {handle.result.exit_code}"
            )
        else:
            assert handle.result.exit_code != 0, (
                "a terminated child must not report success, got "
                f"{handle.result.exit_code}"
            )
        assert handle.stdout.closure in {
            StreamClosure.EOF,
            StreamClosure.TRUNCATED_BY_SETTLEMENT,
        }, f"the reader ended as {handle.stdout.closure!r}"
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        assert pending == [], f"owned tasks were left pending: {pending!r}"
        assert _open_fd_count() == before, "the cancellation leaked a descriptor"

    asyncio.run(scenario())
