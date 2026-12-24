"""Own the private synchronous loop and report its explicit shutdown outcomes."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum import _sync_callback_observation as observation
from cuprum import _sync_callback_shutdown as shutdown
from cuprum._sync_callbacks import _callback_scope, _settled_failure

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class _SettlementOutcome:
    """Observed tasks and unowned failures before an absolute settle deadline."""

    done: set[asyncio.Task[object]]
    pending: set[asyncio.Task[object]]
    unowned_failures: tuple[tuple[asyncio.Task[object], BaseException], ...]

    @property
    def abandoned_count(self) -> int:
        """Number of tasks still pending at the deadline."""
        return len(self.pending)


def _settlement_outcome(
    result: shutdown._TaskSettlement, callbacks: set[asyncio.Future[None]]
) -> _SettlementOutcome:
    """Keep callback failures with their owner and return other task failures."""
    failures = []
    for task in result.done - callbacks:
        error = _settled_failure(task)
        if error is not None and not any(
            _settled_failure(callback) is error for callback in callbacks
        ):
            failures.append((task, error))
    return _SettlementOutcome(result.done, result.pending, tuple(failures))


async def _settle_callbacks(
    callbacks: set[asyncio.Future[None]], *, deadline: float
) -> _SettlementOutcome:
    """Snapshot private-loop tasks and return their settlement evidence."""
    pending = asyncio.all_tasks() - {asyncio.current_task()}
    result = await shutdown._shutdown_callbacks(pending, deadline=deadline)
    return _settlement_outcome(result, callbacks)


async def _settle_generators(
    loop: asyncio.AbstractEventLoop, *, deadline: float
) -> _SettlementOutcome:
    """Return generator shutdown evidence within the callback deadline."""
    task = asyncio.create_task(loop.shutdown_asyncgens())
    result = await shutdown._settle_tasks({task}, deadline=deadline)
    return _settlement_outcome(result, set())


def _report_settlement(
    result: _SettlementOutcome, allowance_s: float, *, generators: bool = False
) -> None:
    """Publish each explicit settlement outcome at the shutdown boundary."""
    for task, error in result.unowned_failures:
        task.get_loop().call_exception_handler({
            "message": "unhandled exception during synchronous callback shutdown",
            "exception": error,
            "task": task,
        })
    if result.abandoned_count:
        observation._report_abandoned(
            result.abandoned_count, allowance_s, generators=generators
        )


@dc.dataclass(frozen=True, slots=True)
class _ShutdownPolicy:
    """Version and independent settle allowances for one private loop."""

    python_version: tuple[int, int, int]
    callback_allowance_s: float = shutdown._CALLBACK_SETTLE_S
    executor_allowance_s: float = shutdown._EXECUTOR_SETTLE_S


def _shutdown_sequence(
    loop: asyncio.BaseEventLoop,
    callbacks: set[asyncio.Future[None]],
    *,
    policy: _ShutdownPolicy,
) -> None:
    """Compose callback, generator and executor settlement before loop close."""
    deadline = loop.time() + policy.callback_allowance_s
    callbacks_result = loop.run_until_complete(
        _settle_callbacks(set(callbacks), deadline=deadline)
    )
    _report_settlement(callbacks_result, policy.callback_allowance_s)
    generators_result = loop.run_until_complete(
        _settle_generators(loop, deadline=deadline)
    )
    _report_settlement(generators_result, policy.callback_allowance_s, generators=True)
    outcome = loop.run_until_complete(
        shutdown._shutdown_executor(
            loop, policy.python_version, allowance_s=policy.executor_allowance_s
        )
    )
    if outcome is shutdown._ExecutorOutcome.EXPIRED:
        observation._report_executor_expiry(policy.executor_allowance_s)


def _run_private_loop[T](
    factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    tasks: set[asyncio.Future[None]],
    *,
    policy: _ShutdownPolicy,
    loop_factory: cabc.Callable[[], asyncio.AbstractEventLoop],
) -> T:
    """Run and close a private loop without changing the thread's current loop."""
    runner = asyncio.Runner(loop_factory=loop_factory)
    try:
        return runner.run(factory())
    finally:
        loop = typ.cast("asyncio.BaseEventLoop", runner.get_loop())
        try:
            _shutdown_sequence(
                loop,
                tasks,
                policy=policy,
            )
        finally:
            loop.close()


def _run_with_sync_callbacks[T](
    factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    policy: _ShutdownPolicy,
    loop_factory: cabc.Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop,
) -> T:
    """Run a command inside a callback scope with explicit shutdown policy."""
    with _callback_scope() as scope:
        return _run_private_loop(
            factory, scope.tasks, policy=policy, loop_factory=loop_factory
        )
