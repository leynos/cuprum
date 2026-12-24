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
import functools
import typing as typ

from cuprum import _sync_callback_observation as observation
from cuprum import _sync_callback_shutdown as shutdown

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(slots=True)
class _CallbackScope:
    """Own callback tasks and the one-time skip diagnostic for one invocation."""

    tasks: set[asyncio.Future[None]] = dc.field(default_factory=set)
    skip_reported: bool = False


_CALLBACK_SCOPE: contextvars.ContextVar[_CallbackScope | None] = contextvars.ContextVar(
    "cuprum_sync_callbacks", default=None
)


def _current_callback_scope() -> _CallbackScope | None:
    """Capture the scope when composing a stream's callback boundary."""
    return _CALLBACK_SCOPE.get()


def _sync_callback_cancelled(scope: _CallbackScope | None) -> bool:
    """Report whether a synchronous reader is unwinding cancellation."""
    if scope is None:
        return False
    task = asyncio.current_task()
    return task is not None and bool(task.cancelling())


def _scope_line_callback(
    outcome: cabc.Awaitable[None] | None,
    *,
    scope: _CallbackScope | None,
) -> cabc.Awaitable[None] | None:
    """Isolate an awaitable only when a synchronous call owns its loop."""
    if scope is not None and outcome is not None:
        return _await_sync_callback(outcome, scope=scope)
    return outcome


async def _await_sync_callback(
    outcome: cabc.Awaitable[None], *, scope: _CallbackScope
) -> None:
    """Await user work without letting it absorb its reader's cancellation."""
    tasks = scope.tasks
    callback = asyncio.ensure_future(outcome)
    tasks.add(callback)
    try:
        await asyncio.shield(callback)
    except asyncio.CancelledError:
        callback.cancel()
        callback.add_done_callback(functools.partial(_retrieve_callback, scope=scope))
        raise
    finally:
        if callback.done():
            tasks.discard(callback)


def _retrieve_callback(
    callback: asyncio.Future[None], *, scope: _CallbackScope
) -> None:
    """Retrieve a callback failure even when its reader has already left."""
    scope.tasks.discard(callback)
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


async def _settle_callbacks(
    callbacks: set[asyncio.Future[None]], *, deadline: float, allowance_s: float
) -> None:
    """Snapshot all tasks owned by this private loop and report their settlement."""
    pending = asyncio.all_tasks() - {asyncio.current_task()}
    result = await shutdown._shutdown_callbacks(pending, deadline=deadline)
    for task in result.done - callbacks:
        _report_shutdown_failure(task, callbacks)
    if result.pending:
        observation._report_abandoned(len(result.pending), allowance_s)


async def _settle_generators(
    loop: asyncio.AbstractEventLoop, *, deadline: float, allowance_s: float
) -> None:
    """Share the callback deadline with async generator finalization."""
    task = asyncio.create_task(loop.shutdown_asyncgens())
    result = await shutdown._settle_tasks({task}, deadline=deadline)
    for completed in result.done:
        _report_shutdown_failure(completed, set())
    if result.pending:
        observation._report_abandoned(len(result.pending), allowance_s, generators=True)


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
        observation._report_executor_expiry(policy.executor_allowance_s)


@contextlib.contextmanager
def _callback_scope() -> cabc.Iterator[_CallbackScope]:
    """Own the callback registry for one synchronous invocation."""
    scope = _CallbackScope()
    token = _CALLBACK_SCOPE.set(scope)
    try:
        yield scope
    finally:
        scope.tasks.clear()
        _CALLBACK_SCOPE.reset(token)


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
