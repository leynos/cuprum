"""Bound the settlement of variable synchronous callback task shapes."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import time
import typing as typ

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cuprum import _sync_callback_loop as callback_loop
from cuprum import _sync_callbacks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SETTLE_WINDOW_S = 0.02
_SETTLE_MARGIN_S = 0.05
_CALLBACK_STARTUP_S = 0.5
_CALLBACK_CASES = st.lists(
    st.tuples(st.booleans(), st.booleans(), st.booleans()),
    min_size=0,
    max_size=5,
)


@dc.dataclass(slots=True)
class _ShutdownOutcome:
    """Evidence from one generated callback settlement run."""

    elapsed: float
    tracked: set[asyncio.Future[None]]
    owned: list[asyncio.Task[object]]
    cancellation_seen: list[bool]
    reports: list[dict[str, object]]
    callback_errors: list[RuntimeError | None]


class _CallbackBatch:
    """Coordinate generated callback tasks and their cancellation release."""

    def __init__(self, cases: list[tuple[bool, bool, bool]]) -> None:
        """Create one gate and cancellation record for each callback case."""
        self.cases = cases
        self.released = asyncio.Event()
        self.ready = [asyncio.Event() for _case in cases]
        self.cancellation_seen = [False for _case in cases]
        self.callback_errors = [
            RuntimeError(f"late callback failure {index}") if late_error else None
            for index, (_suppress, late_error, _nested) in enumerate(cases)
        ]
        self.owned: list[asyncio.Task[object]] = []

    async def _parked(self, index: int, *, suppress: bool) -> None:
        """Wait for cancellation, optionally ignoring it until release."""
        self.ready[index].set()
        while not self.released.is_set():
            try:
                await self.released.wait()
            except asyncio.CancelledError:
                if self._should_ignore_cancellation(index, suppress):
                    continue
                raise
        error = self.callback_errors[index]
        if error is not None and self.cancellation_seen[index]:
            raise error from None

    def _should_ignore_cancellation(self, index: int, suppress: bool) -> bool:
        """Record cancellation and raise an immediate modelled callback error."""
        self.cancellation_seen[index] = True
        error = self.callback_errors[index]
        if error is not None and not suppress:
            raise error from None
        return suppress

    async def _callback(self, index: int, case: tuple[bool, bool, bool]) -> None:
        """Run the selected wait directly or through a child task."""
        suppress, _late_error, nested = case
        work = self._parked(index, suppress=suppress)
        if nested:
            child = asyncio.create_task(work)
            self.owned.append(typ.cast("asyncio.Task[object]", child))
            await child
        else:
            await work

    async def start(self, scope: _sync_callbacks._CallbackScope) -> None:
        """Start each callback wrapper and wait until all work is parked."""
        for index, case in enumerate(self.cases):
            wrapper = asyncio.create_task(
                _sync_callbacks._await_sync_callback(
                    self._callback(index, case),
                    scope=scope,
                )
            )
            self.owned.append(typ.cast("asyncio.Task[object]", wrapper))
        async with asyncio.timeout(_CALLBACK_STARTUP_S):
            await asyncio.gather(*(event.wait() for event in self.ready))

    async def release_and_reap(self, *, cancel_pending: bool = True) -> None:
        """Release cancellation-resistant workers and retrieve every outcome."""
        self.released.set()
        if cancel_pending:
            for task in self.owned:
                if not task.done():
                    task.cancel()
        if self.owned:
            await asyncio.gather(*self.owned, return_exceptions=True)
        await asyncio.sleep(0)


def _exception_handler(reports: list[dict[str, object]]) -> cabc.Callable[..., None]:
    """Return a loop handler that retains each report for exact counting."""
    return lambda _loop, context: reports.append(context)


class _WarningHandler(logging.Handler):
    """Collect shutdown warnings without a fixture-scoped test dependency."""

    def __init__(self) -> None:
        """Start with no records."""
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Retain each warning for the property assertion."""
        self.records.append(record)


