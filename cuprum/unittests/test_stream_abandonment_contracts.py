"""Abandonment contracts for the post-exit settlement.

A settlement abandoned at the cleanup window never reaches its own teardown,
which is the only other place a run's spill files and parent-side output pipes
are closed. These cases pin that the abandonment path releases both, using a
real file-backed capture and real pipes with a reader that never stops.
"""

from __future__ import annotations

import asyncio
import os
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._subprocess_stream_deadline import _CollectionContext
from cuprum._subprocess_stream_run import _settle_group_and_reconcile_consumers
from cuprum._subprocess_stream_settlement import (
    _reclaim_expired_settlement,
    _reconcile_bounded,
    _release_abandoned_run,
)
from cuprum._subprocess_wait import _drain_context
from cuprum.capture_policy import FileBackedCapture
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
    _spawn_pipe_holder,
    _transport_is_closing,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


def _park_a_reader_that_never_stops() -> tuple[
    asyncio.Task[_DrainPair], asyncio.Event, asyncio.Event
]:
    """Return a cancel-resistant reader, its cancel signal, and its release."""
    handling = asyncio.Event()
    release = asyncio.Event()

    async def never_stops() -> _DrainPair:
        """Absorb every cancellation until the case releases it."""
        while not release.is_set():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                handling.set()
        msg = "the released reader owes no capture"
        raise AssertionError(msg)

    return asyncio.ensure_future(never_stops()), handling, release


async def _assert_abandonment_released(
    process: asyncio.subprocess.Process,
    directory: Path,
) -> None:
    """Require both output pipes closed and no spill file left behind."""
    assert _transport_is_closing(process.stdout), (
        "the abandoned run's stdout transport must be released"
    )
    assert _transport_is_closing(process.stderr), (
        "the abandoned run's stderr transport must be released"
    )
    assert not await asyncio.to_thread(os.listdir, directory), (
        "the abandoned run's capture spill must be removed"
    )


def test_an_abandoned_settlement_releases_captures_and_transports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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
        process = await _spawn_pipe_holder()
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        reader, handling, release = _park_a_reader_that_never_stops()
        tasks = _owned_tasks((reader, None), (sink, None))
        execution = _execution(policy)
        ctx = _CollectionContext(
            process=process,
            execution=execution,
            tasks=tasks,
            pid=None,
        )
        try:
            settlement = asyncio.ensure_future(
                _settle_group_and_reconcile_consumers(
                    process,
                    execution,
                    tasks,
                    _drain_context(execution, tasks, None, preserve=True),
                )
            )
            await handling.wait()
            result = await _reclaim_expired_settlement(ctx, settlement)
            assert result is None, (
                "a settlement that never finishes must report an expiry"
            )
            await _assert_abandonment_released(process, tmp_path)
        finally:
            release.set()
            await asyncio.wait({reader}, timeout=2.0)
            process.kill()
            await process.wait()

    asyncio.run(run_case())


def test_a_cancellation_during_release_still_propagates(
    tmp_path: Path,
) -> None:
    """A release that is cancelled must not swallow the caller's cancellation."""

    async def run_case() -> bool:
        """Cancel the release while its first step is parked."""
        releasing = asyncio.Event()
        parked = asyncio.Event()

        class _SlowSink:
            """A capture accumulator whose cleanup never finishes."""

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
        await releasing.wait()
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release
        parked.set()
        return release.cancelled() or release.done()

    assert asyncio.run(run_case()), (
        "the cancellation must end the release rather than continue past it"
    )


def test_an_initial_cancellation_releases_through_the_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled reconciliation releases its run through its own teardown.

    The cancellation reaches the reconcile coroutine, which closes the captures
    and transports in a shielded ``finally`` before the settlement finishes, so
    the cancellation branch itself needs no extra release. This pins that the
    caller's cancellation still returns with a real spill removed and the real
    pipes released, however the settlement is parked.
    """
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    async def run_case() -> None:
        """Cancel the reconciliation while its reader absorbs the request."""
        process = await _spawn_pipe_holder()
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        reader, handling, release = _park_a_reader_that_never_stops()
        tasks = _owned_tasks((reader, None), (sink, None))
        execution = _execution(policy)
        ctx = _CollectionContext(
            process=process,
            execution=execution,
            tasks=tasks,
            pid=None,
        )

        async def reconcile(*_args: object) -> _DrainPair:
            """Park the settlement behind the cancel-resistant reader."""
            return await reader

        try:
            reconciliation = asyncio.ensure_future(_reconcile_bounded(ctx, reconcile))
            await handling.wait()
            reconciliation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reconciliation
            await _assert_abandonment_released(process, tmp_path)
        finally:
            release.set()
            await asyncio.wait({reader}, timeout=2.0)
            process.kill()
            await process.wait()

    asyncio.run(run_case())
