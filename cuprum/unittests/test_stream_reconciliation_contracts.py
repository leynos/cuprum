"""Expired-reconciliation output contracts.

The production reconciliation is exercised against real readers,
transports, and a primed file-backed capture, and an expired
reconciliation reports the output of a stream that already settled.
"""

from __future__ import annotations

import asyncio
import os
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._subprocess_stream_reconcile import (
    _CollectionTimeout,
    _reconcile_collection_timeout,
    _reconcile_policy,
)
from cuprum._subprocess_stream_run import (
    _settle_group_and_reconcile_consumers,
)
from cuprum._subprocess_stream_settlement import (
    _reconcile_bounded,
)
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
)
from cuprum.capture_policy import FileBackedCapture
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
                    monotonic_clock=lambda: 106.5,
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
