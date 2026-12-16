"""A live byte handle's teardown, bounded by the caller and still supervised.

`start_bytes()` bounds the grace between `SIGTERM` and `SIGKILL`, but the reap
that follows the forced signal has no ceiling: a child the kernel holds in
uninterruptible sleep keeps its reaper waiting. A caller that owns one
generation of a child at a time therefore cannot start the next until the reap
returns, which is a stalled supervisor.

An opted-in bound resolves that without abandoning the reap. Every case here is
coordinated by an `asyncio.Event` the test controls rather than by a measured
duration: the proof that the caller's wait is bounded is that its exit
completes *before* the test releases the reap, and a gate still closed is
conclusive in a way a tolerance never is.

The gated child double lives in `_byte_teardown_support`, with the production
record assembled around it, so these cases drive the real stop, escalation,
settlement, and result assembly.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

import pytest

from cuprum._process_handle.settle import _settle_teardown_bounded
from cuprum._teardown_supervisor import (
    _REAP_OPERATION,
    _supervised_teardown_count,
    _TeardownBound,
)
from cuprum.unittests._byte_teardown_support import (
    _byte_handle,
    _EventRecorder,
    _GatedProcess,
    _HandleConfig,
    _stage_observation,
)
from cuprum.unittests._signal_statuses import _TERMINATED

if typ.TYPE_CHECKING:
    from cuprum._byte_stream.handle import RunningBytesCommand

#: A bound the test never reaches, because the child is released first.
_UNREACHED_BOUND = 30.0
#: A bound that expires while the reap is still gated.
_EXPIRED_BOUND = 0.02
#: The stop failure the arbitration cases raise and match on.
_STOP_FAILED = "stop failed"
#: The block failure that must outrank a teardown failure.
_BLOCK_FAILED = "block failed"
#: Reported when the settle runs after a stop the arbitration rejected.
_SETTLE_RAN = "settle ran"
#: How long a settlement is given to publish its end. The suite's own timeout
#: is 30 s; this is the per-case budget and is only reached by a real hang.
_SETTLE_TIMEOUT_S = 10.0
#: Event-loop turns allowed for a finished teardown's done callback to run.
_SUPERVISOR_TURNS = 20
#: How long a gated child is left gated before the loop releases it anyway.
#:
#: Far longer than any bound or grace a case uses, so it never fires while the
#: behaviour under test is passing. It exists so an implementation that ignored
#: its bound returns late and fails its assertions, rather than absorbing the
#: cancellation a test timeout delivers and stalling the session.
_SAFETY_RELEASE_S = 5.0


async def _settle(recorder: _EventRecorder) -> None:
    """Wait for the settlement to publish its terminal event.

    ``settled`` is emitted from inside the settlement task, one turn before the
    task itself completes, so the supervised registry is drained afterwards
    rather than observed at this instant.
    """
    await asyncio.wait_for(recorder.settled.wait(), timeout=_SETTLE_TIMEOUT_S)
    await _drain_supervisor()


async def _drain_supervisor() -> None:
    """Yield until no teardown is running past its caller."""
    for _ in range(_SUPERVISOR_TURNS):
        if _supervised_teardown_count() == 0:
            return
        await asyncio.sleep(0)


def _gated_handle(
    recorder: _EventRecorder,
    *,
    teardown_timeout: float | None,
    grace: float = _HandleConfig().grace,
) -> tuple[RunningBytesCommand, _GatedProcess]:
    """Return a byte handle and its gated child, observed through *recorder*."""
    process = _GatedProcess()
    process.release_after(_SAFETY_RELEASE_S)
    handle, _observation = _byte_handle(
        process,
        _HandleConfig(
            teardown_timeout=teardown_timeout,
            grace=grace,
            observe_hooks=(recorder,),
        ),
    )
    return handle, process


def test_a_bound_releases_the_caller_before_the_reap_finishes() -> None:
    """The context exit returns while the child is still being reaped.

    This is the contract the issue asks for: a caller that cancelled one
    generation can start the next without waiting for a pathological child.
    The gate is still closed when the block returns, so only the bound can have
    ended the wait.
    """

    async def scenario() -> None:
        """Leave a block under an expiring bound and check it returns."""
        recorder = _EventRecorder()
        handle, process = _gated_handle(recorder, teardown_timeout=_EXPIRED_BOUND)

        async with handle:
            pass

        assert not process.release.is_set(), "the child must still be gated"
        assert len(recorder.of_phase("teardown_error")) == 1, (
            f"the handoff must be reported exactly once, got {recorder.phases!r}"
        )
        assert "settled" not in recorder.phases, (
            f"nothing may settle before the reap, got {recorder.phases!r}"
        )

        process.publish(_TERMINATED)
        await _settle(recorder)
        assert "settled" in recorder.phases, (
            f"the supervised reap must settle the run, got {recorder.phases!r}"
        )
        assert _supervised_teardown_count() == 0, (
            "the registry must drain once the supervised teardown finishes"
        )

    asyncio.run(scenario())


def test_the_default_teardown_still_waits_for_the_reap() -> None:
    """With no bound the caller waits, and nothing is adopted or reported.

    The default is the contract every handle had before this option existed, so
    the same gated child must keep the caller inside the block. This is the
    negative control for the case above: an implementation that always handed
    off would fail here rather than passing both.
    """

    async def scenario() -> None:
        """Drive the same gate with no bound and check the caller waits."""
        recorder = _EventRecorder()
        handle, process = _gated_handle(recorder, teardown_timeout=None)
        entered = asyncio.Event()

        async def hold() -> None:
            """Own the handle, then leave the block."""
            async with handle:
                entered.set()

        holder = asyncio.ensure_future(hold())
        await entered.wait()
        await asyncio.wait_for(process.waiting.wait(), timeout=5.0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert not holder.done(), (
            "the default teardown must wait for the reap rather than hand it off"
        )
        assert recorder.of_phase("teardown_error") == [], (
            f"no handoff may be reported without a bound, got {recorder.phases!r}"
        )
        assert _supervised_teardown_count() == 0, "nothing may be adopted"

        process.publish(_TERMINATED)
        await asyncio.wait_for(holder, timeout=5.0)
        assert "settled" in recorder.phases, (
            f"the wait must settle the run, got {recorder.phases!r}"
        )

    asyncio.run(scenario())


def test_a_bound_shorter_than_the_grace_still_escalates() -> None:
    """The bound bounds the caller, not the escalation.

    A `SIGKILL` arrives only after the grace has elapsed, which is later than a
    small bound. The handoff must not truncate that sequence: the child stays
    gated, so the escalation is the only thing that can deliver the forced
    signal, and the double records what it received.
    """

    async def scenario() -> None:
        """Hand off under a small bound and check `SIGKILL` still arrives."""
        recorder = _EventRecorder()
        handle, process = _gated_handle(
            recorder,
            teardown_timeout=_EXPIRED_BOUND,
            grace=0.05,
        )

        async with handle:
            pass

        for _ in range(200):
            if -9 in process.signals:
                break
            await asyncio.sleep(0.01)
        assert -9 in process.signals, (
            f"the escalation must survive the handoff, got {process.signals!r}"
        )

        process.publish(_TERMINATED)
        await _settle(recorder)

    asyncio.run(scenario())


def test_the_handoff_event_names_the_bounded_reap_operation() -> None:
    """The overrun is observable, bounded, and distinct from a drain failure.

    An operator needs to tell a supervised reap from a stream drain that
    failed, and the metric label is what does it. The event carries the literal
    this package emits, so a consumer filtering on `reap` keeps working as
    other categories are added.
    """

    async def scenario() -> None:
        """Leave a block under an expiring bound and inspect the event."""
        recorder = _EventRecorder()
        handle, process = _gated_handle(recorder, teardown_timeout=_EXPIRED_BOUND)

        async with handle:
            pass
        process.publish(_TERMINATED)
        await _settle(recorder)

        handoff = recorder.of_phase("teardown_error")
        assert len(handoff) == 1, f"expected one handoff event, got {handoff!r}"
        event = handoff[0]
        assert getattr(event, "operation", None) == _REAP_OPERATION, (
            f"the operation must be reap, got {event!r}"
        )
        assert getattr(event, "pid", None) == process.pid, (
            f"the event must name the child, got {event!r}"
        )
        assert getattr(event, "error_type", None) == TimeoutError.__name__, (
            f"the overrun must be categorized as a timeout, got {event!r}"
        )
        assert "teardown exceeded" in str(getattr(event, "note", "")), (
            f"the note must describe the overrun, got {event!r}"
        )

    asyncio.run(scenario())


def test_a_cancelled_caller_still_sees_its_cancellation() -> None:
    """A cancellation absorbed while waiting outranks the supervised ending.

    Losing it would leave the task marked cancelled with no matching
    `CancelledError` for an enclosing timeout or task group to observe, so the
    bounded path must re-raise it once it is safe to do so.
    """

    async def scenario() -> None:
        """Cancel the caller mid-teardown and check it propagates."""
        recorder = _EventRecorder()
        # A small bound, because the child stays gated: a cancelled caller is
        # still owed a ceiling, and the bound is what ends its wait when the
        # teardown has nothing left to finish.
        handle, process = _gated_handle(recorder, teardown_timeout=_EXPIRED_BOUND)
        entered = asyncio.Event()

        async def hold() -> None:
            """Own the handle until teardown is cancelled."""
            async with handle:
                entered.set()

        holder = asyncio.ensure_future(hold())
        await entered.wait()
        await asyncio.wait_for(process.waiting.wait(), timeout=5.0)
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(holder, timeout=5.0)

        process.publish(_TERMINATED)
        await _settle(recorder)

    asyncio.run(scenario())


def test_a_teardown_that_finishes_inside_the_bound_reports_as_before() -> None:
    """A bound larger than the teardown changes nothing the caller sees.

    The bound is a ceiling, not a mode: a teardown that completes within it
    must raise exactly what the unbounded path raises, so a handle given a
    generous bound behaves as it always did.
    """

    async def scenario() -> None:
        """Fail the block with a generous bound and check the block's error wins."""
        recorder = _EventRecorder()
        handle, process = _gated_handle(recorder, teardown_timeout=_UNREACHED_BOUND)
        message = "block failed"

        async def release_soon() -> None:
            """Let the child exit so the teardown completes inside the bound."""
            await process.waiting.wait()
            process.publish(_TERMINATED)

        releaser = asyncio.ensure_future(release_soon())
        with pytest.raises(RuntimeError, match=message):
            async with handle:
                raise RuntimeError(message)
        await releaser
        assert handle.result is not None, "the settlement must be recorded"
        assert recorder.of_phase("teardown_error") == [], (
            f"a teardown inside its bound must not hand off, got {recorder.phases!r}"
        )

    asyncio.run(scenario())


