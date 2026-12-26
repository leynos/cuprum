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
import dataclasses as dc
import functools
import typing as typ

from cuprum._sync_callback_observation import _CallbackReporter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.lines import _LineHookFn


@dc.dataclass(slots=True)
class _CallbackScope:
    """Own callback tasks and the one-time skip diagnostic for one invocation."""

    tasks: set[asyncio.Future[None]] = dc.field(default_factory=set)
    skip_reported: bool = False
    reporter: _CallbackReporter = dc.field(default_factory=_CallbackReporter)

    def record_skip(self) -> bool:
        """Record a skipped hook and report whether it needs a diagnostic."""
        first = not self.skip_reported
        self.skip_reported = True
        return first


@dc.dataclass(frozen=True, slots=True)
class _ScopedLineHook:
    """Carry the explicit callback scope through existing output settings."""

    # A callable slot preserves the hook's exact result without a proxy method.
    __call__: _LineHookFn = dc.field()
    scope: _CallbackScope


def _scope_for_line_hook(callback: object) -> _CallbackScope | None:
    """Read explicit ownership from a hook bound at synchronous entry."""
    return callback.scope if isinstance(callback, _ScopedLineHook) else None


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


@contextlib.contextmanager
def _callback_scope(
    *, reporter: _CallbackReporter | None = None
) -> cabc.Iterator[_CallbackScope]:
    """Own the callback registry for one synchronous invocation."""
    scope = _CallbackScope() if reporter is None else _CallbackScope(reporter=reporter)
    try:
        yield scope
    finally:
        scope.tasks.clear()
