"""Cancelled reconciliation and settled-neighbour capture contracts."""

from __future__ import annotations

import asyncio
import time
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_recovery import _cancel_and_collect_settled_payloads
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait_types import (
    _CollectionContext,
)
from cuprum.capture_policy import FullCapture
from cuprum.unittests._stream_contract_support import (
    _await_ready_or_done,
    _await_released,
    _owned_tasks,
)

_READER_READY_S = 5.0
_ABANDON_OBSERVATION_S = 10.0


def _reader_context() -> _CollectionContext:
    """Build a real-clock drain with no command deadline."""
    return _CollectionContext(
        process=typ.cast("asyncio.subprocess.Process", None),
        execution=typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                line_activity=None,
                on_line=None,
                supervises_descendants=False,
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

        ctx = _reader_context()
        task = asyncio.ensure_future(
            _await_consumers_bounded(
                ctx,
                consume,
                _WriterCompletion(finished_at=0.0),
                unproven=False,
            )
        )
        try:
            await _await_ready_or_done(
                started,
                task,
                timeout=_READER_READY_S,
                label="the reader",
            )
            task.cancel()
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
            await _await_released(task, sentinel=None, label="drain")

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
                    line_activity=None,
                    on_line=None,
                    supervises_descendants=False,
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
                line_activity=None,
                on_line=None,
                supervises_descendants=False,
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
