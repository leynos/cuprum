"""Reconciliation cancellation and timer-disposal contracts.

These cases pin that a cancelled reconciliation finalizes its
settlement and consumers before the cancellation propagates, and that
timer disposal distinguishes a new request from an earlier handled
cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership

from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
)
from cuprum._subprocess_stream_settlement import (
    _dispose_timer,
    _reclaim_expired_settlement,
    _reconcile_bounded,
)
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import (
    _posix_only,
)


def test_a_cancelled_reconciliation_settles_its_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's cancellation must not leave reconciliation behind a shield."""

    async def run_case() -> tuple[bool, asyncio.Task[None]]:
        """Cancel the reconciliation while parked and await its consumer."""
        settled = False
        started = asyncio.Event()
        consumer = asyncio.ensure_future(asyncio.sleep(3600))

        async def reconcile(*_args: object) -> _DrainPair:
            """Park until cancelled, recording that the cancellation finished."""
            nonlocal settled
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled = True
            msg = "the parked reconciliation must be cancelled"
            raise AssertionError(msg)

        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(consumer, None), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None, supervises_descendants=True),
            ),
            tasks=tasks,
            pid=None,
        )
        reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
        await started.wait()
        reconciliation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        return settled, consumer

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._drain_context",
        lambda *_args, **_kwargs: None,
    )
    settled, consumer = asyncio.run(run_case())

    assert settled, "the settlement must be finalized before cancellation returns"
    assert consumer.cancelled(), "the run-owned consumer must be cancelled"


pytestmark = _posix_only


def test_a_twice_cancelled_reconciliation_waits_for_its_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation must not abandon the shielded settlement."""

    async def run_case() -> None:
        """Cancel twice while the shielded settlement is parked."""
        parked = asyncio.Event()
        released = asyncio.Event()
        finished = asyncio.Event()

        async def settlement() -> _DrainPair:
            """Park until released, recording that it ran to completion."""
            parked.set()
            try:
                await released.wait()
            finally:
                finished.set()
            return typ.cast("_DrainPair", None)

        async def reconcile(*_args: object) -> _DrainPair:
            """Run the settlement under the same shield the run uses."""
            return await _shielded_cleanup(settlement())

        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(None, None), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None, supervises_descendants=True),
            ),
            tasks=tasks,
            pid=None,
        )
        reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
        await parked.wait()
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            "the reconciliation must keep waiting for its shielded settlement"
        )
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        assert finished.is_set(), (
            "the shielded settlement must finish before cancellation returns"
        )

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._drain_context",
        lambda *_args, **_kwargs: None,
    )
    asyncio.run(run_case())


def test_a_settlement_that_ignores_cancellation_is_abandoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that suppresses cancellation must not hold the caller's cancel."""

    async def run_case() -> bool:
        """Cancel a reconciliation whose settlement never finishes."""
        started = asyncio.Event()
        # A reader that swallows cancellation leaves the shielded settlement
        # pending; without a bound the caller's cancellation never returns.
        swallow = asyncio.Event()

        async def reconcile(*_args: object) -> _DrainPair:
            """Park past cancellation so only the cleanup window can end it."""
            started.set()
            while not swallow.is_set():
                try:
                    await asyncio.wait_for(swallow.wait(), 3600)
                except asyncio.CancelledError:
                    continue
            return typ.cast("_DrainPair", None)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None, supervises_descendants=True),
            ),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
        await started.wait()
        reconciliation.cancel()
        try:
            # Observe the cancellation rather than awaiting it: an unbounded
            # wait never finishes, and the case must fail instead of hanging.
            done, _ = await asyncio.wait({reconciliation}, timeout=2.0)
            returned = reconciliation in done
            if returned:
                # Completion alone would also admit an ordinary return or an
                # unrelated error, so require the cancellation itself.
                assert reconciliation.cancelled(), (
                    "the reconciliation must end cancelled, not return a result"
                )
            return returned
        finally:
            # Release the parked settlement so the loop shuts down cleanly even
            # when the assertion above is what ends the case.
            swallow.set()
            await asyncio.gather(reconciliation, return_exceptions=True)

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._drain_context",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )
    returned = asyncio.run(run_case())

    assert returned, (
        "the cancellation must return within the cleanup allowance rather than "
        "waiting for a settlement that suppresses cancellation"
    )


def test_an_independently_cancelled_settlement_is_an_expiry() -> None:
    """A settlement cancelled on its own expires after a handled cancel."""

    async def run_case() -> None:
        """Cancel the settlement while the caller carries an earlier cancel."""
        task = asyncio.current_task()
        assert task is not None, "the case must run inside a task"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        settle = asyncio.ensure_future(asyncio.Event().wait())
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None, supervises_descendants=True),
            ),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )

        async def cancel_settle() -> None:
            """Cancel the settlement once the caller is parked on it."""
            await asyncio.sleep(0)
            settle.cancel()

        canceller = asyncio.ensure_future(cancel_settle())
        result = await _reclaim_expired_settlement(
            ctx,
            typ.cast("asyncio.Task[_DrainPair]", settle),
        )
        assert result is None, (
            "a settlement cancelled on its own must expire rather than raise"
        )
        await asyncio.gather(canceller, settle, return_exceptions=True)

    asyncio.run(run_case())


def test_disposing_the_timer_ignores_a_handled_cancellation() -> None:
    """A handled cancellation must not make the timer's own cancellation raise."""

    async def run_case() -> None:
        """Catch an earlier cancellation, then dispose a timer without a new one."""
        task = asyncio.current_task()
        assert task is not None, "the case must run inside a task"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        assert task.cancelling() > 0, "the handled cancellation must stay counted"
        timer = asyncio.ensure_future(asyncio.sleep(3600))
        await _dispose_timer(timer)
        await asyncio.gather(timer, return_exceptions=True)
        assert timer.cancelled(), "the timer must still be cancelled"

    asyncio.run(run_case())


def test_disposing_the_timer_preserves_caller_cancellation() -> None:
    """A cancellation during timer disposal must not become a result."""

    async def run_case() -> None:
        """Cancel the disposal after it has cancelled and awaited the timer."""
        timer = asyncio.ensure_future(asyncio.sleep(3600))
        disposal = asyncio.ensure_future(_dispose_timer(timer))
        # Queue the cancel behind the disposal's first step, so it lands while
        # the task is awaiting the timer it just cancelled.
        asyncio.get_running_loop().call_soon(disposal.cancel)
        with pytest.raises(asyncio.CancelledError):
            await disposal
        await asyncio.gather(timer, return_exceptions=True)
        assert timer.cancelled(), "the timer must end cancelled either way"

    asyncio.run(run_case())
