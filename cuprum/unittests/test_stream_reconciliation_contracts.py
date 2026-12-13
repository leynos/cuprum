"""Expired-reconciliation output contracts.

The production reconciliation is exercised against real readers,
transports, and a primed file-backed capture, and an expired
reconciliation reports the output of a stream that already settled.
"""

from __future__ import annotations

import asyncio
import os
import time
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
    _reconcile_collection_timeout,
    _settled_consumer_payloads,
)
from cuprum._subprocess_stream_post_exit import _WriterCompletion
from cuprum._subprocess_stream_run import (
    _settle_group_and_reconcile_consumers,
)
from cuprum._subprocess_stream_settlement import (
    _reclaim_expired_settlement,
    _reconcile_bounded,
)
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait import _drain_context
from cuprum.capture_policy import FileBackedCapture, FullCapture
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_contract_support import (
    _cancel_resistant_reader,
    _cancel_twice,
    _owned_tasks,
    _RecordedTimeoutError,
    _RecordingTimeout,
    _spawn_pipe_holder,
    _transport_is_closing,
)
from cuprum.unittests._supervisor_review_support import (
    _posix_only,
)


def test_the_production_reconcile_settles_captures_and_transports(
    tmp_path: Path,
) -> None:
    """A twice-cancelled reconcile frees real readers, captures, and transports."""
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)

    async def run_case() -> None:
        """Park the reconcile on real readers, cancel twice, then release."""
        released = asyncio.Event()
        cancelling = asyncio.Event()
        process = await _spawn_pipe_holder()
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        try:
            stdout, stderr = process.stdout, process.stderr
            assert stdout is not None, "the pipe holder must expose stdout"
            assert stderr is not None, "the pipe holder must expose stderr"
            consumers = (
                asyncio.ensure_future(
                    _cancel_resistant_reader(stdout, cancelling, released)
                ),
                asyncio.ensure_future(
                    _cancel_resistant_reader(stderr, cancelling, released)
                ),
            )
            ctx = _CollectionContext(
                process=process,
                execution=_execution(policy),
                tasks=_owned_tasks(consumers, (sink, None)),
                pid=None,
            )
            reconciliation = asyncio.ensure_future(
                _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
            )
            await cancelling.wait()
            await _cancel_twice(reconciliation)
            released.set()
            with pytest.raises(asyncio.CancelledError):
                await reconciliation
            assert all(consumer.done() for consumer in consumers), (
                "every real reader must be settled at return"
            )
            assert _transport_is_closing(process.stdout), (
                "the real stdout transport must be closing at return"
            )
            assert _transport_is_closing(process.stderr), (
                "the real stderr transport must be closing at return"
            )
            assert not await asyncio.to_thread(os.listdir, tmp_path), (
                "the capture spill must be removed at return"
            )
        finally:
            process.kill()
            await process.wait()

    asyncio.run(run_case())


pytestmark = _posix_only


def test_the_production_reconcile_settles_readers_on_twice_cancellation() -> None:
    """A double cancel waits for the production reconcile to settle its work."""

    async def run_case() -> None:
        """Cancel twice while the shielded production reconcile is parked."""
        released = asyncio.Event()
        readers_cancelling = asyncio.Event()
        closed: list[bool] = []

        async def stubborn_reader() -> None:
            """Absorb the first cancellation until the test releases it."""
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                readers_cancelling.set()
                await released.wait()
                raise

        consumers = tuple(asyncio.ensure_future(stubborn_reader()) for _ in range(2))
        process = types.SimpleNamespace(
            close_output_transports=lambda: closed.append(True)
        )
        execution = types.SimpleNamespace(
            timeout=None,
            owns_process_group=False,
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
            observation=None,
        )
        tasks = types.SimpleNamespace(
            consumers=consumers,
            stdin_task=None,
            idle=None,
            captures=(None, None),
            discard_on_cancel=None,
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", process),
            execution=typ.cast("_SubprocessExecution", execution),
            tasks=typ.cast("_RunTaskOwnership", tasks),
            pid=None,
        )
        reconciliation = asyncio.ensure_future(
            _reconcile_bounded(ctx, _settle_group_and_reconcile_consumers)
        )
        await readers_cancelling.wait()
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            "the production reconciliation must wait for its readers"
        )
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await reconciliation
        assert all(consumer.done() for consumer in consumers), (
            "every run-owned reader must be settled at return"
        )
        assert all(consumer.cancelled() for consumer in consumers), (
            "the readers must be cancelled, not left running"
        )
        assert closed, "the output transports must be released at return"

    asyncio.run(run_case())


