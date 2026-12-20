"""Allowance contracts for the supervised reconciliation routes.

The supervised policy bounds its reconciliation with one cleanup allowance; the
other policies keep the unbounded shield they have always had. These cases pin
both, and pin that an abandoned exit route still reports each stream that
settled before the allowance.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import types
import typing as typ

import pytest

from cuprum import _subprocess_stream_direct as _stream_direct
from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_direct import _reconcile_within_allowance
from cuprum._subprocess_wait_types import _CollectionContext, _CollectionExpiredError
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
    _RecordedTimeoutError,
    _RecordingTimeout,
)
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership

pytestmark = _posix_only


class _RetainedSettle:
    """Retain the settlement task the allowance helper starts.

    ``_reconcile_within_allowance`` starts a ``settle`` task and abandons it at
    the allowance. The task outlives the helper's frame, so a caller that
    awaits only the helper's own coroutine never sees that task's outcome: a
    double that raises after the release would leave its failure unretrieved,
    and the loop would report it rather than the case. This seam keeps a handle
    on the task so the case can assert it ended as intended.
    """

    def __init__(self) -> None:
        """Start with no retained task."""
        self.task: asyncio.Task[_DrainPair] | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace the module's ``_start_settle`` with a retaining wrapper."""
        real = _stream_direct._start_settle

        def retaining(
            ctx: _CollectionContext,
            reconcile: cabc.Callable[..., cabc.Awaitable[_DrainPair]],
            *,
            preserve: bool = False,
        ) -> asyncio.Task[_DrainPair]:
            """Start the real settlement and keep the task."""
            self.task = real(ctx, reconcile, preserve=preserve)
            return self.task

        monkeypatch.setattr(_stream_direct, "_start_settle", retaining)

    async def retrieve(self) -> BaseException | None:
        """Await the retained task and report its outcome, if it failed.

        Returns
        -------
        BaseException | None
            The settlement's own failure, or ``None`` when it never completed,
            was cancelled, or finished cleanly.
        """
        if self.task is None:
            return None
        await asyncio.wait({self.task}, timeout=2.0)
        if not self.task.done() or self.task.cancelled():
            return None
        return self.task.exception()


async def _parked_reconciliation(
    started: asyncio.Event,
    release: asyncio.Event,
    *_args: object,
) -> _DrainPair:
    """Park past cancellation until the case releases the reconciliation."""
    started.set()
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue
    msg = "the released reconciliation owes no drains"
    raise AssertionError(msg)


def _assert_abandonment_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Require exactly one abandonment warning carrying pid and allowance."""
    records = [
        record
        for record in caplog.records
        if record.name == "cuprum._subprocess_stream_direct"
    ]
    assert len(records) == 1, (
        f"an abandoned reconciliation must log exactly one warning; got {records!r}"
    )
    record = records[0]
    assert record.getMessage() == "reconciliation_abandoned_at_cleanup_allowance", (
        f"the warning must name the abandonment; got {record.getMessage()!r}"
    )
    assert getattr(record, "cuprum_pid", None) == 4242, (
        "the warning must carry the run pid"
    )
    assert getattr(record, "cuprum_cleanup_allowance_s", None) == pytest.approx(2.0), (
        "the warning must carry the cleanup allowance"
    )


def _bare_execution() -> _SubprocessExecution:
    """Return a supervised execution bundle with no capture configured.

    The allowance applies only to the supervised policy, so the case must say
    which policy it is exercising; an unsupervised bundle keeps the historical
    unbounded shield.

    Returns
    -------
    _SubprocessExecution
        The bundle, marked as a supervised run.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=None,
            timeout=None,
            supervises_descendants=True,
        ),
    )


