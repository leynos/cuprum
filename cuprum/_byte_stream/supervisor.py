"""Supervising the two workers a live-byte drain runs.

The drain creates one worker per stream and must keep several promises about
them. A worker that fails or ends cancelled must not leave its sibling parked
on a queue, so the supervisor cancels the sibling. The caller must be told the
truth about what ended the drain, so each worker records its own ending before
any sibling is cancelled, and a cancellation the supervisor itself requested is
never reported as the cause. An exception that would otherwise escape the event
loop — ``SystemExit`` or ``KeyboardInterrupt`` from a consumer — is contained so
it reaches the caller instead of vanishing.

``asyncio.TaskGroup`` cannot serve this. Measured on CPython 3.15.2, a group
whose child raises ``asyncio.CancelledError`` neither cancels its siblings nor
exits, and ``asyncio.wait(return_when=FIRST_EXCEPTION)`` ignores cancelled
futures. The explicit supervisor here is the smallest primitive that keeps all
three promises.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import typing as typ

from cuprum._stream_consumer_errors import ConsumerCancelledError

# ``EchoStream`` is read at runtime — each ending names its stream through
# ``.value`` — and the doctest constructs one, so it is a runtime name.
from cuprum.echo_events import (
    EchoStream,  # ruff: ignore[typing-only-first-party-import] - read at runtime and by the doctest
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["_EscapedError", "_Supervisor", "_contained"]


class _EscapedError(Exception):
    """A loop-escaping exception a consumer raised, carried to the supervisor.

    The original is the cause, and it is what :class:`_Supervisor` re-raises, so
    a caller sees the consumer's own ``SystemExit`` or ``KeyboardInterrupt``
    rather than a wrapper.
    """

    def __init__(self, stream: EchoStream, cause: BaseException) -> None:
        """Record the stream and chain *cause*."""
        super().__init__(f"consumer on {stream.value} raised {type(cause).__name__}")
        self.stream = stream
        self.__cause__ = cause


class _Supervisor:
    """The drain's workers, the outcome each recorded, and who ended the run.

    A worker records its own ending *before* the supervisor cancels its
    sibling, and the sibling's resulting cancellation is marked as the
    supervisor's doing. Without both halves the caller is told the wrong story:
    two cancelled tasks read alike, and the first of them — which may be the
    innocent sibling — would be reported as the stream that failed.

    Examples
    --------
    An empty supervisor has nothing to join and reports no failure:

    >>> _Supervisor().failure() is None
    True
    """

    __slots__ = ("_cancelled_by_us", "_endings", "tasks")

    def __init__(self) -> None:
        """Create an empty supervisor; :meth:`register` adds each worker."""
        self.tasks: list[asyncio.Task[None]] = []
        self._endings: dict[asyncio.Task[None], tuple[EchoStream, object]] = {}
        self._cancelled_by_us: set[asyncio.Task[None]] = set()

    def register(
        self,
        stream: EchoStream,
        coroutine: cabc.Coroutine[object, object, None],
    ) -> None:
        """Create and track one worker, and attach its ending callback.

        A task factory may raise while creating the task; the coroutine is
        closed in that case so it does not warn, and workers already
        registered stay tracked for the caller to join.

        Parameters
        ----------
        stream : EchoStream
            Which stream the worker consumes.
        coroutine : collections.abc.Coroutine
            The worker coroutine to schedule.

        Raises
        ------
        BaseException
            Whatever the task factory raised, after closing *coroutine*.
        """  # ruff: ignore[docstring-extraneous-exception] - the factory's error propagates
        try:
            task = asyncio.ensure_future(coroutine)
        except BaseException:
            coroutine.close()
            raise
        self.tasks.append(task)
        task.add_done_callback(functools.partial(self._notify, stream))

    def _notify(self, stream: EchoStream, finished: asyncio.Task[None]) -> None:
        """Record how *finished* ended, then cancel any running sibling."""
        if finished not in self._cancelled_by_us:
            ending: BaseException | None
            if finished.cancelled():
                # ``result()`` raises the cancellation the task actually ended
                # with, preserving the consumer's own message and traceback; a
                # newly constructed ``CancelledError`` would discard both. The
                # first retrieval is the one that carries them.
                try:
                    finished.result()
                except asyncio.CancelledError as cancelled:
                    ending = cancelled
                else:  # pragma: no cover - a cancelled task has no result
                    ending = asyncio.CancelledError()
            else:
                # ``exception()`` also retrieves the value, so a failure cannot
                # be reported at collection.
                ending = finished.exception()
            self._endings[finished] = (stream, ending)
        if finished.cancelled() or finished.exception() is not None:
            self._cancel_others(finished)

    def _cancel_others(self, finished: asyncio.Task[None]) -> None:
        """Cancel every running sibling the supervisor has not already stopped.

        A sibling already cancelling is left alone and not marked as ours: a
        second ``cancel()`` request would interrupt whatever asynchronous
        cleanup it is running, and its ending remains its own account. Marking
        it as ours would hide an ordinary exception it raises while unwinding.
        """
        for task in self.tasks:
            if task is finished or task.done():
                continue
            if not task.cancelling():
                self._cancelled_by_us.add(task)
                task.cancel()

    def failure(self) -> BaseException | None:
        """Return the failure to raise, or ``None`` for a clean drain.

        A worker that ended on its own account is an initiator, and its
        outcome is reported: an ordinary exception outranks a conversion of a
        consumer's own cancellation, which in turn outranks a worker that ended
        cancelled, and among initiators the order is stdout then stderr. A
        worker the supervisor cancelled is not reported, even if it raised
        something while unwinding, because the failure that caused the
        cancellation is the story the caller needs.

        Returns
        -------
        BaseException | None
            The failure to raise, or ``None`` when both streams ended normally.
        """
        initiators = [task for task in self.tasks if task not in self._cancelled_by_us]
        failures = [
            failure for failure in map(_task_failure, initiators) if failure is not None
        ]
        ordinary = next(
            (
                failure
                for failure in failures
                if not isinstance(failure, ConsumerCancelledError)
            ),
            None,
        )
        if ordinary is not None:
            return ordinary
        converted = next(
            (
                failure
                for failure in failures
                if isinstance(failure, ConsumerCancelledError)
            ),
            None,
        )
        if converted is not None:
            return converted
        return self._cancellation_failure(initiators)

    def _cancellation_failure(
        self,
        initiators: list[asyncio.Task[None]],
    ) -> ConsumerCancelledError | None:
        """Return an initiator's cancellation error, if one ended cancelled.

        Returns
        -------
        ConsumerCancelledError | None
            The error naming the stream whose consumer stopped, or ``None``.
        """
        for task in initiators:
            recorded = self._endings.get(task)
            if recorded is None:
                continue
            stream, ending = recorded
            if isinstance(ending, asyncio.CancelledError):
                error = ConsumerCancelledError(stream.value)
                error.__cause__ = ending
                return error
        return None


def _task_failure(task: asyncio.Task[None]) -> BaseException | None:
    """Return the failure one worker represents, or ``None``.

    An ordinary exception is returned unchanged. A loop-escaping exception is
    unwrapped so the caller sees the consumer's own ``SystemExit`` or
    ``KeyboardInterrupt``.

    Returns
    -------
    BaseException | None
        The failure this worker represents, or ``None`` when it did not fail.
    """
    if task.cancelled():
        return None
    error = task.exception()
    if isinstance(error, _EscapedError) and error.__cause__ is not None:
        return error.__cause__
    return error


@contextlib.asynccontextmanager
async def _contained(stream: EchoStream) -> cabc.AsyncGenerator[None, None]:
    """Turn a loop-escaping ``BaseException`` into a worker failure.

    ``SystemExit`` and ``KeyboardInterrupt`` raised by a consumer do not become
    a task result: asyncio re-raises them out of the event loop, so ``gather``
    never returns, the sibling is never joined, and the error never surfaces at
    ``await drain()``. Converting it to :class:`_EscapedError` keeps it inside
    the supervisor; :meth:`_Supervisor.failure` unwraps it so the caller still
    receives the consumer's own exception, unchanged.

    Yields
    ------
    None
        Nothing; the block runs with the containment in place.

    Raises
    ------
    _EscapedError
        If the block raises ``SystemExit`` or ``KeyboardInterrupt``, wrapping
        the original as ``__cause__``.
    """
    try:
        yield
    except (SystemExit, KeyboardInterrupt) as escaped:
        raise _EscapedError(stream, escaped) from escaped
