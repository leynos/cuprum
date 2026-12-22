"""Bound the settlement of variable synchronous callback task shapes."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import time
import typing as typ
from unittest import mock

from hypothesis import example, given, settings
from hypothesis import strategies as st

from cuprum import _sync_callback_shutdown as policy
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

    async def start(self) -> None:
        """Start each callback wrapper and wait until all work is parked."""
        for index, case in enumerate(self.cases):
            wrapper = asyncio.create_task(
                _sync_callbacks._await_sync_callback(self._callback(index, case))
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
    token = _sync_callbacks._CALLBACK_TASKS.set(tracked)
    try:
        await batch.start()
        pending_before = asyncio.all_tasks() - {asyncio.current_task()}
        started_at = time.monotonic()
        await policy._shutdown_callbacks(
            set(_sync_callbacks._CALLBACK_TASKS.get() or ()),
            _sync_callbacks._report_shutdown_failure,
        )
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
        _sync_callbacks._CALLBACK_TASKS.reset(token)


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
    previous_allowance = policy._CALLBACK_SETTLE_S
    policy._CALLBACK_SETTLE_S = _SETTLE_WINDOW_S
    logger.addHandler(handler)
    try:
        outcome = asyncio.run(_drive_batch(cases))
    finally:
        logger.removeHandler(handler)
        policy._CALLBACK_SETTLE_S = previous_allowance
    _assert_batch_outcome(cases, outcome, handler.records)


class _CloseDeferringLoop:
    """Defer loop close until the test retires its owned tasks."""

    def __init__(self, delegate: asyncio.AbstractEventLoop) -> None:
        """Retain a real loop and count the production close request."""
        self.delegate = delegate
        self.close_calls = 0

    def __getattr__(self, name: str) -> object:
        """Delegate every loop operation other than close."""
        return getattr(self.delegate, name)

    def close(self) -> None:
        """Record close without stranding a cancellation-resistant task."""
        self.close_calls += 1


class _TrackingRunner:
    """Observe callback tracking while delegating to a real runner."""

    def __init__(self, probe: _RunnerProbe) -> None:
        """Create the standard runner with a close-deferring loop wrapper."""
        self.probe = probe
        self.delegate = probe.real_runner()
        self.loop = _CloseDeferringLoop(self.delegate.get_loop())
        probe.runners.append(self)

    def run[T](self, coroutine: cabc.Coroutine[None, None, T]) -> T:
        """Record callback tracking before delegating the synchronous command."""
        scope = typ.cast(
            "set[asyncio.Future[None]]", _sync_callbacks._CALLBACK_TASKS.get()
        )
        self.probe.assigned.append(scope)
        return self.delegate.run(coroutine)

    def get_loop(self) -> asyncio.AbstractEventLoop:
        """Expose the wrapped loop so cleanup can observe production close."""
        return typ.cast("asyncio.AbstractEventLoop", self.loop)


class _RunnerProbe:
    """Own the runner probe and retire tasks after checking cleanup."""

    def __init__(self) -> None:
        """Initialize observations and retain the standard runner factory."""
        self.assigned: list[set[asyncio.Future[None]]] = []
        self.callback_tasks: list[asyncio.Task[object]] = []
        self.releases: list[asyncio.Event] = []
        self.runners: list[_TrackingRunner] = []
        self.real_runner = asyncio.Runner

    def create_runner(self) -> _TrackingRunner:
        """Create one runner that exposes registry cleanup."""
        return _TrackingRunner(self)

    async def command(self) -> None:
        """Return while a cancellation-resistant callback remains pending."""
        release = asyncio.Event()
        started = asyncio.Event()
        self.releases.append(release)

        async def callback() -> None:
            """Keep the registered callback pending after cancellation."""
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue

        outcome = _sync_callbacks._scope_line_callback(callback())
        assert outcome is not None, "an active scope must wrap an awaitable hook"
        wrapper = asyncio.ensure_future(outcome)
        await asyncio.wait_for(started.wait(), timeout=_CALLBACK_STARTUP_S)
        current = asyncio.current_task()
        pending = asyncio.all_tasks() - {current}
        self.callback_tasks.extend(
            typ.cast("list[asyncio.Task[object]]", list(pending))
        )
        assert not wrapper.done(), "the callback wrapper must remain pending"

    def assert_registry_cleared(self) -> None:
        """Verify loop close abandoned work only after clearing references."""
        assert len(self.assigned) == 1, (
            "the runner must create one callback tracking set"
        )
        assert not self.assigned[0], (
            "runner shutdown must clear pending callback references"
        )
        assert len(self.runners) == 1, "the runner must be observable for cleanup"
        assert self.runners[0].loop.close_calls == 1, (
            "production shutdown must request loop close"
        )
        assert self.callback_tasks, (
            "the test must retain pending tasks for safe cleanup"
        )

    async def _retire_tasks(self) -> None:
        """Release pending callback work and retrieve all task outcomes."""
        for release in self.releases:
            release.set()
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def close(self) -> None:
        """Release every task and close the retained public runner cleanly."""
        if not self.runners:
            return
        runner = self.runners[0]
        loop = runner.delegate.get_loop()
        try:
            if not loop.is_closed():
                loop.run_until_complete(self._retire_tasks())
        finally:
            runner.delegate.close()


def test_runner_clears_its_callback_registry_after_return() -> None:
    """A pending callback registry is cleared at runner loop shutdown."""
    probe = _RunnerProbe()
    try:
        with mock.patch.object(_sync_callbacks.asyncio, "Runner", probe.create_runner):
            _sync_callbacks._run_with_sync_callbacks(probe.command)
            probe.assert_registry_cleared()
    finally:
        probe.close()
