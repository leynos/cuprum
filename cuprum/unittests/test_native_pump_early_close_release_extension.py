"""The Rust backend releases a producer whose consumer exits early.

This is the reported regression from issue #822. With the Rust wheel
installed, the continuing-producer pipeline used to run until its own timeout,
because the native transfer loop never released the producer. It must now
settle well inside that deadline, exactly as the Python backend does.

The module is extension-gated: without the compiled wheel the scenario cannot
run, so it is named in ``EXTENSION_TEST_TARGETS`` and skips under an ordinary
``make test``. The shared window's own outcome and release are pinned without
the extension in ``test_native_pump_early_close_release.py``.
"""

from __future__ import annotations

import asyncio
import sys
import typing as typ

import pytest

from cuprum import ScopeConfig, scoped
from cuprum._backend import StreamBackend, _check_rust_available, get_stream_backend
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump
from tests.helpers.catalogue import early_close_pipeline

if typ.TYPE_CHECKING:
    from cuprum.sh import PipelineResult

# A released producer settles in well under a second; half this watchdog still
# fails a hop that waits for the producer instead of releasing its reader.
_WATCHDOG_S = 10.0


@pytest.mark.skipif(
    sys.platform != "linux",
    reason="the native pump is Unix-only and the splice path is Linux-only",
)
def test_a_native_hop_settles_a_continuing_producer() -> None:
    """The Rust backend settles a producer whose consumer exits early.

    Selecting the Rust backend is necessary but not sufficient: a hop may still
    decline to Python on a descriptor seam and satisfy a timing-only check. The
    pump events are recorded so the test fails unless a native hand-off was
    actually submitted.
    """
    _check_rust_available.cache_clear()
    get_stream_backend.cache_clear()
    if not _check_rust_available():
        pytest.skip("Rust extension is not installed")

    pipeline, allowlist = early_close_pipeline()
    events: list[PumpEvent] = []

    async def run_under_watchdog() -> PipelineResult:
        """Run the pipeline without a deadline, bounded only by the watchdog."""
        async with asyncio.timeout(_WATCHDOG_S):
            return await pipeline.run()

    with scoped(ScopeConfig(allowlist=allowlist)):
        active_backend = get_stream_backend()
        assert active_backend is StreamBackend.RUST, (
            "the regression requires AUTO to resolve to Rust"
        )
        with observe_pump(events.append):
            result = asyncio.run(run_under_watchdog())

    submitted = [
        event
        for event in events
        if event.phase == "handoff"
        and event.outcome is RustPumpHandoffOutcome.SUBMITTED
    ]
    assert submitted, (
        "the regression requires the hop to submit native pumping, but no "
        "SUBMITTED hand-off was observed"
    )
    assert result.stages[0].exit_code == 42, (
        "the released producer must exit with its broken-pipe status, got "
        f"{result.stages[0].exit_code}"
    )
    assert result.stages[1].exit_code == 0, (
        f"the early consumer must exit cleanly, got {result.stages[1].exit_code}"
    )
    assert result.ok is False, (
        "a released producer's failure must make the pipeline report failure"
    )
    assert result.failure_index == 0, (
        f"the producer must be the first failing stage, got {result.failure_index}"
    )
    assert result.stdout == "done", (
        f"the early consumer should still print its result, got {result.stdout!r}"
    )