def test_an_expired_reconciliation_reports_settled_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed stream's text must survive an expired reconciliation."""
    handler = _RecordingTimeout()

    async def expire(*_args: object) -> _DrainPair:
        """Stand in for a reconciliation that never returns its drains."""
        await asyncio.sleep(0)
        return typ.cast("_DrainPair", None)

    async def run_case() -> None:
        """Expire reconciliation with one stream complete and one cancelled."""
        kept = asyncio.ensure_future(
            asyncio.sleep(0, result=types.SimpleNamespace(payload="kept"))
        )
        await kept
        gone = asyncio.ensure_future(asyncio.sleep(3600))
        gone.cancel()
        tasks = typ.cast(
            "_RunTaskOwnership",
            types.SimpleNamespace(consumers=(kept, gone), stdin_task=None),
        )
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(timeout=None),
            ),
            tasks=tasks,
            pid=None,
        )
        with pytest.raises(_RecordedTimeoutError):
            await _reconcile_collection_timeout(
                ctx,
                _CollectionExpiredError(preserve=False),
                expire,
                _CollectionExpiry(preserve=False),
            )
        await asyncio.gather(gone, return_exceptions=True)

    monkeypatch.setattr("cuprum._subprocess_stream_deadline._reconcile_bounded", expire)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_deadline._drain_context",
        lambda *_args, **_kwargs: types.SimpleNamespace(
            captures=(None, None), capture_bytes=False
        ),
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_deadline._handle_stream_timeout",
        handler,
    )
    asyncio.run(run_case())

    assert handler.called, "the timeout handler must have received the expiry"
    assert handler.stdout_text == "kept", (
        f"the settled stdout capture must survive; got {handler.stdout_text!r}"
    )
    assert handler.stderr_text is None, (
        "the cancelled stream must contribute its empty capture; "
        f"got {handler.stderr_text!r}"
    )


def test_a_cancelled_consumer_is_abandoned_within_the_cleanup_window() -> None:
    """A reader that suppresses cancellation cannot hold the run open."""

    async def run_case() -> tuple[bool, asyncio.Task[_DrainPair]]:
        """Cancel the wait, then leave the reader parked past the window."""
        started = asyncio.Event()

        async def consume() -> _DrainPair:
            """Park for ever, ignoring the cancellation the drain sends."""
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.Event().wait()
            msg = "the reader must be cancelled"
            raise AssertionError(msg)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(
                    timeout=None,
                    started_at=0.0,
                    observation=types.SimpleNamespace(
                        monotonic_clock=time.monotonic,
                    ),
                ),
            ),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        task = asyncio.ensure_future(
            _await_consumers_bounded(
                ctx,
                consume,
                _WriterCompletion(finished_at=0.0),
                unproven=False,
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10.0)
        return True, task

    started_at = time.monotonic()
    finished, task = asyncio.run(run_case())
    elapsed = time.monotonic() - started_at

    assert finished, "the cancelled wait must return rather than hang"
    assert elapsed < 10.0, (
        f"the cancelled consumer must be abandoned, not awaited; took {elapsed:.3f}s"
    )
    assert task.done(), "the wait must be settled when the caller receives it"


def test_a_failed_stream_does_not_hide_its_neighbours_capture() -> None:
    """A reader that raised contributes no capture, and is not a failure here.

    The timeout this route reports must still carry the stream that settled;
    a consumer's own failure is reported on the run's normal path, so reading
    it here would replace the caller's timeout with that error.
    """

    async def run_case() -> tuple[str | bytes | None, str | bytes | None]:
        """Settle stdout, then give stderr a failed consumer."""

        async def finished() -> _CapturedDrain:
            """Settle after one turn with the text this stream captured."""
            await asyncio.sleep(0)
            return _CapturedDrain(payload="stdout-text", reached_eof=True)

        async def failing() -> _CapturedDrain:
            """Fail the way a reader whose capture broke would."""
            await asyncio.sleep(0)
            msg = "the reader failed"
            raise RuntimeError(msg)

        stdout_task = asyncio.ensure_future(finished())
        stderr_task = asyncio.ensure_future(failing())
        await stdout_task
        await asyncio.gather(stderr_task, return_exceptions=True)
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(
                    capture_stdout=FullCapture(),
                    capture_stderr=FullCapture(),
                    capture_bytes=False,
                    timeout=None,
                    observation=types.SimpleNamespace(
                        monotonic_clock=time.monotonic,
                    ),
                ),
            ),
            tasks=_owned_tasks((stdout_task, stderr_task)),
            pid=None,
        )
        return await _settled_consumer_payloads(ctx)

    stdout_text, stderr_text = asyncio.run(run_case())

    assert stdout_text == "stdout-text", (
        f"the settled stream must keep its capture; got {stdout_text!r}"
    )
    assert stderr_text is not None, (
        "the failed stream must contribute its policy's empty capture"
    )
    assert not stderr_text, (
        f"the failed stream must contribute its empty capture; got {stderr_text!r}"
    )


