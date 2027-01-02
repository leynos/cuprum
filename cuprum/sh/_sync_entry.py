"""Guarded execution for the synchronous command entry points.

``SafeCmd.run_sync``, ``SafeCmd.run_bytes_sync``, ``Pipeline.run_sync``, and
``Pipeline.run_bytes_sync`` drive their asynchronous twin on a private
loop. Text runs with line hooks bound task shutdown. Other runs use
``asyncio.run``. It refuses to start a loop while another loop is
running in the same thread, and the ``RuntimeError`` it raises neither names the
Cuprum method nor points at the asynchronous alternative. This module fronts
that refusal with a documented, typed error, and does so before the coroutine is
constructed, so a refused call cannot also emit a "coroutine was never awaited"
warning.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import sys
import typing as typ

from cuprum._sync_callback_loop import _run_with_sync_callbacks, _ShutdownPolicy

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._sync_callbacks import _CallbackScope


__all__ = ["RunningEventLoopError"]


class RunningEventLoopError(RuntimeError):
    """Raised when a synchronous entry point is called inside a running loop.

    The synchronous entry points own the event loop they create, so they cannot
    run when the calling thread already has a loop running. Await the
    asynchronous counterpart instead.

    The type subclasses :class:`RuntimeError` so callers that already catch the
    ``asyncio.run`` refusal keep working, while gaining an error they can
    distinguish from an unrelated ``RuntimeError``.

    Attributes
    ----------
    entry_point : str
        The synchronous method the caller invoked, for example
        ``"run_sync()"``.
    async_alternative : str
        The asynchronous method to await instead, for example ``"run()"``.
    """

    def __init__(self, *, entry_point: str, async_alternative: str) -> None:
        """Store the refusing entry point and the alternative to name."""
        super().__init__(
            f"{entry_point} cannot be called from a running event loop; "
            f"await {async_alternative} instead",
        )
        self.entry_point = entry_point
        self.async_alternative = async_alternative


def _current_shutdown_policy() -> _ShutdownPolicy:
    """Sample interpreter version at the synchronous execution boundary."""
    return _ShutdownPolicy(tuple(sys.version_info[:3]))


@dc.dataclass(frozen=True, slots=True)
class _SyncRunOptions[T]:
    """Explicit policy and optional scoped strategy for a synchronous call."""

    entry_point: str
    async_alternative: str
    shutdown_policy: _ShutdownPolicy
    scoped_factory: (
        cabc.Callable[[_CallbackScope], cabc.Coroutine[typ.Any, typ.Any, T]] | None
    ) = None


def _require_no_running_loop(options: _SyncRunOptions[typ.Any]) -> None:
    """Refuse nested synchronous execution before creating a coroutine.

    Raises
    ------
    RunningEventLoopError
        If this thread already has a running event loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RunningEventLoopError(
        entry_point=options.entry_point, async_alternative=options.async_alternative
    )


def _execute_sync_strategy[T](
    factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    options: _SyncRunOptions[T],
) -> T:
    """Execute the explicitly selected plain or callback-owning strategy."""
    if options.scoped_factory is not None:
        return _run_with_sync_callbacks(
            options.scoped_factory, policy=options.shutdown_policy
        )
    return asyncio.run(factory())


def _run_sync[T](
    coroutine_factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    options: _SyncRunOptions[T],
) -> T:
    """Guard synchronous execution and dispatch using caller-supplied policy."""
    _require_no_running_loop(options)
    return _execute_sync_strategy(coroutine_factory, options)


def _run_bytes_sync[T](
    factory: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    policy: _ShutdownPolicy,
) -> T:
    """Run either byte entry point without a text callback strategy."""
    return _run_sync(
        factory,
        _SyncRunOptions(
            entry_point="run_bytes_sync()",
            async_alternative="run_bytes()",
            shutdown_policy=policy,
        ),
    )
