"""Capture preservation after allowance expiry."""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

from cuprum._line_callbacks import _LineActivity
from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_wait_types import _CollectionContext, _CollectionExpiredError
from cuprum.unittests._stream_allowance_contract_support import (
    _legacy_execution,
    _settle_late_with_capture,
)
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
    _RecordedTimeoutError,
    _RecordingTimeout,
)
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership

pytestmark = _posix_only


def test_a_legacy_collection_expiry_keeps_captured_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy policy's collection expiry reports its captured text.

    This is the contract issue #779 leaves unchanged, exercised through the
    route that owns it rather than through the recovery helper. The stream's
    text arrives *after* the allowance a supervised run would apply, so a
    legacy run that inherited the bounded join would report an empty capture:
    the discriminating fact is where the text comes back, not that a helper
    was called.
    """
    from cuprum._subprocess_stream_reconcile import (
        _CollectionExpiredError,
        _CollectionTimeout,
        _reconcile_collection_timeout,
        _reconcile_policy,
    )
    from cuprum._subprocess_wait_types import _CollectionExpiry

    handler = _RecordingTimeout()
    # The bounded route's window for a run with no timeout. Short enough that
    # the capture below lands well after it, so the two joins disagree.
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_WORK_SETTLE_S",
        0.05,
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_reconcile._handle_stream_timeout",
        handler,
    )

    async def run_case() -> None:
        """Expire collection while the stream's capture is still in flight."""
        late = asyncio.ensure_future(_settle_late_with_capture())
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_legacy_execution(),
            tasks=_owned_tasks((late, None)),
            pid=None,
        )

        async def reconcile(
            _process: object,
            _execution: object,
            tasks: _RunTaskOwnership,
            _context: object,
        ) -> _DrainPair:
            """Join the run's consumers, as the production route does."""
            stdout_task = tasks.consumers[0]
            assert stdout_task is not None, "the case owns a stdout consumer"
            return await stdout_task, _CapturedDrain(payload=None)

        try:
            with pytest.raises(_RecordedTimeoutError):
                await _reconcile_collection_timeout(
                    ctx,
                    reconcile,
                    _CollectionTimeout(
                        exc=_CollectionExpiredError(preserve=False),
                        expiry=_CollectionExpiry(preserve=False),
                        policy=_reconcile_policy(ctx.execution),
                    ),
                )
        finally:
            late.cancel()
            await asyncio.gather(late, return_exceptions=True)

    asyncio.run(run_case())

    assert handler.called, "the timeout handler must have received the expiry"
    assert handler.stdout_text == "settled-text", (
        "a legacy collection expiry must carry text captured after the "
        f"supervised allowance; got {handler.stdout_text!r}"
    )


def test_a_proven_drain_expires_the_same_way_inside_or_before_a_wait() -> None:
    """A proven drain's expiry outcome must not depend on wait scheduling.

    The same pending reader with no stdin writer or line callback must receive
    the same ``preserve`` value whether the deadline had already expired when
    the round began or expired while it waited. The round selects its bound
    before the wait, so the expiry is re-decided afterwards rather than raising
    with the pre-wait classification; both schedules must therefore agree.
    """
    from cuprum._subprocess_stream_wait import _await_consumers_bounded

    async def run_case(*, expired_at_entry: bool) -> _CollectionExpiredError:
        """Drain a reader that never finishes, expiring at entry or mid-wait."""
        loop = asyncio.get_running_loop()
        # A 0.2 s run whose deadline has either already passed when the drain
        # begins, or is reached while the first round waits.
        started_at = loop.time() - (0.2 if expired_at_entry else 0.0)
        execution = types.SimpleNamespace(
            timeout=0.2,
            started_at=started_at,
            supervises_descendants=True,
            on_line=None,
            line_activity=_LineActivity(),
            observation=types.SimpleNamespace(monotonic_clock=loop.time),
        )
        consuming = asyncio.Event()

        async def consume() -> _DrainPair:
            """Stay pending, as a reader waiting on a held-open pipe does."""
            consuming.set()
            await asyncio.sleep(30.0)
            return typ.cast("_DrainPair", None)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast("_SubprocessExecution", execution),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        drain = asyncio.ensure_future(
            _await_consumers_bounded(
                ctx,
                consume,
                _WriterCompletion(finished_at=0.0),
                unproven=False,
            )
        )
        try:
            with pytest.raises(_CollectionExpiredError) as excinfo:
                await asyncio.wait_for(drain, 10.0)
            return excinfo.value
        finally:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)

    at_entry = asyncio.run(run_case(expired_at_entry=True))
    during_wait = asyncio.run(run_case(expired_at_entry=False))

    assert at_entry.preserve is True, (
        "an expiry observed at entry must preserve the EOF window"
    )
    assert during_wait.preserve is True, (
        "an expiry observed during the wait must preserve the EOF window"
    )
    assert at_entry.preserve is during_wait.preserve, (
        "the expiry outcome must depend on the state at expiry, not on whether "
        f"the deadline fell before or during the wait; got {at_entry.preserve} "
        f"and {during_wait.preserve}"
    )
