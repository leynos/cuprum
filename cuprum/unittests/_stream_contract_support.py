"""Shared stream-case helpers for the supervised review-contract suites.

These helpers build task ownership, cancel a reconciliation twice,
spawn a real pipe-holding child, and record timeout-handler arguments.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import sys
import types
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._stream_writer_completion import _WriterCompletion
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _RunTaskOwnership

from cuprum._line_callbacks import _LineActivity
from cuprum._stream_transport import _stream_transport


def _empty_tasks() -> _RunTaskOwnership:
    """Return task ownership with no consumers and no stdin writer.

    Built through :func:`_owned_tasks` rather than a second stand-in, so every
    field the ownership record carries is present: the abandonment paths read
    more than the two this helper used to declare.

    Returns
    -------
    _RunTaskOwnership
        Ownership with both consumer slots and the writer empty.
    """
    return _owned_tasks((None, None))


def _active_activity() -> _LineActivity:
    """Return a line-activity record with one callback in flight."""
    activity = _LineActivity()
    activity.begin()
    return activity


@dc.dataclass(frozen=True, slots=True)
class _DrainCase:
    """One arrangement of the work and EOF windows."""

    timeout: float | None
    clock: float
    busy: bool
    expected: float
    preserve: bool


def _owned_tasks(
    consumers: tuple[asyncio.Task[typ.Any] | None, ...],
    captures: tuple[object, object] = (None, None),
    stdin_task: asyncio.Task[typ.Any] | None = None,
    stdin_log: object = None,
) -> _RunTaskOwnership:
    """Return task ownership for a reconciliation case."""
    return typ.cast(
        "_RunTaskOwnership",
        types.SimpleNamespace(
            consumers=consumers,
            stdin_task=stdin_task,
            stdin_log=stdin_log,
            idle=None,
            captures=captures,
            discard_on_cancel=asyncio.Event(),
            relay_diagnostics=(),
        ),
    )


async def _cancel_twice(reconciliation: asyncio.Task[typ.Any]) -> None:
    """Cancel a reconciliation twice, yielding between the requests."""
    for round_number in range(2):
        reconciliation.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not reconciliation.done(), (
            f"cancellation round {round_number} must not abandon the reconciliation"
        )


@contextlib.asynccontextmanager
async def _spawn_pipe_holder() -> cabc.AsyncIterator[asyncio.subprocess.Process]:
    """Yield a real child whose output pipes stay open, reaping it on exit.

    The child is killed and awaited in the ``finally`` so a failed assertion in
    the body still tears it down; a caller that had to remember its own
    ``try``/``finally`` could strand a 30-second child on the first failure.

    Yields
    ------
    asyncio.subprocess.Process
        The running child, alive for the body of the ``async with``.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(30)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def _transport_is_closing(stream: asyncio.StreamReader | None) -> bool:
    """Return whether the transport carrying *stream* is closing."""
    transport = _stream_transport(stream)
    is_closing = getattr(transport, "is_closing", None)
    return callable(is_closing) and bool(is_closing())


async def _cancel_resistant_reader(
    stream: asyncio.StreamReader,
    cancelling: asyncio.Event,
    released: asyncio.Event,
) -> None:
    """Read a real stream and absorb cancellations until released.

    A later cancellation must not end this reader early: the reconciliation
    cases rely on it staying parked so their release is what lets it finish,
    and one absorbed cancellation would let it unwind before the case released
    it. Every request is therefore absorbed until *released* is set, and the
    reader then re-raises as a cancelled task.
    """
    try:
        await stream.read()
    except asyncio.CancelledError:
        cancelling.set()
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                continue
        raise


class _RecordedTimeoutError(TimeoutError):
    """Stop a stubbed timeout handler once it has recorded its arguments."""


@dc.dataclass(slots=True)
class _RecordingTimeout:
    """A timeout handler double that records what it was given."""

    stdout_text: str | bytes | None = None
    stderr_text: str | bytes | None = None
    timeout: float | None = None
    called: bool = False

    def __call__(
        self,
        _exc: TimeoutError,
        *,
        stdout_text: str | bytes | None,
        stderr_text: str | bytes | None,
        timeout: float | None,
    ) -> typ.NoReturn:
        """Record the arguments, then stop the caller."""
        self.stdout_text = stdout_text
        self.stderr_text = stderr_text
        self.timeout = timeout
        self.called = True
        raise _RecordedTimeoutError


@dc.dataclass
class _ControlledClock:
    """A monotonic clock the stream cases advance by hand, without waiting."""

    now: float = 100.0

    def __call__(self) -> float:
        """Return the case's current instant."""
        return self.now


def _worked_execution(started: float, completed: float) -> _SubprocessExecution:
    """Return a supervised execution whose callback finished at *completed*.

    Returns
    -------
    _SubprocessExecution
        A run with no configured timeout, so the work window is the fixed
        five-second settle measured from ``started``.
    """
    activity = _LineActivity()
    activity.last_completed = completed
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=None,
            started_at=started,
            on_line=object(),
            line_activity=activity,
            supervises_descendants=True,
        ),
    )


@dc.dataclass
class _StampedDrain:
    """A settle subject that reports how the production drain stamped it."""

    writer: _WriterCompletion
    error: BaseException | None = None