def test_a_parked_stream_keeps_its_neighbours_completed_capture() -> None:
    """A reader that suppresses cancellation cannot discard the other stream."""

    async def run_case() -> tuple[str | bytes | None, str | bytes | None]:
        """Settle stdout, then leave stderr parked past the cleanup window."""

        async def finished() -> _CapturedDrain:
            """Settle after one turn with the text this stream captured."""
            await asyncio.sleep(0)
            return _CapturedDrain(payload="stdout-text", reached_eof=True)

        release = asyncio.Event()

        async def parked() -> _CapturedDrain:
            """Ignore cancellation so only the window can end the wait."""
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Absorbing the cancellation is what makes this stream outlast
                # the cleanup window; *release* lets the case end cleanly.
                await release.wait()
            msg = "the parked reader must never settle"
            raise AssertionError(msg)

        stdout_task = asyncio.ensure_future(finished())
        stderr_task = asyncio.ensure_future(parked())
        # Let stdout settle before the collection begins: this case is about a
        # capture that already completed when its neighbour was still parked.
        await stdout_task
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(
                    capture_stdout=FullCapture(),
                    capture_stderr=FullCapture(),
                    capture_bytes=False,
                    timeout=None,
                    observation=types.SimpleNamespace(
                        monotonic_clock=time.monotonic,
                    ),
                ),
            ),
            tasks=_owned_tasks((stdout_task, stderr_task)),
            pid=None,
        )
        collection = asyncio.ensure_future(_settled_consumer_payloads(ctx))
        try:
            # Observe rather than ``wait_for``: a regression must fail here, not
            # hang the case waiting for the cancelled collection to finish.
            done, _ = await asyncio.wait({collection}, timeout=10.0)
            assert collection in done, (
                "the collection must return within its own cleanup window"
            )
            return collection.result()
        finally:
            collection.cancel()
            release.set()
            # A bounded teardown: the regression path leaves a cancelled
            # collection behind, and the case must still fail promptly rather
            # than wait for it.
            await asyncio.wait({collection, stderr_task}, timeout=2.0)

    stdout_text, stderr_text = asyncio.run(run_case())

    assert stdout_text == "stdout-text", (
        f"the settled stream must keep its capture; got {stdout_text!r}"
    )
    assert stderr_text is not None, (
        "the parked stream must contribute its policy's empty capture, not None"
    )
    assert not stderr_text, (
        f"the parked stream must contribute its empty capture; got {stderr_text!r}"
    )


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
