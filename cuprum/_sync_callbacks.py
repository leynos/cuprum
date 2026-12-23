"""Own asynchronous line callbacks for a synchronous command's private loop.

Readers await callbacks through a shield so cancellation can release command
resources even when user code refuses cancellation. Only synchronous text
entry points enable this scope. Callback settlement gets one shared allowance
at loop shutdown; uncooperative callbacks are reported and abandoned with the
loop instead of holding the calling thread forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses as dc
import logging
import typing as typ

from cuprum import _sync_callback_shutdown as shutdown
from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CALLBACK_TASKS: contextvars.ContextVar[set[asyncio.Future[None]] | None] = (
    contextvars.ContextVar("cuprum_sync_callbacks", default=None)
)


def _sync_callback_cancelled() -> bool:
    """Report whether a synchronous reader is unwinding cancellation."""
    if _CALLBACK_TASKS.get() is None:
        return False
    task = asyncio.current_task()
    return task is not None and bool(task.cancelling())


def _scope_line_callback(
    outcome: cabc.Awaitable[None] | None,
) -> cabc.Awaitable[None] | None:
    """Isolate an awaitable only when a synchronous call owns its loop."""
    if outcome is None or _CALLBACK_TASKS.get() is None:
        return outcome
    return _await_sync_callback(outcome)


async def _await_sync_callback(outcome: cabc.Awaitable[None]) -> None:
    """Await user work without letting it absorb its reader's cancellation."""
    tasks = _CALLBACK_TASKS.get()
    if tasks is None:
        await outcome
        return
    callback = asyncio.ensure_future(outcome)
    tasks.add(callback)
    try:
        await asyncio.shield(callback)
    except asyncio.CancelledError:
        callback.cancel()
        callback.add_done_callback(_retrieve_callback)
        raise
    finally:
        if callback.done():
            tasks.discard(callback)


def _retrieve_callback(callback: asyncio.Future[None]) -> None:
    """Retrieve a callback failure even when its reader has already left."""
    tasks = _CALLBACK_TASKS.get()
    if tasks is not None:
        tasks.discard(callback)
    error = _settled_failure(callback)
    if error is not None:
        callback.get_loop().call_exception_handler({
            "message": "line callback failed after reader cancellation",
            "exception": error,
            "future": callback,
        })


def _settled_failure[T](future: asyncio.Future[T]) -> BaseException | None:
    """Read an available failure without raising cancellation during shutdown."""
    return future.exception() if future.done() and not future.cancelled() else None


def _report_shutdown_failure(
    task: asyncio.Future[object],
    callbacks: set[asyncio.Future[None]],
) -> None:
    """Report an unowned failure once, leaving callback failures to their owner."""
    error = _settled_failure(task)
    if error is None or any(
        _settled_failure(callback) is error for callback in callbacks
    ):
        return
    task.get_loop().call_exception_handler({
        "message": "unhandled exception during synchronous callback shutdown",
        "exception": error,
        "task": task,
    })


_LOGGER = logging.getLogger(__name__)


def _report_abandoned(
    count: int, allowance_s: float, *, generators: bool = False
) -> None:
    """Report abandoned private-loop work without replacing the command outcome."""
    action = (
        "sync_asyncgen_shutdown_abandoned"
        if generators
        else "sync_callback_shutdown_abandoned"
    )
    _emit_record(
        _LOGGER,
        logging.WARNING,
        (
            "synchronous line callback shutdown abandoned pending tasks count=%s",
            (count,),
        ),
        extra={
            "cuprum_action": action,
            "cuprum_outcome": "abandoned",
            "cuprum_pending_tasks": count,
            "cuprum_callback_allowance_s": allowance_s,
        },
    )


def _report_executor_expiry(allowance_s: float) -> None:
    """Report an expired executor allowance at the lifecycle boundary."""
    _emit_record(
        _LOGGER,
        logging.WARNING,
        ("synchronous callback executor shutdown allowance expired", ()),
        extra={
            "cuprum_action": "sync_executor_shutdown_expired",
            "cuprum_outcome": "expired",
            "cuprum_executor_allowance_s": allowance_s,
        },
    )


async def _settle_callbacks(
    callbacks: set[asyncio.Future[None]], *, deadline: float, allowance_s: float
) -> None:
    """Snapshot all tasks owned by this private loop and report their settlement."""
    pending = asyncio.all_tasks() - {asyncio.current_task()}
    result = await shutdown._shutdown_callbacks(pending, deadline=deadline)
    for task in result.done - callbacks:
        _report_shutdown_failure(task, callbacks)
    if result.pending:
        _report_abandoned(len(result.pending), allowance_s)


async def _settle_generators(
    loop: asyncio.AbstractEventLoop, *, deadline: float, allowance_s: float
) -> None:
    """Share the callback deadline with async generator finalization."""
    task = asyncio.create_task(loop.shutdown_asyncgens())
    result = await shutdown._settle_tasks({task}, deadline=deadline)
    for completed in result.done:
        _report_shutdown_failure(completed, set())
    if result.pending:
        _report_abandoned(len(result.pending), allowance_s, generators=True)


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
    loop.run_until_complete(
        _settle_callbacks(
            set(callbacks), deadline=deadline, allowance_s=policy.callback_allowance_s
        )
    )
    loop.run_until_complete(
        _settle_generators(
            loop, deadline=deadline, allowance_s=policy.callback_allowance_s
        )
    )
    outcome = loop.run_until_complete(
        shutdown._shutdown_executor(
            loop, policy.python_version, allowance_s=policy.executor_allowance_s
        )
    )
    if outcome is shutdown._ExecutorOutcome.EXPIRED:
        _report_executor_expiry(policy.executor_allowance_s)


@contextlib.contextmanager
def _callback_scope() -> cabc.Iterator[set[asyncio.Future[None]]]:
    """Own the callback registry for one synchronous invocation."""
    tasks: set[asyncio.Future[None]] = set()
    token = _CALLBACK_TASKS.set(tasks)
    try:
        yield tasks
    finally:
        tasks.clear()
        _CALLBACK_TASKS.reset(token)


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
    with _callback_scope() as tasks:
        return _run_private_loop(
            factory, tasks, policy=policy, loop_factory=loop_factory
        )
