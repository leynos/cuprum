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
import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CALLBACK_SETTLE_S = 0.25
_LOGGER = logging.getLogger(__name__)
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
    if not callback.cancelled():
        error = callback.exception()
        if error is not None:
            callback.get_loop().call_exception_handler({
                "message": "line callback failed after reader cancellation",
                "exception": error,
                "future": callback,
            })


async def _shutdown_callbacks() -> None:
    """Cancel private-loop tasks and observe them for one shared allowance."""
    current = asyncio.current_task()
    pending = asyncio.all_tasks() - {current}
    # Detached line hooks already report late failures via _retrieve_callback.
    callbacks = set(_CALLBACK_TASKS.get() or ())
    for task in pending:
        task.cancel()
    if not pending:
        return
    done, pending = await asyncio.wait(pending, timeout=_CALLBACK_SETTLE_S)
    loop = asyncio.get_running_loop()
    for task in done - callbacks:
        if not task.cancelled() and (error := task.exception()) is not None:
            loop.call_exception_handler({
                "message": "unhandled exception during synchronous callback shutdown",
                "exception": error,
                "task": task,
            })
    if pending:
        _emit_record(
            _LOGGER,
            logging.WARNING,
            (
                "synchronous line callback shutdown abandoned pending tasks count=%s",
                (len(pending),),
            ),
            extra={},
        )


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
            loop.run_until_complete(_shutdown_callbacks())
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()
            asyncio.set_event_loop(None)
            _CALLBACK_TASKS.reset(token)
