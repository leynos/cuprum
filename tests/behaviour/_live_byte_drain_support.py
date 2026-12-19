"""Child builders and stories for the concurrent live-byte drain scenarios.

The BDD module keeps the ``Given``/``When``/``Then`` bindings and the
``@scenario`` declarations; the stories they drive live here, so neither module
nears the 400-line limit. A story runs inside one ``asyncio.run`` because a
handle binds asyncio primitives to the loop that spawned it, and returns an
immutable observation the steps assert.

The payload is larger than the whole unread slack — the live queue, asyncio's
transport buffer, and the operating system's pipe — so a child that fills
stderr first provably cannot progress until stderr is being read. The
supervised sequential control in
``cuprum/unittests/test_live_byte_drain_scenarios.py`` proves that fact on the
host the suite runs on.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import sys
import typing as typ

from cuprum import (
    ExecutionContext,
    Program,
    ProgramCatalogue,
    StdinStream,
    StreamClosure,
    StreamClosures,
    sh,
)
from tests.helpers.live_byte_drain_scenarios import (
    BOUND as _BOUND,
)
from tests.helpers.live_byte_drain_scenarios import (
    PAYLOAD,
)
from tests.helpers.live_byte_drain_scenarios import (
    STDERR_FIRST as _STDERR_FIRST,
)
from tests.helpers.live_byte_drain_scenarios import (
    collector as _consumer_into,
)
from tests.helpers.process_exit import ExitObservation, observe_exit

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import (
        BytesCommandResult,
        RunningBytesCommand,
    )

__all__ = [
    "AWAIT_TIMEOUT_S",
    "PAYLOAD",
    "Child",
    "Observation",
    "child_both_short",
    "child_held",
    "child_held_closed_outputs",
    "child_stderr_first",
    "drain_both",
    "drain_stdout_only",
]

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="drain-bdd")
_PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)

#: The bound each scenario applies to its own awaits.
AWAIT_TIMEOUT_S = 30.0

_HELD = (
    "import sys\n"
    "sys.stdout.buffer.write(b'o')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'e')\n"
    "sys.stderr.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
)

# Writes both streams and then waits for stdin, so the parent's ``aclose()``
# cannot race the child's own exit. Without the wait, a fast exit could publish
# ``EOF`` before the close and the scenario would fail for the wrong reason.
_BOTH_SHORT = (
    "import sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
)

_HELD_CLOSED_OUTPUTS = (
    "import os, sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
    "null = os.open(os.devnull, os.O_WRONLY)\n"
    "os.dup2(null, 1)\n"
    "os.dup2(null, 2)\n"
    "sys.stdin.buffer.read()\n"
)


@dc.dataclass(frozen=True, slots=True)
class Child:
    """The child one scenario runs.

    Attributes
    ----------
    code : str
        The Python source handed to the interpreter with ``-c``.
    """

    code: str


@dc.dataclass(slots=True)
class Observation:
    """What one drain story observed, in the order the steps assert it.

    Attributes
    ----------
    out : bytes
        The stdout bytes a consumer received, empty when none was supplied.
    err : bytes
        The stderr bytes a consumer received, empty when none was supplied.
    stdout_closure : StreamClosure | None
        The terminal state the stdout reader published.
    stderr_closure : StreamClosure | None
        The terminal state the stderr reader published.
    result : BytesCommandResult | None
        The settled byte result, or ``None`` while the run is unsettled.
    settled_at_drain : bool
        Whether the run had already settled when the drain was observed.
    settled_after_drain : bool
        Whether the run had settled once the drain returned.
    drain_was_pending : bool
        Whether the drain was still running at that observation.
    running_after_drain : bool
        Whether the child was still running when the drain returned.
    refusal : BaseException | None
        The error a competing drain raised, when one was attempted.
    first_clean : bool
        Whether the drain reported both streams at ``EOF``.
    """

    out: bytes = b""
    err: bytes = b""
    stdout_closure: StreamClosure | None = None
    stderr_closure: StreamClosure | None = None
    result: BytesCommandResult | None = None
    settled_at_drain: bool = False
    settled_after_drain: bool = False
    drain_was_pending: bool = False
    running_after_drain: bool = False
    refusal: BaseException | None = None
    first_clean: bool = False


def child_stderr_first() -> Child:
    """Return the child that fills stderr before writing stdout.

    Returns
    -------
    Child
        The stderr-first child.
    """
    return Child(_STDERR_FIRST)


def child_held() -> Child:
    """Return the child that stays live on its own stdin.

    Returns
    -------
    Child
        The child that blocks until its stdin is closed.
    """
    return Child(_HELD)


def child_both_short() -> Child:
    """Return the short child, which writes both streams then waits on stdin.

    It waits rather than exiting at once, so the parent's ``aclose()`` cannot
    race the child's own exit.

    Returns
    -------
    Child
        The short child.
    """
    return Child(_BOTH_SHORT)


def child_held_closed_outputs() -> Child:
    """Return the child that closes both outputs and waits for input.

    Returns
    -------
    Child
        The child whose streams end while stdin keeps it alive.
    """
    return Child(_HELD_CLOSED_OUTPUTS)


def _child_is_running(handle: RunningBytesCommand) -> bool:
    """Report whether the handle's child is observable as running."""
    pid = handle.pid
    if pid is None:
        return False
    observed = observe_exit(pid)
    if observed is ExitObservation.UNOBSERVABLE:
        message = f"this host cannot observe whether child {pid} is running"
        raise RuntimeError(message)
    return observed is ExitObservation.RUNNING