def test_a_teardown_failure_inside_the_bound_reaches_the_caller() -> None:
    """A bound the teardown beats changes only the waiting, not the rule.

    The arbitration the shared teardown states must survive the ceiling: with
    no block exception pending, an ordinary teardown failure is what the caller
    is owed. This drives the seam directly, because a handle's own stop cannot
    be made to fail on demand.
    """

    async def failing_stop() -> None:
        """Suspend once, then raise: the failure a real stop can produce."""
        await asyncio.sleep(0)
        raise RuntimeError(_STOP_FAILED)

    settled = 0

    async def settle() -> None:
        """Record that the second step ran, as the contract requires."""
        nonlocal settled
        await asyncio.sleep(0)
        settled += 1

    async def scenario() -> None:
        """Fail the stop inside a generous bound and check it propagates."""
        with pytest.raises(RuntimeError, match=_STOP_FAILED):
            await _settle_teardown_bounded(
                failing_stop(),
                settle,
                None,
                bound=_TeardownBound(
                    timeout=_UNREACHED_BOUND,
                    observation=_stage_observation(),
                    pid=None,
                ),
            )

    asyncio.run(scenario())
    assert settled == 1, (
        f"the settle must still run exactly once after a failed stop, got {settled}"
    )


def test_a_block_error_still_suppresses_a_teardown_failure_inside_the_bound() -> None:
    """The bound does not disturb the suppression the block's error earns.

    A block that already failed keeps its own error: the teardown's ordinary
    failure is not raised over it. The bounded path must not turn that into a
    raise just because it drives the pair through a task.
    """

    async def failing_stop() -> None:
        """Suspend once, then raise: the failure a real stop can produce."""
        await asyncio.sleep(0)
        raise RuntimeError(_STOP_FAILED)

    settled = 0

    async def settle() -> None:
        """Record that the second step ran, despite the suppressed failure."""
        nonlocal settled
        await asyncio.sleep(0)
        settled += 1

    async def scenario() -> None:
        """Fail the stop beside a pending block error and check silence."""
        # Must not raise: the block's own error is what the caller sees.
        await _settle_teardown_bounded(
            failing_stop(),
            settle,
            RuntimeError(_BLOCK_FAILED),
            bound=_TeardownBound(
                timeout=_UNREACHED_BOUND,
                observation=_stage_observation(),
                pid=None,
            ),
        )

    asyncio.run(scenario())
    assert settled == 1, (
        "the settle must run exactly once even when its failure is suppressed, "
        f"got {settled}"
    )


