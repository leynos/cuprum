"""Shared helpers for stream abandonment contract tests."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import os
import types
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._capture_decode import _DecodeSettings
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair
    from cuprum.capture_policy import FileBackedCapture

from cuprum._capture_accumulators import build_accumulator
from cuprum._subprocess_stream_run import _settle_group_and_reconcile_consumers
from cuprum._subprocess_stream_settlement import (
    _reconcile_bounded,
)
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.sh import ProcessGroupPolicy
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_contract_support import (
    _await_released,
    _owned_tasks,
    _spawn_pipe_holder,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only

_SETTLEMENT_LOGGER = "cuprum._subprocess_stream_settlement"


def _parked_writer_case() -> tuple[asyncio.Task[None], asyncio.Event, asyncio.Event]:
    """Return a writer parked inside its producer, plus its release and signal."""
    handling = asyncio.Event()
    release = asyncio.Event()

    async def parked_writer() -> None:
        """Park inside the producer, absorbing every cancellation."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                handling.set()

    return asyncio.ensure_future(parked_writer()), handling, release


def _supervised_execution() -> _SubprocessExecution:
    """Return a supervised bundle with no capture and no deadline.

    Returns
    -------
    _SubprocessExecution
        The bundle `_reconcile_bounded` reads for this case.
    """
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            observation=None,
            timeout=None,
            supervises_descendants=True,
            capture_stdout=None,
            capture_stderr=None,
            capture_bytes=False,
        ),
    )


async def _abandon_then_absorb_late_chunk(
    tmp_path: Path,
    policy: FileBackedCapture,
    settings: _DecodeSettings,
) -> list[str]:
    """Abandon a parked reconcile, then hand the capture a late chunk.

    Returns
    -------
    list[str]
        The spill directory's contents afterwards.
    """
    sink = build_accumulator(policy, stream="stdout", settings=settings)
    assert sink is not None, "the file-backed policy must build a sink"
    await sink.absorb(b"small")
    assert await asyncio.to_thread(os.listdir, tmp_path) == [], (
        "the capture must still be in memory when it is abandoned"
    )
    release = asyncio.Event()

    async def parked() -> _DrainPair:
        """Park until released, absorbing every cancellation."""
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        msg = "the released reader owes no capture"
        raise AssertionError(msg)

    reader = asyncio.ensure_future(parked())
    tasks = _owned_tasks((reader, None), (sink, None))
    execution = dc.replace(
        _execution(policy),
        process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
    )
    # A real holder rather than an absent process: the reconcile now settles
    # its readers inside the cleanup window and goes on to release this run's
    # output transports, which needs a process to release from.
    async with _spawn_pipe_holder() as process:
        ctx = _CollectionContext(
            process=process,
            execution=execution,
            tasks=tasks,
            pid=None,
        )
        try:
            drains = await _reconcile_bounded(
                ctx,
                _settle_group_and_reconcile_consumers,
            )
            # The reconcile no longer expires: the drain bounds its own wait,
            # abandons the parked reader inside that window, and reports the
            # run rather than hanging until the outer allowance runs out. The
            # reader still survives the abandonment, which is what the late
            # chunk exercises.
            assert drains is not None, (
                "a reconcile whose reader is abandoned must still report "
                f"the run's drains; got {drains!r}"
            )
            # The reader survives the abandonment and takes one more chunk,
            # exactly as a callback that ignored cancellation would.
            await sink.absorb(b"x" * 4096)
            return typ.cast("list[str]", await asyncio.to_thread(os.listdir, tmp_path))
        finally:
            release.set()
            await _await_released(
                reader,
                sentinel="owes no capture",
                label="reader",
            )
