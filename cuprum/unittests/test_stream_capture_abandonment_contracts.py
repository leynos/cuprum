"""Capture release contracts during and after abandonment."""

from __future__ import annotations

import asyncio
import logging
import os
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._capture_file import _FileAccumulator

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum._subprocess_stream_settlement import (
    _release_abandoned_run,
)
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.capture_policy import FileBackedCapture
from cuprum.unittests._startup_abandon_support import _execution
from cuprum.unittests._stream_abandonment_support import (
    _abandon_then_absorb_late_chunk,
)
from cuprum.unittests._stream_contract_support import (
    _owned_tasks,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only

_SETTLEMENT_LOGGER = "cuprum._subprocess_stream_settlement"


def test_cancelling_during_the_close_still_removes_the_spill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation mid-close must not leave the spill file behind.

    A spill handle marks itself closed before it awaits the file close, so a
    cancellation landing inside that await would skip the unlink and leave a
    retry that is already a no-op. The underlying file close is parked after
    the handle has set ``closed``, so the cancellation provably lands in that
    window rather than before the close claims the handle.
    """
    import threading

    entered = threading.Event()
    gate = threading.Event()
    policy = FileBackedCapture(spill_threshold_bytes=None, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)

    async def run_case() -> list[str]:
        """Cancel the release mid-close and report what remains."""
        sink = build_accumulator(policy, stream="stdout", settings=settings)
        assert sink is not None, "the file-backed policy must build a sink"
        await sink.absorb(b"spilled")
        assert await asyncio.to_thread(os.listdir, tmp_path), (
            "the primed capture must create a spill"
        )
        handle = typ.cast("_FileAccumulator", sink)._handle
        assert handle is not None, "the primed capture must publish a spill handle"
        real_close = handle.file.close

        def parked_close() -> None:
            """Signal that the file close is parked, wait, then close."""
            entered.set()
            gate.wait()
            real_close()

        monkeypatch.setattr(handle.file, "close", parked_close)
        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=_execution(policy),
            tasks=_owned_tasks((None, None), (sink, None)),
            pid=None,
        )
        release = asyncio.ensure_future(_release_abandoned_run(ctx))
        try:
            try:
                entered_in_time = await asyncio.to_thread(entered.wait, 5.0)
                assert entered_in_time, "the underlying file close must be reached"
                assert handle.closed, (
                    "the cancellation must land after the close has claimed the handle"
                )
                release.cancel()
                await asyncio.sleep(0)
            finally:
                gate.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(release, 5.0)
            return typ.cast(
                "list[str]",
                await asyncio.to_thread(os.listdir, tmp_path),
            )
        finally:
            if not release.done():
                release.cancel()
            await asyncio.gather(release, return_exceptions=True)

    assert asyncio.run(run_case()) == [], (
        "a cancellation during the close must still remove the spill"
    )


def test_an_abandoned_runs_late_chunk_creates_no_spill_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation-resistant reader's later chunk creates no spill file.

    The reader returns from its callback after the run was abandoned and
    absorbs one more chunk. If that chunk crosses the spill threshold the file
    would have no owner and outlive the run, so the abandonment release and the
    chunk must not between them leave anything behind. This drives the
    production abandonment path rather than the accumulator alone.
    """
    policy = FileBackedCapture(spill_threshold_bytes=8, directory=tmp_path)
    settings = _DecodeSettings("utf-8", "strict", capture_bytes=False)
    monkeypatch.setattr(
        "cuprum._subprocess_stream_settlement._INCOMPLETE_CLEANUP_DRAIN_S",
        0.05,
    )

    assert (
        asyncio.run(_abandon_then_absorb_late_chunk(tmp_path, policy, settings)) == []
    ), "a chunk absorbed after abandonment must not create a spill file"


def test_a_failed_release_step_is_reported_at_warning_with_its_pid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A release failure is recorded at WARNING with the step, pid, and error."""
    from cuprum._subprocess_stream_release import _run_release

    error = OSError("close failed")

    async def failing() -> None:
        """Raise the release failure after yielding once."""
        await asyncio.sleep(0)
        raise error

    async def run_case() -> None:
        """Run one failing release step under the named failure."""
        await _run_release("capture finalization", 4_000_011, failing)

    with caplog.at_level(
        logging.WARNING,
        logger="cuprum._subprocess_stream_release",
    ):
        asyncio.run(run_case())

    records = [
        record
        for record in caplog.records
        if record.name == "cuprum._subprocess_stream_release"
    ]
    assert records, "a failed release step must produce a warning record"
    assert records[0].levelno == logging.WARNING, (
        f"the release failure must log at WARNING; got level {records[0].levelno}"
    )
    message = records[0].getMessage()
    assert "capture finalization" in message, (
        f"the record must name the failed step; got {message!r}"
    )
    assert "4000011" in message, f"the record must name the run's pid; got {message!r}"
    assert "OSError" in message, f"the record must name the error type; got {message!r}"
    assert records[0].exc_info is not None, (
        "the warning must keep the traceback for the failure"
    )
