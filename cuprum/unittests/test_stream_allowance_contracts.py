"""Allowance contracts for the supervised reconciliation routes.

The supervised policy bounds its reconciliation with one cleanup allowance; the
other policies keep the unbounded shield they have always had. These cases pin
both, and pin that an abandoned exit route still reports each stream that
settled before the allowance.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
)
from cuprum._subprocess_stream_direct import _reconcile_within_allowance
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

pytestmark = _posix_only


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


def test_the_exit_route_abandons_a_reconciliation_that_never_finishes() -> None:
    """The exit route's shielded reconcile returns and releases its captures.

    The exit wait reconciles under a shield so a caller's cancellation cannot
    abandon the readers. A callback that suppresses cancellation must not make
    that shield unbounded: the reconciliation gets the allowance and is
    abandoned, with the run's capture sinks closed, so the caller's error can
    propagate.
    """

    async def run_case() -> None:
        """Park the reconcile past the allowance and require it to return."""
        started = asyncio.Event()
        release = asyncio.Event()
        closed: list[bool] = []

        class _Sink:
            """A capture accumulator that records its own cleanup."""

            async def cleanup(self) -> None:
                """Record that the abandonment closed this sink."""
                closed.append(True)

            def close(self) -> None:
                """Accept the synchronous close this path never asks for."""

        async def reconcile(*_args: object) -> _DrainPair:
            """Park past cancellation, so only the allowance can end the wait."""
            started.set()
            while not release.is_set():
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    continue
            msg = "the released reconciliation owes no drains"
            raise AssertionError(msg)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_bare_execution(),
            tasks=_owned_tasks((None, None), (typ.cast("object", _Sink()), None)),
            pid=None,
        )
        allowance_before = _allowance()
        try:
            reconciliation = asyncio.ensure_future(
                _reconcile_within_allowance(ctx, reconcile)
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
            assert closed, "the abandoned reconciliation must close its sinks"
        finally:
            release.set()
            # Bounded teardown: the reconciliation is still parked behind its
            # own absorb loop, and the case must fail promptly when it does.
            await asyncio.wait({reconciliation}, timeout=2.0)

    asyncio.run(run_case())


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
                await asyncio.Event().wait()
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
    """
    from cuprum._subprocess_stream_exit import _reconcile_shielded

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> str | bytes | None:
        """Settle one stream, park the other, and decode the exit route's pair."""
        release = asyncio.Event()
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
            await stubborn
            msg = "an abandoned reconcile owes no drains"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cuprum._subprocess_wait._reconcile_run_tasks",
            lambda *_args, **_kwargs: reconcile(),
        )
        try:
            drains = await _reconcile_shielded(ctx, preserve=True)
        finally:
            release.set()
            await asyncio.wait({stubborn}, timeout=2.0)
        return drains[0].payload

    assert asyncio.run(run_case()) == "settled-text", (
        "the exit route must keep the settled stream's capture"
    )


def test_a_cancelled_abandonment_still_raises_the_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation is preserved even when the work is then abandoned.

    The allowance absorbs a caller's cancellation so the drain can finish. When
    the work outlives the allowance instead, the release runs and the recorded
    cancellation must still reach the caller rather than being replaced by the
    task's own error.
    """
    monkeypatch.setattr(
        "cuprum._subprocess_stream_direct._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> None:
        """Cancel the wait, keep the work parked, and require cancellation."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def reconcile(*_args: object) -> _DrainPair:
            """Park past cancellation so only the allowance ends the wait."""
            started.set()
            while not release.is_set():
                try:
                    await asyncio.Event().wait()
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
            await asyncio.wait({reconciliation}, timeout=2.0)

    asyncio.run(run_case())


class _ReleasingProcess:
    """A process double that records its transport release."""

    def __init__(self, released: list[bool]) -> None:
        """Start with no streams of its own."""
        self.released = released
        self.idle = None
        self.stdout = None
        self.stderr = None
        self.returncode = 0

    def close_output_transports(self) -> None:
        """Record the release."""
        self.released.append(True)

    async def wait(self) -> int:
        """Report the child's exit at once."""
        return 0


def _route_execution() -> _SubprocessExecution:
    """Return the execution bundle `_collect_stream_output` reads.

    Returns
    -------
    _SubprocessExecution
        A supervised bundle with no capture and no relay diagnostics.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            idle=None,
            supervises_descendants=True,
            captures=(None, None),
            relay_diagnostics=(),
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=None,
            timeout=None,
        ),
    )


def test_the_post_exit_route_releases_transports_when_it_abandons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-exit cancellation branch releases the child's transports.

    The reconciler's own release lives inside shielded work a parked reader can
    outlive, so the abandonment path releases the pipes itself. This drives
    `_collect_stream_output`'s cancellation branch with a process double and a
    reconciler that parks past the allowance, then lets the parked work go so
    the case ends cleanly.
    """
    from cuprum._subprocess_stream_run import _collect_stream_output

    monkeypatch.setattr(
        "cuprum._subprocess_stream_direct._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )
    released: list[bool] = []
    release = asyncio.Event()
    parked = asyncio.Event()

    async def parked_reconcile(*_args: object) -> _DrainPair:
        """Park past the allowance, then report that nothing was drained."""
        parked.set()
        await release.wait()
        return typ.cast("_DrainPair", (None, None))

    async def run_case() -> None:
        """Cancel the collection and require the transports to be released."""
        cancellation = asyncio.ensure_future(
            _collect_stream_output(
                typ.cast("asyncio.subprocess.Process", _ReleasingProcess(released)),
                _route_execution(),
                _owned_tasks((None, None), (None, None)),
                None,
            )
        )
        await asyncio.sleep(0.02)
        cancellation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancellation, 5.0)

    monkeypatch.setattr(
        "cuprum._subprocess_stream_run._settle_group_and_reconcile_consumers",
        parked_reconcile,
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_run.settle_supervised_cleanup",
        lambda _process: asyncio.sleep(0),
    )
    try:
        asyncio.run(run_case())
    finally:
        release.set()

    assert parked.is_set(), "the route must have reached its reconciliation"
    assert released, (
        "the post-exit cancellation branch must release the child's transports"
    )