def _legacy_execution() -> _SubprocessExecution:
    """Return an `INHERIT` bundle, the policy the allowance must not apply to.

    Returns
    -------
    _SubprocessExecution
        The bundle, marked as an unsupervised run.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=types.SimpleNamespace(
                started_pid=None,
                emit=lambda _phase, _details: None,
            ),
            timeout=None,
            supervises_descendants=False,
        ),
    )


def test_the_exit_route_abandons_a_reconciliation_that_never_finishes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The exit route's shielded reconcile returns and releases its captures.

    The exit wait reconciles under a shield so a caller's cancellation cannot
    abandon the readers. A callback that suppresses cancellation must not make
    that shield unbounded: the reconciliation gets the allowance and is
    abandoned, with the run's capture sinks closed, so the caller's error can
    propagate.

    The abandoned settlement task outlives the helper, so the case retrieves
    its outcome rather than leaving the raised ``AssertionError`` to the loop.
    """
    retained = _RetainedSettle()
    retained.install(monkeypatch)
    caplog.set_level(
        logging.WARNING,
        logger="cuprum._subprocess_stream_direct",
    )

    async def run_case() -> None:
        """Park the reconcile past the allowance and require it to return."""
        started = asyncio.Event()
        release = asyncio.Event()
        sink = _RecordingSink()
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_bare_execution(),
            tasks=_owned_tasks((None, None), (typ.cast("object", sink), None)),
            pid=4242,
        )
        allowance_before = _allowance()
        try:
            reconciliation = asyncio.ensure_future(
                _reconcile_within_allowance(
                    ctx,
                    functools.partial(_parked_reconciliation, started, release),
                )
            )
            await started.wait()
            done, _ = await asyncio.wait(
                {reconciliation},
                timeout=allowance_before + 5.0,
            )
            assert reconciliation in done, (
                "an abandoned reconciliation must return within the allowance"
            )
            assert reconciliation.result() is None, (
                "an abandoned reconciliation reports no drains"
            )
            assert sink.closed, "the abandoned reconciliation must close its sinks"
        finally:
            release.set()
            # Bounded teardown: the reconciliation is still parked behind its
            # own absorb loop, and the case must fail promptly when it does.
            # The settlement's own outcome is retrieved here too, so its
            # deliberate ``AssertionError`` surfaces as a case failure rather
            # than as an unretrieved task exception after the loop closes.
            failure = await retained.retrieve()
            await asyncio.wait({reconciliation}, timeout=2.0)
        assert isinstance(failure, AssertionError), (
            "the released settlement must have reached its own assertion, which "
            f"the case must retrieve; got {failure!r}"
        )

    asyncio.run(run_case())
    _assert_abandonment_warning(caplog)


def _allowance() -> float:
    """Return the cleanup window the abandonment is bounded by."""
    from cuprum._subprocess_stream_settlement import (
        _INCOMPLETE_CLEANUP_DRAIN_S,
    )

    return _INCOMPLETE_CLEANUP_DRAIN_S


def test_an_unsupervised_run_keeps_its_unbounded_reconcile() -> None:
    """`INHERIT` and `OWN_GROUP` keep the shield they have always had.

    Issue #779 requires those policies' behaviour to stay unchanged, so a
    reconciliation that outlives the supervised allowance must still be waited
    for rather than abandoned. The case parks the reconcile past the allowance,
    then lets it finish, and requires its result.
    """

    async def run_case() -> str | bytes | None:
        """Park the reconcile past the allowance, then release it."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def reconcile(*_args: object) -> _DrainPair:
            """Park, then settle with the capture this stream produced."""
            started.set()
            await release.wait()
            return (_CapturedDrain(payload="kept"), _CapturedDrain(payload=""))

        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                capture_stdout=None,
                capture_stderr=None,
                capture_bytes=False,
                observation=None,
                timeout=None,
                supervises_descendants=False,
            ),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=execution,
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        reconciliation = asyncio.ensure_future(
            _reconcile_within_allowance(ctx, reconcile)
        )
        await started.wait()
        # Well past the supervised allowance, the unsupervised route is still
        # waiting rather than reporting an abandonment.
        await asyncio.sleep(_allowance() + 0.05)
        assert not reconciliation.done(), (
            "an unsupervised reconcile must not be abandoned at the allowance"
        )
        release.set()
        done, _ = await asyncio.wait({reconciliation}, timeout=5.0)
        assert reconciliation in done, "the released reconcile must settle"
        drains = reconciliation.result()
        assert drains is not None, "an unsupervised reconcile reports its drains"
        return drains[0].payload

    assert asyncio.run(run_case()) == "kept", (
        "the unsupervised route must hand back the stream it drained"
    )


class _RecordingSink:
    """A capture accumulator that records its own cleanup."""

    def __init__(self) -> None:
        """Start unclosed."""
        self.closed = False

    async def cleanup(self) -> None:
        """Record that the abandonment closed this sink."""
        self.closed = True

    def close(self) -> None:
        """Accept the synchronous close this path never asks for."""


async def _settle_with_capture() -> _CapturedDrain:
    """Settle with the text this stream captured."""
    await asyncio.sleep(0)
    return _CapturedDrain(payload="settled-text")


def _never_stops_reader(
    release: asyncio.Event,
) -> cabc.Callable[[], cabc.Awaitable[None]]:
    """Return a consumer that absorbs cancellation until *release* is set."""

    async def read() -> None:
        """Absorb every cancellation until the case releases this reader."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    return read


