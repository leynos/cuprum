"""Own asynchronous line callbacks for a synchronous command's private loop.

Readers await callbacks through a shield so cancellation can release command
resources even when user code refuses cancellation. Only synchronous text
entry points enable this scope. Callback settlement gets one shared allowance
at loop shutdown; uncooperative callbacks are reported and abandoned with the
loop instead of holding the calling thread forever.
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
import typing as typ

from cuprum import _sync_callback_shutdown as shutdown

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


def _run_with_sync_callbacks[T](
    factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
) -> T:
    """Run one synchronous text command and close its callback scope."""
    tasks: set[asyncio.Future[None]] = set()
    token = _CALLBACK_TASKS.set(tasks)
    runner = asyncio.Runner()
    try:
        return runner.run(factory())
    finally:
        loop = runner.get_loop()
        try:
            loop.run_until_complete(
                shutdown._shutdown_callbacks(set(tasks), _report_shutdown_failure)
            )
            loop.run_until_complete(loop.shutdown_asyncgens())
            # The standard runner loop supports this public timeout on Python
            # 3.12 and later. AbstractEventLoop still omits that parameter in
            # some type stubs, so name the concrete standard loop contract.
            loop.run_until_complete(
                shutdown._shutdown_executor(
                    typ.cast("asyncio.BaseEventLoop", loop), tuple(sys.version_info[:3])
                )
            )
        finally:
            try:
                loop.close()
            finally:
                tasks.clear()
                asyncio.set_event_loop(None)
                _CALLBACK_TASKS.reset(token)
