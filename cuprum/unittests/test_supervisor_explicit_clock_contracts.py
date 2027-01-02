"""Explicit deadline clocks and typed writer-completion access contracts."""

from __future__ import annotations

import asyncio

import pytest

from cuprum._stream_late_io import _writer_own_completion
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_task_outcomes import _StdinWriterLog
from cuprum._supervisor_errors import _FORCED_EXIT_WAIT_S
from cuprum._supervisor_teardown import _escalation_wait
from cuprum.unittests._stream_contract_support import _owned_tasks


@pytest.mark.parametrize(
    ("deadline", "now", "expected"),
    [
        (None, 400.0, _FORCED_EXIT_WAIT_S),
        (10.0, 9.75, min(0.25, _FORCED_EXIT_WAIT_S)),
        (10.0, 11.0, 0.0),
    ],
)
def test_escalation_wait_uses_the_supplied_clock_without_a_loop(
    deadline: float | None,
    now: float,
    expected: float,
) -> None:
    """The selected wait is capped by the caller's explicit remaining budget."""
    actual = _escalation_wait(deadline, clock=lambda: now)
    assert actual == pytest.approx(expected), (
        f"clock {now} must bound deadline {deadline}: {actual}"
    )


@pytest.mark.parametrize("state", ["absent", "pending", "cancelled", "complete"])
def test_writer_completion_reads_the_typed_task_and_preserves_zero(state: str) -> None:
    """An active or cancelled writer cannot reuse a recorded completion instant."""

    async def drive() -> None:
        """Construct real writer task states against one explicit task record."""
        release = asyncio.Event()
        task = asyncio.create_task(release.wait())
        log = _StdinWriterLog(completed_at=0.0)
        tasks = _owned_tasks(
            (None, None), stdin_task=None if state == "absent" else task, stdin_log=log
        )
        try:
            if state == "cancelled":
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif state == "complete":
                release.set()
                await task
            else:
                await asyncio.sleep(0)
            result = _writer_own_completion(_WriterCompletion(tasks=tasks))
            if state in {"absent", "complete"}:
                assert result == pytest.approx(0.0), (
                    f"a valid zero completion must survive {state}: {result!r}"
                )
            else:
                assert result is None, (
                    f"a {state} writer must stay unfinished: {result!r}"
                )
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(drive())


def test_writer_completion_without_task_ownership_is_unknown() -> None:
    """An absent ownership record cannot establish a writer completion."""
    assert _writer_own_completion(_WriterCompletion()) is None, (
        "no owner must mean no completion evidence"
    )
