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
    _await_ready_or_done,
    _await_released,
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
    """Bound the shielded reconcile and retrieve its settlement after release.

    The allowance closes capture sinks and lets caller cancellation propagate.
    Releasing and retrieving the cancellation-resistant settlement prevents a
    leftover capture or task.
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
        reconciliation = asyncio.ensure_future(
            _reconcile_within_allowance(
                ctx,
                functools.partial(_parked_reconciliation, started, release),
            )
        )
        try:
            await _await_ready_or_done(
                started,
                reconciliation,
                timeout=5.0,
                label="the supervised reconciliation",
            )
            done, _ = await asyncio.wait(
                {reconciliation},
                timeout=allowance_before + 5.0,
            )
            assert reconciliation in done, (
                "an abandoned reconciliation must return within the allowance"
            )
            assert reconciliation.result() is None, "abandonment reports no drains"
            assert sink.closed, "the abandoned reconciliation must close its sinks"
        finally:
            release.set()
            try:
                await _await_released(
                    reconciliation,
                    sentinel=None,
                    label="reconciliation",
                )
            finally:
                # Retrieve the abandoned settlement's failure after releasing
                # its cancellation-resistant reconciliation.
                failure = await retained.retrieve()
        assert isinstance(failure, AssertionError), (
            f"the released settlement failure must be retrieved; got {failure!r}"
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
        try:
            await _await_ready_or_done(
                started,
                reconciliation,
                timeout=5.0,
                label="the unsupervised reconciliation",
            )
            # Well past the supervised allowance, the unsupervised route is
            # still waiting rather than reporting an abandonment.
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
        finally:
            release.set()
            await _await_released(
                reconciliation,
                sentinel=None,
                label="unsupervised reconciliation",
            )

    assert asyncio.run(run_case()) == "kept", (
        "the unsupervised route must hand back the stream it drained"
    )