async def _drive_batch(cases: list[tuple[bool, bool, bool]]) -> _ShutdownOutcome:
    """Cancel one generated batch and return bounded settlement evidence."""
    reports: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(_exception_handler(reports))
    batch = _CallbackBatch(cases)
    tracked: set[asyncio.Future[None]] = set()
    with _sync_callbacks._callback_scope() as scope:
        tracked = scope.tasks
        try:
            await batch.start(scope)
            pending_before = asyncio.all_tasks() - {asyncio.current_task()}
            started_at = time.monotonic()
            result = await callback_loop._settle_callbacks(
                set(tracked),
                deadline=asyncio.get_running_loop().time() + _SETTLE_WINDOW_S,
            )
            callback_loop._report_settlement(result, _SETTLE_WINDOW_S)
            elapsed = time.monotonic() - started_at
            assert all(task.cancelling() > 0 for task in pending_before), (
                "shutdown must request cancellation for every live callback layer"
            )
            assert all(batch.cancellation_seen), (
                "every callback worker must observe its cancellation request"
            )
            await batch.release_and_reap(cancel_pending=False)
            return _ShutdownOutcome(
                elapsed,
                tracked,
                batch.owned,
                batch.cancellation_seen,
                reports,
                batch.callback_errors,
            )
        finally:
            await batch.release_and_reap()


def _assert_batch_outcome(
    cases: list[tuple[bool, bool, bool]],
    outcome: _ShutdownOutcome,
    warning_records: list[logging.LogRecord],
) -> None:
    """Check shared bound, warning, exact late errors and tracking cleanup."""
    assert outcome.elapsed <= _SETTLE_WINDOW_S + _SETTLE_MARGIN_S, (
        "callback settlement must return within its shared allowance plus margin; "
        f"elapsed={outcome.elapsed:.3f}s"
    )
    if any(suppress for suppress, _error, _nested in cases):
        warning_records = [
            record
            for record in warning_records
            if record.name == "cuprum._sync_callbacks"
            and "abandoned pending tasks" in record.getMessage()
        ]
        assert len(warning_records) == 1, (
            "one shared shutdown window must emit one abandonment warning; "
            f"records={warning_records!r}"
        )
    expected_errors = [error for error in outcome.callback_errors if error is not None]
    for error in expected_errors:
        reports_for_error = [
            context for context in outcome.reports if context.get("exception") is error
        ]
        assert len(reports_for_error) == 1, (
            "each callback failure must be reported once across shutdown and "
            f"retrieval; error={error!r}, reports={reports_for_error!r}"
        )
    assert len(outcome.reports) == len(expected_errors), (
        "shutdown must report only modelled callback errors and report each once; "
        f"expected={len(expected_errors)}, reports={outcome.reports!r}"
    )
    assert not outcome.tracked, "completed callbacks must leave no tracking references"


@example(cases=[(True, False, False)] * 5)
@example(cases=[(False, True, True)])
@example(cases=[(True, True, True)])
@given(cases=_CALLBACK_CASES)
@settings(max_examples=20, deadline=None)
def test_callback_shutdown_is_bounded_across_task_shapes(
    cases: list[tuple[bool, bool, bool]],
) -> None:
    """Cancellation, nesting, and late errors share one bounded shutdown."""
    logger = logging.getLogger("cuprum._sync_callbacks")
    handler = _WarningHandler()
    logger.addHandler(handler)
    try:
        outcome = asyncio.run(_drive_batch(cases))
    finally:
        logger.removeHandler(handler)
    _assert_batch_outcome(cases, outcome, handler.records)


def test_runner_clears_its_callback_registry_after_return() -> None:
    """The scope clears retained pending work even when its caller fails."""

    async def drive() -> None:
        """Retain an unfinished future through the scope's exceptional exit."""
        retained = asyncio.get_running_loop().create_future()
        original = _sync_callbacks._current_callback_scope()
        await asyncio.sleep(0)

        assigned_sets: list[set[asyncio.Future[None]]] = []

        def fail_scope() -> None:
            """Force the scope finalizer through its error route."""
            with _sync_callbacks._callback_scope() as assigned:
                assigned_sets.append(assigned.tasks)
                assigned.tasks.add(retained)
                message = "scope exit"
                raise LookupError(message)

        try:
            with pytest.raises(LookupError, match="scope exit"):
                fail_scope()
        finally:
            retained.cancel()
        assert len(assigned_sets) == 1, "one callback scope must be created"
        assert not assigned_sets[0], "the registry must be cleared on exit"
        assert _sync_callbacks._current_callback_scope() is original, (
            "the outer scope must be restored"
        )

    asyncio.run(drive())