def test_an_abandoned_exit_reconcile_keeps_the_settled_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled stream keeps its capture when its neighbour is abandoned.

    The exit route reports an abandoned reconciliation by reading each consumer
    on its own, so a stream that finished before the allowance keeps the text
    its ``TimeoutExpired`` will carry instead of being replaced by an empty
    pair. This drives `_reconcile_shielded` itself, so the fallback is what is
    under test.

    The abandoned settlement outlives the helper frame, so the case retrieves
    its outcome; otherwise its deliberate ``AssertionError`` would surface as an
    unretrieved task exception rather than a case result.
    """
    from cuprum._subprocess_stream_exit import _reconcile_shielded

    monkeypatch.setattr(
        "cuprum._subprocess_stream_direct._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )
    retained = _RetainedSettle()
    retained.install(monkeypatch)

    async def run_case() -> str | bytes | None:
        """Settle one stream, park the other, and decode the exit route's pair."""
        release = asyncio.Event()
        started = asyncio.Event()
        sink = _RecordingSink()
        settled = asyncio.ensure_future(_settle_with_capture())
        stubborn = asyncio.ensure_future(_never_stops_reader(release)())
        await settled
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_bare_execution(),
            tasks=_owned_tasks((settled, stubborn), (sink, None)),
            pid=None,
        )

        async def reconcile(*_args: object) -> _DrainPair:
            """Park behind the reader that never stops."""
            started.set()
            await stubborn
            msg = "an abandoned reconcile owes no drains"
            raise AssertionError(msg)

        # The exit route calls its own binding, so this is the one it resolves.
        # Patching ``cuprum._subprocess_wait`` would leave that binding intact
        # and let the case pass on the real reconciliation instead.
        monkeypatch.setattr(
            "cuprum._subprocess_stream_exit._reconcile_run_tasks",
            lambda *_args, **_kwargs: reconcile(),
        )
        try:
            drains = await _reconcile_shielded(ctx, preserve=True)
            assert started.is_set(), (
                "the fake reconciler must have been entered, or the case proves "
                "nothing about abandonment"
            )
            assert not stubborn.done(), (
                "the fake must still be parked at the allowance, which is what "
                "abandonment is"
            )
        finally:
            release.set()
            failure = await retained.retrieve()
            await asyncio.wait({stubborn}, timeout=2.0)
        assert isinstance(failure, AssertionError), (
            "the released settlement must have reached its own assertion, which "
            f"the case must retrieve; got {failure!r}"
        )
        return drains[0].payload

    assert asyncio.run(run_case()) == "settled-text", (
        "the exit route must keep the settled stream's capture"
    )


