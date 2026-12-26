"""Abandonment contracts for the post-exit settlement.

A settlement abandoned at the cleanup window never reaches its own teardown,
which is the only other place a run's spill files and parent-side output pipes
are closed. These cases pin that the abandonment path releases both, using a
real file-backed capture and real pipes with a reader that never stops.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import os
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._subprocess_stream_run import _settle_group_and_reconcile_consumers
from cuprum._subprocess_stream_settlement import (
    _reclaim_expired_settlement,
    _reconcile_bounded,
    _release_abandoned_run,
)
from cuprum._subprocess_wait import _drain_context
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.capture_policy import FileBackedCapture
from cuprum.sh import ProcessGroupPolicy
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_contract_support import (
    _assert_abandonment_released,
    _cancel_resistant_reader_task,
    _owned_tasks,
    _reader_reap_scope,
    _spawn_pipe_holder,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only

_SETTLEMENT_LOGGER = "cuprum._subprocess_stream_settlement"


def _assert_settlement_abandonment_warning(
    caplog: pytest.LogCaptureFixture,
    *,
    pid: int,
    allowance_s: float,
) -> None:
    """Require one settlement abandonment warning with pid and allowance."""
    records = [record for record in caplog.records if record.name == _SETTLEMENT_LOGGER]
    assert len(records) == 1, (
        f"an abandoned settlement must log exactly one warning; got {records!r}"
    )
    record = records[0]
    assert record.getMessage() == "reconciliation_abandoned_at_cleanup_allowance", (
        f"the warning must name the abandonment; got {record.getMessage()!r}"
    )
    assert getattr(record, "cuprum_pid", None) == pid, (
        "the warning must carry the run pid"
    )
    assert getattr(record, "cuprum_cleanup_allowance_s", None) == pytest.approx(
        allowance_s
    ), "the warning must carry the cleanup allowance that expired"


def test_an_abandoned_settlement_releases_captures_and_transports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reader that never stops cannot hold a spill file or an output pipe.

    The settlement is abandoned at the cleanup window, so its own teardown
    never runs. The spill file and the parent-side descriptors are closed by
    the abandonment path instead, and this case checks the real file and the
    real transports rather than a double.
    """
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> None:
        """Prime a real spill, then abandon a settlement on a parked reader."""
        # The holder owns the child's teardown, so every assertion below —
        # including the priming ones — runs inside its lifetime.
        async with _spawn_pipe_holder() as process:
            sink = build_accumulator(policy, stream="stdout", settings=settings)
            assert sink is not None, "the file-backed policy must build a sink"
            await sink.absorb(b"spilled")
            assert await asyncio.to_thread(os.listdir, tmp_path), (
                "the primed capture must create a spill"
            )
            reader, handling, release = _cancel_resistant_reader_task()
            tasks = _owned_tasks((reader, None), (sink, None))
            execution = _execution(policy)
            ctx = _CollectionContext(
                process=process,
                execution=execution,
                tasks=tasks,
                pid=4242,
            )
            async with _reader_reap_scope(reader, release):
                settlement = asyncio.ensure_future(
                    _settle_group_and_reconcile_consumers(
                        process,
                        execution,
                        tasks,
                        _drain_context(execution, tasks, 4242, preserve=True),
                    )
                )
                try:
                    await asyncio.wait_for(handling.wait(), 5.0)
                    with caplog.at_level(logging.WARNING, logger=_SETTLEMENT_LOGGER):
                        assert (
                            await asyncio.wait_for(
                                _reclaim_expired_settlement(ctx, settlement),
                                5.0,
                            )
                            is None
                        ), "a settlement that never finishes must report an expiry"
                    assert not settlement.done(), (
                        "the inner settlement must stay pending during "
                        "the warning check"
                    )
                    _assert_settlement_abandonment_warning(
                        caplog,
                        pid=4242,
                        allowance_s=0.05,
                    )
                    await _assert_abandonment_released(process, tmp_path)
                finally:
                    release.set()
                    settlement.cancel()
                    await asyncio.gather(settlement, return_exceptions=True)

    asyncio.run(run_case())