def _stdin_source(released: asyncio.Event) -> StdinStream:
    """Build a producer that closes the child's stdin once *released* is set."""

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Hold the child's stdin open until the story releases it."""
        await released.wait()
        for _ in ():
            yield b""

    return StdinStream(produce())


async def _held_handle(
    child: Child,
    released: asyncio.Event,
) -> RunningBytesCommand:
    """Start *child* with a stdin source the caller releases."""
    return await _PYTHON("-c", child.code).start_bytes(
        stdin=_stdin_source(released),
        context=ExecutionContext(cancel_grace=0.2),
    )


def _record_closures(
    observation: Observation,
    closures: StreamClosures,
) -> None:
    """Copy *closures* and the clean-end predicate onto *observation*."""
    observation.stdout_closure = closures.stdout
    observation.stderr_closure = closures.stderr
    observation.first_clean = closures.both_ended_cleanly()


async def _drain_started_child(child: Child, *, sink: bytearray) -> Observation:
    """Start *child*, drain stdout into *sink*, and settle it.

    Parameters
    ----------
    child : Child
        The child the story runs.
    sink : bytearray
        The buffer the stdout consumer records into.

    Returns
    -------
    Observation
        The recorded stdout plus both closures.
    """
    observation = Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(max_buffered_bytes=_BOUND)
    async with handle:
        closures = await asyncio.wait_for(
            handle.drain(stdout=_consumer_into(sink)),
            AWAIT_TIMEOUT_S,
        )
        observation.result = await handle.wait(timeout=AWAIT_TIMEOUT_S)
        _record_closures(observation, closures)
    observation.out = bytes(sink)
    return observation


async def drain_both(child: Child) -> Observation:
    """Drain both streams with one consumer each, then settle.

    Parameters
    ----------
    child : Child
        The child the story runs.

    Returns
    -------
    Observation
        What the story observed.
    """
    out = bytearray()
    err = bytearray()
    observation = Observation()
    handle = await _PYTHON("-c", child.code).start_bytes(max_buffered_bytes=_BOUND)
    async with handle:
        closures = await asyncio.wait_for(
            handle.drain(stdout=_consumer_into(out), stderr=_consumer_into(err)),
            AWAIT_TIMEOUT_S,
        )
        observation.result = await handle.wait(timeout=AWAIT_TIMEOUT_S)
    observation.out = bytes(out)
    observation.err = bytes(err)
    _record_closures(observation, closures)
    return observation


async def drain_stdout_only(child: Child) -> Observation:
    """Deliver stdout only, leaving stderr to be consumed and discarded.

    Parameters
    ----------
    child : Child
        The child the story runs.

    Returns
    -------
    Observation
        What the story observed.
    """
    return await _drain_started_child(child, sink=bytearray())
