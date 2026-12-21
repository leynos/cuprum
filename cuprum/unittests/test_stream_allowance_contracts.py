"""Allowance contracts for supervised reconciliation routes."""

from __future__ import annotations

import asyncio
import functools
import logging
import types
import typing as typ

from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._subprocess_stream_direct import _reconcile_within_allowance
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_allowance_contract_support import (
    _allowance,
    _assert_abandonment_warning,
    _bare_execution,
    _parked_reconciliation,
    _RecordingSink,
    _RetainedSettle,
)
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
)
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

pytestmark = _posix_only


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