def test_a_cancellation_during_release_still_propagates() -> None:
    """A release that is cancelled must not swallow the caller's cancellation."""

    async def run_case() -> None:
        """Cancel the release while its capture close is parked."""
        releasing = asyncio.Event()
        parked = asyncio.Event()

        class _SlowSink:
            """A capture accumulator whose cleanup finishes only when told."""

            async def cleanup(self) -> None:
                """Park until the test releases it."""
                releasing.set()
                await parked.wait()

            def close(self) -> None:
                """Accept the synchronous close this path never asks for."""

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast("_SubprocessExecution", typ.cast("object", None)),
            tasks=_owned_tasks((None, None), (typ.cast("object", _SlowSink()), None)),
            pid=None,
        )
        release = asyncio.ensure_future(_release_abandoned_run(ctx))
        try:
            await asyncio.wait_for(releasing.wait(), 5.0)
            release.cancel()
            await asyncio.sleep(0)
            # The capture close is shielded, so the caller's cancellation
            # cannot interrupt it before the test releases the close.
            assert not release.done(), (
                "the shielded capture close must complete before cancellation lands"
            )
            parked.set()
            done, _ = await asyncio.wait({release}, timeout=5.0)
            assert release in done, (
                "the shielded release must finish inside its observation bound"
            )
            assert release.cancelled(), "the release must propagate cancellation"
        finally:
            parked.set()
            if not release.done():
                release.cancel()
            await asyncio.gather(release, return_exceptions=True)
        # Returning cancelled is the whole outcome: the wait above raises only
        # for a cancelled task, so an extra check here would restate it.

    asyncio.run(run_case())


def test_a_cancelled_production_reconcile_releases_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Caller cancellation before the window expires releases the run.

    The reconciliation runs under a shield that waits for its inner task with
    no bound, and a reader that suppresses cancellation keeps that task in the
    consumer gather. The cancellation allowance bounds that wait, and the run
    is abandoned with its real spill removed and its real pipes released while
    the reader stays parked.
    """
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    def _reject_expiry(*_args: object, **_kwargs: object) -> None:
        """Fail the case if the expiry branch is what released the run."""
        msg = "the expiry branch ran; this case must exercise the cancellation one"
        raise AssertionError(msg)

    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._reclaim_expired_settlement",
        _reject_expiry,
    )

    async def run_case() -> None:
        """Cancel the caller early and read what the run left behind."""
        # The holder owns the child, so every step below runs inside it and a
        # failed priming assertion cannot strand the child's sleep.
        async with _spawn_pipe_holder() as process:
            reader, handling, release = _cancel_resistant_reader_task()
            async with _reader_reap_scope(reader, release):
                sink = build_accumulator(policy, stream="stdout", settings=settings)
                assert sink is not None, "the file-backed policy must build a sink"
                await sink.absorb(b"spilled")
                assert await asyncio.to_thread(os.listdir, tmp_path), (
                    "the primed capture must create a spill"
                )
                tasks = _owned_tasks((reader, None), (sink, None))
                # The allowance applies only to the supervised policy; without
                # this the reconciliation is unbounded and the case would hang.
                execution = dc.replace(
                    _execution(policy),
                    process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
                )
                ctx = _CollectionContext(
                    process=process,
                    execution=execution,
                    tasks=tasks,
                    pid=4242,
                )
                reconciliation = asyncio.ensure_future(
                    _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
                )
                # Wait until the reader has absorbed a cancellation: that proves
                # the reconciliation is inside its shielded gather, which is the
                # state this case is about. A sleep would only usually get here.
                await asyncio.wait_for(handling.wait(), 5.0)
                reconciliation.cancel()
                with (
                    caplog.at_level(logging.WARNING, logger=_SETTLEMENT_LOGGER),
                    pytest.raises(asyncio.CancelledError),
                ):
                    await asyncio.wait_for(reconciliation, 5.0)
                assert not reader.done(), (
                    "the inner settlement must stay pending during the warning check"
                )
                _assert_settlement_abandonment_warning(
                    caplog,
                    pid=4242,
                    allowance_s=0.05,
                )
                await _assert_abandonment_released(process, tmp_path)

    asyncio.run(run_case())
