"""Bounded exit reconciliation contracts for supervised streams."""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._subprocess_wait_types import _CollectionContext, _DrainPair
from cuprum.unittests._stream_allowance_contract_support import (
    _bare_execution,
    _never_stops_reader,
    _observe_reconciliation,
    _RecordingSink,
    _RetainedSettle,
    _settle_with_capture,
)
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only

if typ.TYPE_CHECKING:
    import pytest

pytestmark = _posix_only


def test_an_abandoned_exit_reconcile_keeps_the_settled_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled stream keeps its capture when its neighbour is abandoned.

    The exit route reads each consumer after abandonment, preserving text from
    a stream that finished before the allowance. The case drives
    `_reconcile_shielded` and retrieves the abandoned settlement's failure.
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
        reconciliation = asyncio.ensure_future(_reconcile_shielded(ctx, preserve=True))
        try:
            drains = await _observe_reconciliation(reconciliation)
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
            await asyncio.wait({stubborn}, timeout=2.0)
            if not reconciliation.done():
                reconciliation.cancel()
            await asyncio.gather(reconciliation, return_exceptions=True)
            failure = await retained.retrieve()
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
        reconciliation = asyncio.ensure_future(_reconcile_shielded(ctx, preserve=True))
        try:
            drains = await _observe_reconciliation(reconciliation)
            assert not reader.done(), (
                "the parked reader must still be pending when the drain reports it"
            )
            return drains
        finally:
            release.set()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            if not reconciliation.done():
                reconciliation.cancel()
            await asyncio.gather(reconciliation, return_exceptions=True)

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
