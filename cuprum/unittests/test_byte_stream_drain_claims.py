"""Claim-release contracts on failed manual reads and partial worker startup.

A drain must be able to start after a manual read has failed, and a failure to
schedule the second worker must not leave the first running with the readers
still claimed. Each case asserts the observable state that a missing cleanup
would leave stale.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

import pytest

from cuprum import ExecutionContext, LiveStreamError, RunOutputOptions
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    FailingSink as _FailingSink,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def test_a_failed_manual_read_releases_its_claim_for_drain() -> None:
    """A manual ``LiveStreamError`` does not leave the reader claimed."""

    async def scenario() -> None:
        """Fail a manual read, then prove a drain is accepted and frees both."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'fail\\n')\n"
            "sys.stdout.buffer.flush()\n"
        )
        handle = await _PYTHON("-c", code).start_bytes(
            output=RunOutputOptions(echo=True),
            context=ExecutionContext(stdout_sink=_FailingSink(), cancel_grace=0.2),
        )
        try:
            with pytest.raises(LiveStreamError):
                await asyncio.wait_for(anext(handle.stdout), _AWAIT_TIMEOUT_S)
            assert handle.stdout._claim is _StreamClaim.FREE, (
                "a failed manual read must release its claim in __anext__"
            )
            with pytest.raises(LiveStreamError):
                await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            assert handle.stdout._claim is _StreamClaim.FREE, (
                "the drain must release the failed reader's claim"
            )
            assert handle.stderr._claim is _StreamClaim.FREE, (
                "the drain must release the healthy sibling's claim"
            )
        finally:
            with pytest.raises(LiveStreamError):
                await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_a_failing_task_factory_joins_the_started_worker() -> None:
    """A second-worker scheduling failure cancels, joins, and frees both readers."""

    async def scenario() -> None:
        """Inject a factory failure for the stderr worker registration."""
        handle = await _PYTHON(
            "-c",
            "import time\ntime.sleep(30)\n",
        ).start_bytes(context=ExecutionContext(cancel_grace=0.2))
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        created: list[asyncio.Task[None]] = []
        calls = 0

        def factory(
            loop: asyncio.AbstractEventLoop,
            coro: cabc.Coroutine[object, object, None],
        ) -> asyncio.Task[None]:
            """Reject the second worker after scheduling the first."""
            nonlocal calls
            calls += 1
            if calls == 2:
                message = "factory refused the second worker"
                raise RuntimeError(message)
            task = asyncio.Task(coro, loop=loop)
            created.append(task)
            return task

        async with handle:
            loop.set_task_factory(factory)
            try:
                with pytest.raises(RuntimeError, match="factory refused"):
                    await handle.drain()
                assert calls == 2, f"expected two factory calls, saw {calls}"
                assert len(created) == 1, (
                    f"expected one started worker, saw {len(created)}"
                )
                assert created[0].done(), (
                    "the first worker must be joined before the error"
                )
                assert created[0].cancelled(), (
                    "the joined first worker must be cancelled"
                )
                assert handle.stdout._claim is _StreamClaim.FREE, (
                    "the refused drain must release stdout's claim"
                )
                assert handle.stderr._claim is _StreamClaim.FREE, (
                    "the refused drain must release stderr's claim"
                )
            finally:
                loop.set_task_factory(original_factory)
                for task in created:
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
        assert handle.result is not None, "the context exit must settle the child"

    asyncio.run(scenario())
