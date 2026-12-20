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
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_reconcile import (
    _CollectionTimeout,
    _reconcile_collection_timeout,
    _reconcile_policy,
)
from cuprum._subprocess_stream_recovery import _cancel_and_collect_settled_payloads
from cuprum._subprocess_stream_run import (
    _settle_group_and_reconcile_consumers,
)
from cuprum._subprocess_stream_settlement import (
    _reconcile_bounded,
)
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
)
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

_READER_READY_S = 5.0
_ABANDON_OBSERVATION_S = 10.0


async def _wait_for_readers_to_cancel(
    reconciliation: asyncio.Task[typ.Any],
    cancelling: asyncio.Event,
) -> None:
    """Require reader cancellation to start before *reconciliation* returns."""
    ready = asyncio.ensure_future(cancelling.wait())
    try:
        done, _ = await asyncio.wait(
            {ready, reconciliation},
            timeout=_READER_READY_S,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if not ready.done():
            ready.cancel()
        await asyncio.gather(ready, return_exceptions=True)
    assert ready in done, (
        "the readers must start cancelling before the reconciliation returns "
        f"or the {_READER_READY_S}s bound expires; done={done!r}"
    )
    assert reconciliation not in done, (
        "the reconciliation must wait for its readers rather than finishing "
        "before their cancellation starts"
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
        # The holder owns the child, so the guard starts at the spawn: a
        # failure while priming the capture cannot leave the child running.
        async with _spawn_pipe_holder() as process:
            sink = build_accumulator(policy, stream="stdout", settings=settings)
            assert sink is not None, "the file-backed policy must build a sink"
            await sink.absorb(b"spilled")
            assert await asyncio.to_thread(os.listdir, tmp_path), (
                "the primed capture must create a spill"
            )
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
            try:
                await _wait_for_readers_to_cancel(reconciliation, cancelling)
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
                # Released on every path, including a failed observation:
                # otherwise both readers stay parked and `asyncio.run` hangs
                # cancelling them instead of reporting the failure. `Event.set`
                # is idempotent.
                released.set()
                if not reconciliation.done():
                    reconciliation.cancel()
                await asyncio.gather(
                    reconciliation,
                    *consumers,
                    return_exceptions=True,
                )

    asyncio.run(run_case())


pytestmark = _posix_only


def _settlement_ctx(
    consumers: tuple[asyncio.Task[typ.Any], ...],
    closed: list[bool],
) -> _CollectionContext:
    """Build the collection context the production reconcile runs against."""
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
    return _CollectionContext(
        process=typ.cast(
            "asyncio.subprocess.Process",
            types.SimpleNamespace(close_output_transports=lambda: closed.append(True)),
        ),
        execution=typ.cast("_SubprocessExecution", execution),
        tasks=typ.cast("_RunTaskOwnership", tasks),
        pid=None,
    )


async def _cancel_twice_and_release(
    reconciliation: asyncio.Task[typ.Any],
    consumers: tuple[asyncio.Task[typ.Any], ...],
    *,
    readers_cancelling: asyncio.Event,
    released: asyncio.Event,
) -> None:
    """Cancel the reconcile twice, prove the readers are parked, then release."""
    await _wait_for_readers_to_cancel(reconciliation, readers_cancelling)
    for _ in range(2):
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            "the production reconciliation must wait for its readers"
        )
        assert not any(consumer.done() for consumer in consumers), (
            "a cancellation must not end a reader the case has not released; "
            "the outer wait alone does not prove the readers are still parked"
        )
    released.set()
    with pytest.raises(asyncio.CancelledError):
        await reconciliation


def test_the_production_reconcile_settles_readers_on_twice_cancellation() -> None:
    """A double cancel waits for the production reconcile to settle its work."""

    async def run_case() -> None:
        """Cancel twice while the shielded production reconcile is parked."""
        released = asyncio.Event()
        readers_cancelling = asyncio.Event()
        closed: list[bool] = []

        async def stubborn_reader() -> None:
            """Absorb every cancellation until the test releases it."""
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                readers_cancelling.set()
                while not released.is_set():
                    try:
                        await released.wait()
                    except asyncio.CancelledError:
                        continue
                raise

        consumers = tuple(asyncio.ensure_future(stubborn_reader()) for _ in range(2))
        reconciliation = asyncio.ensure_future(
            _reconcile_bounded(
                _settlement_ctx(consumers, closed),
                _settle_group_and_reconcile_consumers,
            )
        )
        try:
            await _cancel_twice_and_release(
                reconciliation,
                consumers,
                readers_cancelling=readers_cancelling,
                released=released,
            )
            # Asserted before the teardown gather: the gather settles the
            # readers itself, so checking after it would pass for a reconcile
            # that returned before they settled.
            assert all(consumer.done() for consumer in consumers), (
                "every run-owned reader must be settled at return"
            )
            assert all(consumer.cancelled() for consumer in consumers), (
                "the readers must be cancelled, not left running"
            )
            assert closed, "the output transports must be released at return"
        finally:
            # A failed assertion must not strand a parked reader past the case.
            released.set()
            reconciliation.cancel()
            await asyncio.gather(reconciliation, *consumers, return_exceptions=True)

    asyncio.run(run_case())


async def _expire_reconcile(*_args: object) -> _DrainPair:
    """Stand in for a reconciliation that never returns its drains."""
    await asyncio.sleep(0)
    return typ.cast("_DrainPair", None)


async def _expire_with_settled_capture() -> None:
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
            types.SimpleNamespace(
                timeout=None,
                # The bounded settlement, and so the recovery this case
                # exercises, is the supervised route's.
                supervises_descendants=True,
                capture_stdout=None,
                capture_stderr=None,
                capture_bytes=False,
                observation=types.SimpleNamespace(
                    started_pid=None,
                    emit=lambda _phase, _details: None,
                ),
            ),
        ),
        tasks=tasks,
        pid=None,
        exited_at=106.5,
    )
    with pytest.raises(_RecordedTimeoutError):
        await _reconcile_collection_timeout(
            ctx,
            _expire_reconcile,
            _CollectionTimeout(
                exc=_CollectionExpiredError(preserve=False),
                expiry=_CollectionExpiry(preserve=False),
                policy=_reconcile_policy(ctx.execution),
            ),
        )
    await asyncio.gather(gone, return_exceptions=True)