def test_a_block_error_does_not_hide_a_failure_after_the_handoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A post-handoff failure reaches the log even when the block failed.

    The block's own error suppresses an ordinary teardown failure inside the
    bound, because raising it would replace the error that caused the exit.
    After the handoff there is no caller left to suppress for, so the same
    failure must still be recorded: a task started with the block's exception
    would have it swallowed by the arbitration and report a clean completion.
    """

    async def scenario() -> None:
        """Fail the teardown after the caller was released by the bound."""
        release = asyncio.Event()

        async def stop() -> None:
            """Hold the teardown past the bound, then fail."""
            await release.wait()
            raise RuntimeError(_STOP_FAILED)

        async def settle() -> typ.Never:
            """Fail the case: a failed stop keeps the settle out of the result."""
            await asyncio.sleep(0)
            raise AssertionError(_SETTLE_RAN)

        with caplog.at_level(logging.INFO, logger="cuprum.lifecycle"):
            await _settle_teardown_bounded(
                stop(),
                settle,
                RuntimeError(_BLOCK_FAILED),
                bound=_TeardownBound(
                    timeout=_EXPIRED_BOUND,
                    observation=_stage_observation(),
                    pid=None,
                ),
            )
            # The caller has returned; let the supervised pair reach its end.
            release.set()
            for _ in range(_SUPERVISOR_TURNS):
                await asyncio.sleep(0)

        assert any(
            "teardown_failed" in record.getMessage()
            and "RuntimeError" in record.getMessage()
            for record in caplog.records
        ), f"the post-handoff failure must be recorded, got {caplog.records!r}"

    asyncio.run(scenario())


def test_a_failure_beside_the_callers_cancellation_is_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cancellation wins, but the teardown's failure is still recorded.

    A caller owed its cancellation cannot be handed the teardown's failure as
    well, and a task destroyed with an unretrieved exception would blame the
    loop's shutdown for a teardown that really did fail. The record is what
    keeps the failure visible without disturbing the precedence.

    The stop waits on a gate the test releases after cancelling the caller, so
    the failure lands while the cancellation is still the outcome the caller
    is owed. That ordering is the point: the two facts coincide only when the
    task finishes between the cancellation and the caller's re-raise.
    """

    async def scenario() -> None:
        """Cancel the caller, then fail the teardown as it unwinds."""
        release = asyncio.Event()

        async def stop() -> None:
            """Hold the teardown open until the test cancels, then fail."""
            await release.wait()
            raise RuntimeError(_STOP_FAILED)

        async def settle() -> typ.Never:
            """Fail the case: a failed stop keeps the settle out of the result."""
            await asyncio.sleep(0)
            raise AssertionError(_SETTLE_RAN)

        with caplog.at_level(logging.INFO, logger="cuprum.lifecycle"):
            running = asyncio.ensure_future(
                _settle_teardown_bounded(
                    stop(),
                    settle,
                    None,
                    bound=_TeardownBound(
                        timeout=_UNREACHED_BOUND,
                        observation=_stage_observation(),
                        pid=None,
                    ),
                )
            )
            # Let the pair start and park on the gate, then cancel the caller.
            for _ in range(4):
                await asyncio.sleep(0)
            running.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=5.0)

        # Retrieved by the code under test, so no "never retrieved" warning can
        # follow, and the record names it.
        assert any(
            "teardown_failed" in record.getMessage()
            and "RuntimeError" in record.getMessage()
            for record in caplog.records
        ), f"the teardown failure must be recorded, got {caplog.records!r}"

    asyncio.run(scenario())
