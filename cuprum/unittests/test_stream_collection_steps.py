"""Preserve writer, settlement and finalization effects through collection."""

from __future__ import annotations

import asyncio
import time
import types
import typing as typ
from unittest import mock

import pytest

from cuprum import _subprocess_stream_run as collection
from cuprum._stream_drain_finish import _CapturedDrain
from cuprum._subprocess_stream_run import (
    _settle_cleanup_and_collect_with_timeout_reconciliation as collect_after_cleanup,
)
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_contract_support import _empty_tasks, _owned_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._stream_capture_finalize import _LateIoFinalization
    from cuprum._subprocess_execution import _SubprocessExecution


@pytest.mark.parametrize("held", [False, True])
def test_collection_settles_writer_and_preserves_stream_slots(held: bool) -> None:
    """Both writer policies await the producer before returning decoded drains."""

    async def drive() -> None:
        """Exercise the complete consumer sequence with real asyncio tasks."""
        written = asyncio.Event()
        stdout = _CapturedDrain(payload="stdout")
        stderr = _CapturedDrain(payload="stderr")

        async def writer() -> None:
            """Publish completion after a scheduling point."""
            await asyncio.sleep(0)
            written.set()

        writer_task = asyncio.create_task(writer())
        stdout_task = asyncio.create_task(asyncio.sleep(0, result=stdout))
        stderr_task = asyncio.create_task(asyncio.sleep(0, result=stderr))
        tasks = _owned_tasks((stdout_task, stderr_task), stdin_task=writer_task)
        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                idle=None,
                supervises_descendants=held,
                capture_stdout=None,
                capture_stderr=None,
                capture_bytes=False,
                observation=None,
            ),
        )
        try:
            result = await collection._await_stream_consumers(
                execution, tasks, 4242, unproven=held
            )
            assert written.is_set(), "collection must await the producer's completion"
            assert result == (stdout, stderr), (
                f"stream identity and ordering must survive: {result!r}"
            )
        finally:
            await asyncio.gather(
                writer_task, stdout_task, stderr_task, return_exceptions=True
            )

    asyncio.run(drive())


@pytest.mark.parametrize("timed_out", [False, True])
def test_collection_settles_cleanup_and_finalizes_both_paths(timed_out: bool) -> None:
    """Collection and timeout recovery both finalize after supervised settlement."""

    async def drive() -> None:
        """Require async side effects before the collection can complete."""
        settled = asyncio.Event()
        finalized = asyncio.Event()
        drains = (_CapturedDrain(), _CapturedDrain())
        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(
                supervises_descendants=True,
                observation=types.SimpleNamespace(monotonic_clock=time.monotonic),
            ),
        )
        ctx = _CollectionContext(
            typ.cast("asyncio.subprocess.Process", object()),
            execution,
            _empty_tasks(),
            4242,
        )

        async def settle(_process: object, *, clock: cabc.Callable[[], float]) -> None:
            """Complete cleanup before any output collection begins."""
            assert clock is time.monotonic, "settlement must receive the run clock"
            await asyncio.sleep(0)
            settled.set()

        async def collect(*_args: object, **_kwargs: object) -> object:
            """Fail if the renamed orchestrator bypassed cleanup."""
            assert settled.is_set(), "supervised cleanup must precede collection"
            await asyncio.sleep(0)
            if timed_out:
                raise TimeoutError
            return drains

        async def finalize(request: _LateIoFinalization) -> None:
            """Expose finalization as an awaited, observable side effect."""
            await asyncio.sleep(0)
            assert request.drains == drains, (
                "both routes must finalize their actual drains"
            )
            finalized.set()

        with (
            mock.patch.object(collection, "settle_supervised_cleanup", settle),
            mock.patch.object(collection, "supervised_view", return_value=None),
            mock.patch.object(collection, "_await_consumers_bounded", collect),
            mock.patch.object(
                collection,
                "_reconcile_collection_timeout",
                mock.AsyncMock(return_value=drains),
            ) as reconcile,
            mock.patch.object(
                collection, "_finalize_captures_and_raise_if_io_finished_late", finalize
            ),
        ):
            result = await collect_after_cleanup(ctx)
        assert finalized.is_set(), (
            "finalization must complete before collection returns"
        )
        assert result == drains, "the finalized collection drains must survive"
        assert reconcile.await_count == int(timed_out), (
            "only collection expiry must reconcile the timeout"
        )

    asyncio.run(drive())