def test_an_expired_reconciliation_reports_settled_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed stream's text must survive an expired reconciliation."""
    handler = _RecordingTimeout()
    # The recovery module owns `_drain_context`'s binding for the settled-payload
    # read, so this is the one its `_cancel_and_collect_settled_payloads` resolves.
    monkeypatch.setattr(
        "cuprum._subprocess_stream_reconcile._reconcile_bounded",
        _expire_reconcile,
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_recovery._drain_context",
        lambda *_args, **_kwargs: types.SimpleNamespace(
            captures=(None, None), capture_bytes=False
        ),
    )
    monkeypatch.setattr(
        "cuprum._subprocess_stream_reconcile._handle_stream_timeout",
        handler,
    )
    asyncio.run(_expire_with_settled_capture())

    assert handler.called, "the timeout handler must have received the expiry"
    assert handler.stdout_text == "kept", (
        f"the settled stdout capture must survive; got {handler.stdout_text!r}"
    )
    assert handler.stderr_text is None, (
        "the cancelled stream must contribute its empty capture; "
        f"got {handler.stderr_text!r}"
    )
    assert handler.exited_at == pytest.approx(106.5), (
        f"the recorded exit time must survive reconciliation; got {handler.exited_at!r}"
    )


def test_a_cancelled_consumer_is_abandoned_within_the_cleanup_window() -> None:
    """A reader that suppresses cancellation cannot hold the run open."""

    async def run_case() -> tuple[bool, asyncio.Task[_DrainPair]]:
        """Cancel the wait, then leave the reader parked past the window."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def consume() -> _DrainPair:
            """Park until released, ignoring the cancellation the drain sends."""
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return typ.cast("_DrainPair", None)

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
        try:
            done, _ = await asyncio.wait(
                {task},
                timeout=_ABANDON_OBSERVATION_S,
            )
            assert task in done, (
                "the drain must finish after the first cancellation; it stayed "
                f"pending past {_ABANDON_OBSERVATION_S}s"
            )
            with pytest.raises(asyncio.CancelledError):
                task.result()
            return True, task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    started_at = time.monotonic()
    finished, task = asyncio.run(run_case())
    elapsed = time.monotonic() - started_at

    assert finished, "the cancelled wait must return rather than hang"
    assert elapsed < _ABANDON_OBSERVATION_S, (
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
        return _cancel_and_collect_settled_payloads(ctx)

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


async def _finished_with_text() -> _CapturedDrain:
    """Settle after one turn with the text this stream captured."""
    await asyncio.sleep(0)
    return _CapturedDrain(payload="stdout-text", reached_eof=True)


async def _parked_until(release: asyncio.Event) -> _CapturedDrain:
    """Ignore cancellation so only the window can end the wait.

    Release settles the reader with the capture it recorded, so the case can
    retrieve an outcome rather than a deliberate assertion failure. What the
    case proves is the *other* stream's survival.

    Returns
    -------
    _CapturedDrain
        The empty capture this stream contributes once released.
    """
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        # Absorbing the cancellation is what makes this stream outlast the
        # cleanup window; *release* lets the case end cleanly.
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
    return _CapturedDrain(payload="", reached_eof=False)


def _capture_ctx(consumers: tuple[asyncio.Task[typ.Any], ...]) -> _CollectionContext:
    """Build a capturing collection context over *consumers*."""
    return _CollectionContext(
        process=typ.cast("asyncio.subprocess.Process", None),
        execution=typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                capture_stdout=FullCapture(),
                capture_stderr=FullCapture(),
                capture_bytes=False,
                timeout=None,
                observation=types.SimpleNamespace(monotonic_clock=time.monotonic),
            ),
        ),
        tasks=_owned_tasks(consumers),
        pid=None,
    )


async def _read_settled_task(
    ctx: _CollectionContext,
) -> tuple[str | bytes | None, str | bytes | None]:
    """Read the settled payloads in a task, as the expiry route does."""
    # Yield once so the task is observably a task, not an inline call.
    await asyncio.sleep(0)
    return _cancel_and_collect_settled_payloads(ctx)


async def _release_parked(
    collection: asyncio.Task[typ.Any],
    stderr_task: asyncio.Task[typ.Any],
    release: asyncio.Event,
) -> None:
    """Release and join both tasks, so neither outlives the case."""
    collection.cancel()
    # Release first, then cancel the parked reader: it absorbs a cancellation
    # by waiting for this event, so setting it before the cancel is what lets
    # the reader finish in the bounded join below.
    release.set()
    stderr_task.cancel()
    await asyncio.wait({collection, stderr_task}, timeout=5.0)
    done = {task for task in (collection, stderr_task) if task.done()}
    assert len(done) == 2, (
        "both the collection and the parked reader must settle once released; "
        f"settled {sorted(task.get_name() for task in done)}"
    )
    await asyncio.gather(collection, stderr_task, return_exceptions=True)


def test_a_parked_stream_keeps_its_neighbours_completed_capture() -> None:
    """A reader that suppresses cancellation cannot discard the other stream."""

    async def run_case() -> tuple[str | bytes | None, str | bytes | None]:
        """Settle stdout, then leave stderr parked past the cleanup window."""
        release = asyncio.Event()
        stdout_task = asyncio.ensure_future(_finished_with_text())
        stderr_task = asyncio.ensure_future(_parked_until(release))
        # Let stdout settle before the collection begins: this case is about a
        # capture that already completed when its neighbour was still parked.
        await stdout_task
        ctx = _capture_ctx((stdout_task, stderr_task))
        collection = asyncio.ensure_future(_read_settled_task(ctx))
        try:
            # Observe rather than ``wait_for``: a regression must fail here, not
            # hang the case waiting for the cancelled collection to finish.
            done, _ = await asyncio.wait({collection}, timeout=10.0)
            assert collection in done, (
                "the collection must return within its own cleanup window"
            )
            return collection.result()
        finally:
            await _release_parked(collection, stderr_task, release)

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