def test_a_parked_reader_is_abandoned_by_the_inner_drain_window(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Production exit reconciliation reports a reader the inner window lost.

    The exit route reconciles through the production ``_reconcile_shielded``
    helper and the real consumer drain. A reader that ignores cancellation is
    abandoned by the drain's own reader window, which reports it as
    ``ConsumerAbandoned``; the outer reconciliation allowance must not fire and
    its reconciliation-abandonment warning must not be forced onto this path.
    """
    from cuprum._subprocess_stream_exit import _reconcile_shielded

    monkeypatch.setattr("cuprum._stream_drain_bound._READER_SETTLE_S", 0.05)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_direct._INCOMPLETE_CLEANUP_DRAIN_S",
        5.0,
    )
    caplog.set_level(logging.ERROR, logger="cuprum.timeout")

    async def run_case() -> _DrainPair:
        """Park a reader beyond its window and collect the exit drains."""
        release = asyncio.Event()
        reader = asyncio.ensure_future(_never_stops_reader(release)())
        await asyncio.sleep(0)
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_bare_execution(),
            tasks=_owned_tasks((reader, None), (None, None)),
            pid=4242,
        )
        try:
            drains = await asyncio.wait_for(
                _reconcile_shielded(ctx, preserve=True),
                2.0,
            )
            assert not reader.done(), (
                "the parked reader must still be pending when the drain reports it"
            )
            return drains
        finally:
            release.set()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(run_case())

    abandonment_records = [
        record
        for record in caplog.records
        if "subprocess_teardown_drain_failed" in record.getMessage()
    ]
    assert len(abandonment_records) == 1, (
        "the inner drain must report the abandoned reader exactly once; got "
        f"{caplog.records!r}"
    )
    record = abandonment_records[0]
    assert record.name == "cuprum.timeout", (
        f"the report must use the teardown drain channel; got {record.name!r}"
    )
    assert getattr(record, "cuprum_error_type", None) == "ConsumerAbandoned", (
        "the report must name ConsumerAbandoned; got "
        f"{getattr(record, 'cuprum_error_type', None)!r}"
    )
    assert getattr(record, "cuprum_streams", None) == "stdout", (
        "the report must name the abandoned stream; got "
        f"{getattr(record, 'cuprum_streams', None)!r}"
    )
    assert "reconciliation_abandoned_at_cleanup_allowance" not in caplog.text, (
        "the outer allowance did not expire, so its warning must not be emitted"
    )


def test_a_cancelled_abandonment_still_raises_the_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation is preserved even when the work is then abandoned.

    The allowance absorbs a caller's cancellation so the drain can finish. When
    the work outlives the allowance instead, the release runs and the recorded
    cancellation must still reach the caller rather than being replaced by the
    task's own error.

    The abandoned settlement is retained and its outcome retrieved, so the
    deliberate ``AssertionError`` its release raises is read here rather than
    left to the loop.
    """
    monkeypatch.setattr(
        "cuprum._subprocess_stream_direct._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )
    retained = _RetainedSettle()
    retained.install(monkeypatch)

    async def run_case() -> None:
        """Cancel the wait, keep the work parked, and require cancellation."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def reconcile(*_args: object) -> _DrainPair:
            """Park past cancellation so only the allowance ends the wait."""
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
            msg = "the released reconcile owes no drains"
            raise AssertionError(msg)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_bare_execution(),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        reconciliation = asyncio.ensure_future(
            _reconcile_within_allowance(ctx, reconcile)
        )
        await started.wait()
        reconciliation.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reconciliation, 5.0)
        finally:
            release.set()
            failure = await retained.retrieve()
            await asyncio.wait({reconciliation}, timeout=2.0)
        assert isinstance(failure, AssertionError), (
            "the released settlement must have reached its own assertion, which "
            f"the case must retrieve; got {failure!r}"
        )

    asyncio.run(run_case())


class _ReleasingProcess:
    """A process double that records every transport release."""

    def __init__(self, released: list[bool]) -> None:
        """Record into *released* and start with no streams."""
        self.released = released
        self.idle = None
        self.stdout = None
        self.stderr = None
        self.returncode = 0
        self.cleanup_incomplete = False

    def close_output_transports(self) -> None:
        """Record the release."""
        self.released.append(True)


def test_an_abandoned_reconcile_releases_the_runs_transports() -> None:
    """The abandonment path asks the process to release its output pipes.

    The reconciler's own release lives inside shielded work a parked reader can
    outlive, so the abandonment path releases the pipes itself. This drives
    `_reconcile_within_allowance` with a reconcile that parks past the
    allowance; the real-spill case in `test_stream_abandonment_contracts.py`
    covers the same path end to end.
    """
    released: list[bool] = []
    release = asyncio.Event()

    async def reconcile(*_args: object) -> _DrainPair:
        """Park past cancellation so only the allowance ends the wait."""
        await release.wait()
        return typ.cast("_DrainPair", (None, None))

    async def run_case() -> _DrainPair | None:
        """Park the reconcile past the allowance and require the release."""
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", _ReleasingProcess(released)),
            execution=_bare_execution(),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        return await _reconcile_within_allowance(ctx, reconcile)

    try:
        drains = asyncio.run(run_case())
    finally:
        release.set()

    assert drains is None, "the abandoned reconcile reports no drains"

    assert released, "the abandonment must ask the process to release its transports"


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


async def _settle_late_with_capture() -> _CapturedDrain:
    """Settle with captured text after the supervised allowance would expire."""
    await asyncio.sleep(0.2)
    return _CapturedDrain(payload="settled-text")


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
            line_activity=None,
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

    assert at_entry.preserve is during_wait.preserve, (
        "the expiry outcome must depend on the state at expiry, not on whether "
        f"the deadline fell before or during the wait; got {at_entry.preserve} "
        f"and {during_wait.preserve}"
    )
