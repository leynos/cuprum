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
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
    _reconcile_collection_timeout,
)
from cuprum._subprocess_stream_run import (
    _settle_group_and_reconcile_consumers,
)
from cuprum._subprocess_stream_settlement import (
    _reconcile_bounded,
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
from cuprum.unittests._supervisor_review_support import (
    _linux_only,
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


pytestmark = _linux_only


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
