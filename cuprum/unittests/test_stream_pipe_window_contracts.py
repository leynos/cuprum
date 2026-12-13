"""Post-exit pipe-window contracts for the supervised drain.

The drain's EOF window exists for a pipe a survivor still holds. A line
callback that begins inside that window is real work the caller asked for, so
the drain must wake on the callback's start and judge it against the run's own
remaining deadline rather than the shorter pipe allowance.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._line_callbacks import _LineActivity
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
    _CollectionExpiredError,
)
from cuprum._subprocess_stream_post_exit import _WriterCompletion
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


def test_a_callback_starting_in_the_pipe_window_returns_to_the_deadline() -> None:
    """A callback that starts in the EOF window is judged at the run deadline.

    The consumer never finishes, so the only thing that can end the drain early
    is the callback's start. With the start notification the work window ends
    the wait; without it the drain would run out the longer pipe allowance.
    """

    async def run_case() -> tuple[bool, bool]:
        """Start a callback in the pipe window and observe the drain's bound."""
        loop = asyncio.get_running_loop()
        activity = _LineActivity()
        consuming = asyncio.Event()

        async def consume() -> _DrainPair:
            """Stay pending, as a reader waiting for a held-open pipe does."""
            consuming.set()
            await asyncio.sleep(30.0)
            return typ.cast("_DrainPair", None)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(
                    timeout=0.5,
                    started_at=loop.time(),
                    on_line=object(),
                    line_activity=activity,
                    observation=types.SimpleNamespace(
                        monotonic_clock=loop.time,
                    ),
                ),
            ),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        drain = asyncio.ensure_future(
            _await_consumers_bounded(
                ctx,
                consume,
                _WriterCompletion(finished_at=0.0),
                unproven=True,
            )
        )
        await consuming.wait()
        # The drain is now in its pipe window with no work outstanding.
        await asyncio.sleep(0.05)
        activity.begin()
        try:
            # The work window ends well before the pipe allowance, so a drain
            # that never woke would still be waiting here.
            done, _ = await asyncio.wait({drain}, timeout=1.6)
            if not done:
                return False, False
            with pytest.raises(_CollectionExpiredError) as excinfo:
                drain.result()
            return True, excinfo.value.preserve
        finally:
            activity.in_flight = 0
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)

    finished, preserve = asyncio.run(run_case())

    assert finished, "the drain must wake when a callback starts in its pipe window"
    assert preserve is False, (
        "a callback that overran the run deadline must not preserve the result"
    )
