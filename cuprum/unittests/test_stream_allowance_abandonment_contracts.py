"""Abandoned reconciliation cleanup and cancellation contracts."""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._subprocess_stream_direct import _reconcile_within_allowance
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
)
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._subprocess_wait_types import _DrainPair

from cuprum.unittests._stream_allowance_contract_support import (
    _bare_execution,
    _ReleasingProcess,
    _RetainedSettle,
)

pytestmark = _posix_only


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
        await asyncio.wait_for(started.wait(), 5.0)
        reconciliation.cancel()
        try:
            done, _ = await asyncio.wait({reconciliation}, timeout=5.0)
            assert reconciliation in done, (
                "cancelled outer reconciliation must finish within its allowance"
            )
            assert reconciliation.cancelled(), (
                "the outer reconciliation must preserve caller cancellation"
            )
        finally:
            release.set()
            failure = await retained.retrieve()
            await asyncio.wait({reconciliation}, timeout=2.0)
        assert isinstance(failure, AssertionError), (
            "the released settlement must have reached its own assertion, which "
            f"the case must retrieve; got {failure!r}"
        )

    asyncio.run(run_case())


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
        reconciliation = asyncio.ensure_future(
            _reconcile_within_allowance(ctx, reconcile)
        )
        try:
            done, _ = await asyncio.wait({reconciliation}, timeout=5.0)
            assert reconciliation in done, (
                "the transport release must finish before the worker is released"
            )
        finally:
            release.set()
            await asyncio.gather(reconciliation, return_exceptions=True)
        return reconciliation.result()

    drains = asyncio.run(run_case())

    assert drains is None, "the abandoned reconcile reports no drains"

    assert released, "the abandonment must ask the process to release its transports"
