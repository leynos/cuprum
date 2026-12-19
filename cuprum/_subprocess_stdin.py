"""Subprocess stdin writing helpers.

Owns the ``cuprum.stdin`` logger and the stdin pipe lifecycle: writing
caller-provided bytes, closing the pipe, and emitting observable diagnostics
when the pipe fails early.

The bounded diagnostic the *other* standard-stream boundaries report through —
the producer, an invalid chunk, the encoder, opening a cuprum-owned target
file, and flushing a caller's borrowed file object — lives in
:mod:`cuprum._stdio_diagnostics` rather than here, because this module is at
its line-count budget, and because those boundaries are reached from modules
this one does not import. Both emitters express the same rule that a diagnostic
never carries exception text, so a boundary added later inherits it rather than
re-deriving it.

The two sources differ in how much of the payload exists at once. A payload
(``StdinInput``) is already complete in memory, so it is written in one go;
that writer lives here. A producer (``StdinStream``) is pulled one chunk at a
time and is handled by ``cuprum._subprocess_stdin_stream``, which this module's
dispatcher starts when a caller supplies one. The dispatcher reads a resolved
:class:`~cuprum._stdio_plan._StdinPlan` rather than the caller's raw argument,
so the plan decision is made once, when the stdio is resolved.

Taking back a writer that is still running — the settle window, the cancel, and
the shielded wait that keeps a cancellation from abandoning either — lives in
``cuprum._subprocess_stdin_reclaim``, the split that brought this module back
under the ceiling. The pipe primitives stay here because every writer on every
path uses them, while the reclaim policy is reached only by the paths that end
a run.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import typing as typ

from cuprum._pipeline_internals import _EventDetails, _StageObservation
from cuprum._stdio_plan import (
    _DefaultStdin,
    _InheritStdin,
    _PayloadStdin,
    _PipeStdin,
    _StdinPlan,
    _StreamStdin,
)
from cuprum._subprocess_rendezvous import _StdinWriterLog

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stdin_stream import _StdinCodec

_LOGGER = logging.getLogger("cuprum.stdin")

# How long the writer waits for its own transport to report the buffer flushed
# once the run is tearing down. The reader end may never drain — a descendant
# that inherited stdin and does not read it — so this has to be a bound rather
# than a wait; see ``_close_stdin``.
_CLOSE_GRACE_S = 0.5


@dc.dataclass(frozen=True, slots=True)
class _StdinWriterContext:
    """The run-scoped settings handed to every stdin writer a run starts.

    Three values bound once, when the writer is spawned, and never varied while
    it runs: the encoder settings a streaming ``str`` chunk is written with, the
    observation a failure is reported against, and the log a writer's failure
    is published to before it unwinds.

    They travel as one record so the spawn and the writer are handed the same
    values: a caller cannot pair one run's log with another run's encoder, and
    the streaming writer's helpers take the context rather than re-listing its
    fields. Both writers publish through the log because both can be caught
    mid-cleanup: the streaming writer's finalizer is the caller's code, and the
    payload writer's close is a bounded wait that can still be pending.
    """

    codec: _StdinCodec
    observation: _StageObservation
    log: _StdinWriterLog


def _emit_stdin_error(
    process: asyncio.subprocess.Process,
    observation: _StageObservation,
    exc: BaseException,
    *,
    operation: str,
) -> None:
    """Emit an observable diagnostic for stdin pipe write failures.

    Bounded on purpose. The record names the failing operation and the
    exception's *class*; it does not carry the exception's message and does not
    attach a traceback. Both used to travel here, and both are caller data: an
    ``OSError`` from a pipe write quotes whatever the caller's own machinery
    put in it, and a logged traceback retains every local in the frames it
    passed through. The caller still sees the full failure — the observed
    event is a signal, not the channel that carries the error.
    """
    _LOGGER.error(
        "stdin_%s_failed pid=%s error=%s",
        operation,
        process.pid,
        type(exc).__name__,
        extra={
            "cuprum_pid": process.pid,
            "cuprum_stdin_operation": operation,
            "cuprum_error_type": type(exc).__name__,
        },
    )
    observation.emit(
        "stdin_error",
        _EventDetails(
            pid=process.pid,
            operation=operation,
            error_type=type(exc).__name__,
        ),
    )


async def _write_stdin(
    process: asyncio.subprocess.Process,
    stdin_data: bytes,
    observation: _StageObservation,
    log: _StdinWriterLog,
) -> None:
    """Write caller-provided stdin bytes and close the pipe.

    *stdin_data* is always real ``bytes``: the only caller is
    :func:`_spawn_stdin_writer`, which starts no writer at all when the child
    reads end-of-file or inherits, and routes a producer to the streaming
    writer instead. Two plans reach this writer with an empty payload: an
    explicit ``StdioTarget.pipe()`` with no source, and an explicitly supplied
    empty ``StdinInput``. Both write nothing and close, which is the child-side
    view each request describes.

    A failure escaping the write — the observation is caller code — is
    published to *log* before the close begins, because that close can stay
    pending in its bounded wait while the reader end is open.
    """
    stdin = process.stdin
    if stdin is None:
        _LOGGER.debug("stdin_writer_skipped pid=%s reason=no_pipe", process.pid)
        return
    _LOGGER.debug(
        "stdin_writer_write_start pid=%s bytes=%s", process.pid, len(stdin_data)
    )
    try:
        try:
            stdin.write(stdin_data)
            await stdin.drain()
            observation.emit(
                "stdin",
                _EventDetails(pid=process.pid, byte_count=len(stdin_data)),
            )
        except (OSError, RuntimeError) as exc:
            _emit_stdin_error(process, observation, exc, operation="write")
    except Exception as exc:
        # Blind on purpose: whatever escapes here — including a failure the
        # error diagnostic itself raised — is this writer's own, and has to be
        # published before the close below can suspend. Cancellation is a
        # ``BaseException`` and passes through untouched.
        log.publish(exc)
        raise
    finally:
        try:
            await _close_stdin(process, stdin, observation)
        finally:
            # Recorded here, not from a done callback: the drain's late-work
            # check must see when the writer finished, not when the loop ran
            # the callback. The nested finally keeps that stamp even when the
            # close is interrupted or raises.
            log.record_completion(observation)
    _LOGGER.debug("stdin_writer_finished pid=%s", process.pid)


async def _close_stdin(
    process: asyncio.subprocess.Process,
    stdin: asyncio.StreamWriter,
    observation: _StageObservation,
) -> None:
    """Close the child's stdin pipe, releasing the transport if that stalls.

    The wait is bounded, and deliberately so. ``wait_closed`` does not merely
    flush what cuprum wrote: it waits for the transport's ``connection_lost``,
    which needs the child-side pipe end to reach EOF. A grandchild that
    inherited the child's stdin read end holds that pipe open past the child's
    own exit, so the callback never fires and the wait never returns.

    That would be survivable if the wait were interruptible, but it is not:
    this coroutine runs inside the writer task's ``finally``, and a
    cancellation delivered there does not skip the ``await`` — it schedules
    one more cancellation, so ``close()`` still runs and the ``await`` still
    blocks. A caller could therefore cancel the writer and still wait forever
    for it, which is what turned a stalled run's deadline into an endless one.

    The close is still given a bounded grace, because a transport whose reader
    is still draining should get the chance to flush what it can. What is
    removed is the *unbounded* wait, not the flush. A timeout here is expected
    rather than exceptional: it is the signal that the reader end is still
    open, so the expiry is logged at debug and never reported as a pipe
    failure.

    Expiring the window therefore has to *end* the close rather than merely
    stop waiting for it. A graceful ``close()`` only flushes buffered bytes and
    asks the transport to shut down once they are gone; when the reader never
    drains, that request never completes and the pipe stays open. ``abort()``
    is the transport's own unconditional release — it discards buffered data
    and closes the descriptor — which is the right trade at this point,
    because the run is over, the child that would have read those bytes is
    gone, and the alternative is a descriptor held open by a descendant that
    may never exit. Refusing to outlive the run is not the same as releasing
    what the run still owned.

    Cancellation lands here as well as expiry, and needs the same release. The
    teardown paths reclaim the writer by cancelling its task, and that
    cancellation can be delivered while this coroutine is suspended in the
    bounded wait — the "one more cancellation" the paragraph above describes.
    The close has then been started and abandoned exactly as an expired window
    leaves it, so the abort is owed on this path too before the cancellation
    continues outward.

    Raises
    ------
    asyncio.CancelledError
        If the writer is cancelled while the bounded wait is pending. The
        transport is released first, so the descriptor does not depend on the
        cancelled task being awaited again.
    """
    try:
        stdin.close()
        async with asyncio.timeout(_CLOSE_GRACE_S):
            await stdin.wait_closed()
    except TimeoutError:
        # Expected when the reader end is still open, and not a pipe failure:
        # cuprum wrote everything it was given, and the pipe's reader
        # outliving the child is a fact about the child's own descendants
        # rather than a fault in this pipe. ``TimeoutError`` is an ``OSError``,
        # so this arm has to come first or the bound below is reported as a
        # broken pipe. Expiring the window still has to *end* the close rather
        # than only stop waiting for it, which is what the abort releases.
        _abort_stdin_transport(process, stdin)
    except asyncio.CancelledError:
        # Released before re-raising, so the descriptor does not depend on the
        # cancelled task ever being awaited again — the reclaim path gives it a
        # bounded window and then moves on regardless.
        _abort_stdin_transport(process, stdin)
        raise
    except (OSError, RuntimeError) as exc:
        _emit_stdin_error(process, observation, exc, operation="close")


def _abort_stdin_transport(
    process: asyncio.subprocess.Process,
    stdin: asyncio.StreamWriter,
) -> None:
    """Release a stdin transport whose graceful close did not finish.

    Split out because the abort is itself best-effort: a transport already gone
    raises from ``abort()``, and a close path for an already-finished run must
    not turn that into a new failure. Whatever the transport does here, the
    run's own outcome is already decided.
    """
    try:
        stdin.transport.abort()
    except (OSError, RuntimeError, AttributeError) as exc:
        # AttributeError covers a writer whose transport exposes no ``abort``;
        # an alternative implementation is not a reason to fail the close.
        _LOGGER.debug(
            "stdin_writer_close_abort_failed pid=%s error=%s",
            process.pid,
            type(exc).__name__,
        )
    else:
        _LOGGER.debug(
            "stdin_writer_close_aborted pid=%s reason=reader_still_open",
            process.pid,
        )


def _spawn_payload_writer(
    process: asyncio.subprocess.Process,
    payload: bytes,
    context: _StdinWriterContext,
) -> asyncio.Task[None]:
    """Start the writer that sends one complete payload and closes the pipe.

    Both payload-shaped plan variants land here, and deliberately so: an
    explicitly requested empty stdin pipe and an empty payload are the same
    child-side view, so they share one writer rather than growing a second path
    that expresses the same thing twice.

    Returns
    -------
    asyncio.Task[None]
        The payload writer task, already scheduled; it publishes its own
        failure to the context's log before the close begins.
    """
    _LOGGER.debug(
        "stdin_writer_task_start pid=%s bytes=%s",
        process.pid,
        len(payload),
    )
    return asyncio.create_task(
        _write_stdin(process, payload, context.observation, context.log)
    )


def _spawn_stdin_writer(
    process: asyncio.subprocess.Process,
    plan: _StdinPlan,
    context: _StdinWriterContext,
) -> asyncio.Task[None] | None:
    """Start the stdin writer that a resolved plan calls for, if any.

    The plan decides, and its five variants map onto three outcomes. Neither
    no-writer plan needs a task: omitted input gives the child ``DEVNULL`` and
    an explicit inheritance gives it the parent's descriptor, so neither leaves
    cuprum a pipe to write to. A producer gets the streaming writer, which owns
    its own backpressure and finalization. A payload — including the empty one
    that :class:`~cuprum._stdio_plan._PipeStdin` reduces to — goes to the
    payload writer, which writes what it was given and closes the pipe. Reusing
    that writer for an explicitly requested empty pipe is deliberate: the child
    should see exactly what an empty payload gives it.

    *context* carries the encoder, the observation, and the publication log the
    run bound when it resolved this writer. Both writers publish a failure
    before their cleanup runs: the streaming writer's finalizer is the caller's
    code, and the payload writer's close can still be pending in its wait.

    Returns
    -------
    asyncio.Task[None] | None
        The writer task, or ``None`` when the plan leaves the child a stream
        cuprum neither owns nor writes to.
    """
    # The streaming writer imports this module back for the pipe primitives, so
    # a module-level import of it would close a cycle at load time, when neither
    # module is complete. Deferring the import also keeps the name looked up on
    # the module, which is where the test suite's monkeypatch seams replace it.
    from cuprum._subprocess_stdin_stream import _write_stdin_stream

    match plan:
        case _InheritStdin() | _DefaultStdin():
            # Neither leaves cuprum a stream: the child reads the parent's own
            # descriptor or /dev/null, and a writer would need a pipe it never
            # created.
            return None
        case _StreamStdin(stream=producer):
            _LOGGER.debug("stdin_writer_task_start pid=%s source=stream", process.pid)
            return asyncio.create_task(_write_stdin_stream(process, producer, context))
        case _PipeStdin():
            # Requested a pipe, supplied no source: the child should see exactly
            # what an empty payload gives it, so the payload writer is reused
            # rather than a second code path expressing the same thing.
            return _spawn_payload_writer(process, b"", context)
        case _PayloadStdin(data=payload):
            return _spawn_payload_writer(process, payload, context)


def _spawn_run_stdin_writer(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> tuple[asyncio.Task[None] | None, _StdinWriterLog]:
    """Start a run's stdin writer with the log its failure is published to.

    The log is created and handed over in one step because the run cannot use
    the writer without it: the exit race reads the publication whenever it
    asks whether the writer failed, and a task alone answers "not yet" while a
    failed writer is still unwinding. Both streaming run paths start their
    writer here so the two cannot drift into creating the pair differently.

    Returns
    -------
    tuple[asyncio.Task[None] | None, _StdinWriterLog]
        The writer task — ``None`` when the plan starts no writer — and the log
        its failure is published to.
    """
    log = _StdinWriterLog()
    # Deferred for the same reason the dispatcher defers the writer itself:
    # the streaming module imports this one back for the pipe primitives.
    from cuprum._subprocess_stdin_stream import _stdin_codec

    context = _StdinWriterContext(
        codec=_stdin_codec(execution.ctx),
        observation=execution.observation,
        log=log,
    )
    task = _spawn_stdin_writer(process, execution.stdio.stdin, context)
    return task, log


__all__ = [
    "_abort_stdin_transport",
    "_close_stdin",
    "_emit_stdin_error",
    "_spawn_run_stdin_writer",
    "_spawn_stdin_writer",
    "_write_stdin",
]
