"""Task cleanup assertions complementary to the external process guard.

:class:`tests.helpers.lifetime_cleanup.ExternalWatchdog` answers whether
recorded children outlived owned cleanup; these helpers answer the same
question for the event loop. A run that leaves a reader, writer, or watchdog
pending fails :func:`assert_owned_cleanup`, and
:func:`loop_task_exception_recorder` catches a task failure no caller
retrieved. Both belong beside the process guard because they answer the same
question: did owned cleanup actually finish?
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import typing as typ

from tests.helpers.timeouts import pending_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@contextlib.contextmanager
def loop_task_exception_recorder() -> cabc.Generator[list[str], None, None]:
    """Record the running loop's task-exception reports for one scope.

    ``Task.__del__`` reports a never-retrieved exception through the loop's
    exception handler rather than to a caller, so a dropped task failure is
    invisible unless the handler is captured. The list is yielded for
    :func:`assert_owned_cleanup` to inspect after a forced collection.

    Yields
    ------
    list[str]
        The messages the loop handler reports while the scope is active.
    """
    loop = asyncio.get_running_loop()
    messages: list[str] = []
    previous = loop.get_exception_handler()

    def record_message(
        _loop: asyncio.AbstractEventLoop,
        context: dict[str, object],
    ) -> None:
        """Keep the bounded message, never the task's exception payload."""
        messages.append(str(context.get("message", "")))

    loop.set_exception_handler(record_message)
    try:
        yield messages
    finally:
        loop.set_exception_handler(previous)


def assert_owned_cleanup(loop_messages: cabc.Sequence[str]) -> None:
    """Fail if owned cleanup left running tasks or unobserved task failures.

    The pending-task check catches a reader, writer, or watchdog that was never
    reaped. The forced collection lets ``Task.__del__`` report an exception no
    caller retrieved; only the bounded message is asserted, never an exception
    payload.

    Raises
    ------
    AssertionError
        If a task is still running, or a task's exception was never retrieved.
    """
    pending = pending_tasks()
    if pending:
        message = f"owned cleanup left tasks running: {pending!r}"
        raise AssertionError(message)
    gc.collect()
    never_retrieved = [
        message for message in loop_messages if "never retrieved" in message
    ]
    if never_retrieved:
        message = f"owned cleanup left task exceptions unobserved: {never_retrieved!r}"
        raise AssertionError(message)
