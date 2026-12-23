"""The owned handle returned by ``SafeCmd.start_bytes()``.

``RunningBytesCommand`` is the live counterpart of ``RunningCommand``: the
child, stdin writer, supervisor, stop lock, control operations, and teardown
are the same, and the difference is what the handle exposes. Instead of a text
result assembled at settlement and no live output, it owns two independent
``ByteStreamReader`` objects and settles to a ``BytesCommandResult``.

The handle adds no second settlement path. Its settlement plan is built beside
its result assembly in :mod:`cuprum._byte_stream.settlement`; the one
settlement task, the deadline rule, and the shielded stop-then-settle teardown
come from the shared base.
"""

from __future__ import annotations

import contextlib
import logging
import typing as typ

from cuprum._byte_stream.drain import drain_streams

# The reader is a public return annotation, so it must remain a runtime name:
# ``typing.get_type_hints`` resolves the property from this module's globals.
from cuprum._byte_stream.reader import (
    ByteStreamReader,  # ruff: ignore[typing-only-first-party-import] - public annotation resolves at runtime
)
from cuprum._byte_stream.settlement import bytes_settlement_plan
from cuprum._process_handle.base import _OwnedCommandHandle
from cuprum._process_handle.settle import _settle_teardown_bounded
from cuprum._process_handle.settlement import _Settlement
from cuprum._process_handle_errors import LiveStreamError, StreamClaimedError
from cuprum._stream_consumer_errors import ConsumerCancelledError
from cuprum._teardown_supervisor import _TeardownBound

# The closure pair and the consumer alias are public annotations, so they must
# remain runtime names for the same reason.
from cuprum.byte_streams import (
    ByteConsumer,  # ruff: ignore[typing-only-first-party-import] - public annotation resolves at runtime
    StreamClosures,  # ruff: ignore[typing-only-first-party-import] - public annotation resolves at runtime
)
from cuprum.echo_events import EchoStream

# The result type is a public return annotation, so it must remain a runtime
# name: ``typing.get_type_hints`` resolves ``wait`` from this module's globals.
from cuprum.sh.byte_results import (
    BytesCommandResult,  # ruff: ignore[typing-only-first-party-import] - public annotation resolves at runtime
)

if typ.TYPE_CHECKING:
    import types

    from cuprum._byte_stream.wiring import _ByteStreams
    from cuprum._process_handle.tasks import _HandleRun

__all__ = ["RunningBytesCommand"]

_LOGGER = logging.getLogger("cuprum.stream")


class RunningBytesCommand(_OwnedCommandHandle["BytesCommandResult"]):
    """An owned handle to a running command whose streams are read as bytes.

    Returned by :meth:`SafeCmd.start_bytes`. The child is already spawned and
    announced, and the handle owns its lifetime exactly as ``start()`` does:
    leaving an ``async with`` block stops and settles the child, ``wait``
    reports the outcome, and ``terminate``, ``kill``, and ``signal`` control
    it.

    The live half is split in two. ``stdout`` and ``stderr`` are independent
    :class:`~cuprum.sh.ByteStreamReader` objects: each can be iterated, can
    observe its own end, and can be closed without touching the other or the
    child. Bytes are delivered losslessly while a reader is live, so a consumer
    that stops reading applies backpressure to the child; once settlement
    begins, bytes that do not fit the queue are discarded from the reader while
    the run's capture keeps them, and the reader reports
    ``TRUNCATED_BY_SETTLEMENT``.

    Consume to end-of-stream before awaiting the result when the live stream and
    the captured result must agree. A ``wait`` that starts first is a
    settlement, and a settlement may release the queues before every remaining
    byte has been delivered live.

    A ``wait`` deadline bounds one caller only. Its expiry stops the child the
    way a timed-out ``run()`` does and raises
    :class:`~cuprum.sh.TimeoutExpired` carrying the bytes captured before the
    deadline; because the child is stopped and reaped, the outcome is recorded
    and every later wait or control operation reports it.

    Leaving the ``async with`` block stops, reaps, and settles the child, and
    by default waits for all three however long they take. A caller that owns
    one generation at a time can bound that wait with
    :attr:`~cuprum.sh.ExecutionContext.teardown_timeout`. When the bound
    expires, the caller proceeds and the same stop, reap, and settlement
    continue under a supervised task: the child is still reclaimed and no
    waiter is leaked, but a failure discovered after the handoff is reported on
    the ``teardown_error`` observe event and the ``cuprum.lifecycle`` log
    record rather than being raised from the block.
    """

    __slots__ = ("_streams",)

    def __init__(self, run: _HandleRun, streams: _ByteStreams) -> None:
        """Take ownership of a spawned child and its live stream bundle."""
        super().__init__(
            run,
            _Settlement(run, bytes_settlement_plan(streams)),
            before_stop=streams.begin_settlement,
        )
        self._streams = streams

    @property
    def stdout(self) -> ByteStreamReader:
        """The reader for the child's standard output.

        Returns
        -------
        ByteStreamReader
            The independent reader over the child's stdout bytes.
        """
        return self._streams.stdout

    @property
    def stderr(self) -> ByteStreamReader:
        """The reader for the child's standard error.

        Returns
        -------
        ByteStreamReader
            The independent reader over the child's stderr bytes.
        """
        return self._streams.stderr

    async def drain(
        self,
        *,
        stdout: ByteConsumer | None = None,
        stderr: ByteConsumer | None = None,
    ) -> StreamClosures:
        """Consume both live streams concurrently, then report how each ended.

        Sequential reads can deadlock if the child blocks writing the unread
        stream before it can close the other. The live queue applies
        backpressure, but the transport and pipe can still buffer bytes.
        This helper services both readers concurrently. It preserves
        per-stream order and awaits each consumer before taking
        the next chunk on its stream. There is no cross-stream order.

        The helper does not settle the run: it does not call ``wait()``, close
        stdin, signal the child, or release the live queues. A clean drain means
        both streams reached their own end, not that the child has exited. Call
        :meth:`wait` afterwards, and drain before it when complete live
        delivery matters, since a ``wait()`` that starts first settles the run
        and may truncate the drain.

        An omitted consumer discards that stream's chunks without changing
        capture, echo, or their policies. Exactly one consumer may own a reader
        at a time: a drain refuses a reader another drain owns or a manual read
        is awaiting, and acquires both readers or neither. A finished manual
        loop releases its reader, so reading a stream by hand and then draining
        is supported; an idle manual iterator is not identifiable and must not
        be left open across a drain.

        Parameters
        ----------
        stdout : ByteConsumer | None, default=None
            An asynchronous callback awaited once per stdout chunk, in order.
            ``None`` consumes and discards stdout.
        stderr : ByteConsumer | None, default=None
            The stderr counterpart of *stdout*.

        Returns
        -------
        StreamClosures
            Each stream's actual terminal closure. ``EOF`` means that stream
            delivered everything the drain received; ``READER_CLOSED`` and
            ``TRUNCATED_BY_SETTLEMENT`` mean it did not. A reader already ended
            or closed reports its earlier closure, so these values describe the
            readers, not proof that this call delivered every historical
            byte.

        Raises
        ------
        StreamClaimedError
            If either reader is already owned by another consumer. Neither
            reader is claimed when this is raised.
        LiveStreamError
            If a reader's drain or the supervisor failed. The original failure
            is chained as ``__cause__``.
        ConsumerCancelledError
            If a consumer ended cancelled while the caller was not cancelled.
        BaseException
            Whatever a consumer raised, unchanged. Cancelling the calling task
            propagates as ``asyncio.CancelledError`` once both helper tasks
            have stopped. Delivered chunks cannot be replayed, so the caller
            still owns continuing consumption or stopping the child.

        Examples
        --------
        >>> closures = await handle.drain(stdout=collect, stderr=collect)
        >>> assert closures.both_ended_cleanly()
        """  # ruff: ignore[docstring-extraneous-exception] - failures propagate from a reader or a consumer
        try:
            return await drain_streams(self._streams, stdout=stdout, stderr=stderr)
        except (LiveStreamError, ConsumerCancelledError, StreamClaimedError) as error:
            self._report_drain_failure(error)
            raise

    def _report_drain_failure(
        self, error: LiveStreamError | ConsumerCancelledError | StreamClaimedError
    ) -> None:
        """Report bounded metadata without letting logging replace the failure."""
        # A callback may raise these public types with arbitrary metadata. Only
        # known labels enter the record, including the exception category.
        # This synchronous diagnostic runs while unwinding a drain failure.
        # Even a handler raising SystemExit must leave that failure in charge.
        with contextlib.suppress(BaseException):
            value = error.stream
            if type(value) is EchoStream:
                value = value.value
            stream = (
                value
                if type(value) is str and value in {"stdout", "stderr"}
                else "unknown"
            )
            category = next(
                kind.__name__
                for kind in (
                    LiveStreamError,
                    ConsumerCancelledError,
                    StreamClaimedError,
                )
                if isinstance(error, kind)
            )
            fields = {
                "cuprum_exec_id": str(self._run.execution.observation.exec_id),
                "cuprum_stream": stream,
                "cuprum_error_type": category,
            }
            if isinstance(error, StreamClaimedError):
                owner = error.owner
                fields["cuprum_owner"] = (
                    owner
                    if type(owner) is str
                    and owner in {"the drain helper", "another consumer"}
                    else "unknown"
                )
            _LOGGER.warning(
                "live_byte_drain_failed exec_id=%s stream=%s error=%s",
                fields["cuprum_exec_id"],
                stream,
                category,
                extra=fields,
            )

    async def terminate(self, *, grace: float | None = None) -> BytesCommandResult:
        """Stop the command gracefully, escalating if it does not comply.

        The live queues are released before the graceful signal, so a child
        that writes a shutdown trailer from its handler is not blocked behind
        a full queue. The configured capture policy continues during shutdown:
        full capture keeps the trailer, ``capture=False`` retains nothing, and
        a bounded policy keeps only its tail. Live readers may report
        truncation from this point on.

        Parameters
        ----------
        grace : float | None, default=None
            Seconds between the graceful signal and the forced one. Defaults
            to the execution context's cancel grace.

        Returns
        -------
        BytesCommandResult
            The ended command's outcome, including the output it wrote while
            shutting down.
        """
        return await super().terminate(grace=grace)

    async def kill(self) -> BytesCommandResult:
        """Stop the command immediately, without a grace period.

        The live queues are released first, for the same reason as
        :meth:`terminate`, although an immediate stop leaves the child no
        opportunity to write after the signal.

        Returns
        -------
        BytesCommandResult
            The ended command's outcome.
        """
        return await super().kill()

    async def wait(
        self,
        *,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout]  # The deadline bounds this call, and asyncio.timeout cannot serve an awaitable a handle owns.
    ) -> BytesCommandResult:
        """Wait for the command to finish and return its byte-exact outcome.

        The first caller to arrive settles the run; every later caller awaits
        the same settlement and sees the same outcome, so calling this
        repeatedly or concurrently is safe and reports one result.

        Parameters
        ----------
        timeout : float | None, default=None
            Seconds to allow the command to finish. Expiry stops the child the
            way a timed-out ``run()`` does and raises
            :class:`~cuprum.sh.TimeoutExpired` carrying the bytes captured
            before the deadline. ``None`` falls back to the deadline
            :meth:`SafeCmd.start_bytes` resolved for this handle, and to no
            deadline at all when it resolved none.

        Returns
        -------
        BytesCommandResult
            The command's outcome once it has exited.

        Raises
        ------
        TimeoutExpired
            If *timeout*, or the deadline ``start_bytes()`` resolved, elapsed
            before the command finished.
        LiveStreamError
            If a stream consumer or the supervisor failed. The failed reader
            reports ``FAILED`` and the other is truncated.
        """  # ruff: ignore[docstring-extraneous-exception] - both errors propagate from settlement
        deadline = self._run.default_timeout if timeout is None else timeout
        return await self._settlement.outcome(deadline)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Settle the child on exit, within the context's teardown bound.

        The stop and the settle are the shared base's, unchanged, until a
        caller opts in with
        :attr:`~cuprum.sh.ExecutionContext.teardown_timeout`. With the field
        left ``None`` this delegates straight to the base and the contract is
        exactly what every handle has today: the block waits for cleanup, and a
        teardown failure with no block exception is raised.

        A bound runs the same pair under a ceiling. When the ceiling expires the
        caller is released and a supervised task finishes the teardown, which is
        why the child is still reaped. The bound is the caller's alone: it does
        not shorten ``cancel_grace``, does not skip the ``SIGKILL``, and does
        not bound the child.

        Never suppresses: the block's own exception reaches the caller
        unchanged, and a cancellation the caller absorbed is re-raised — see
        :func:`~cuprum._process_handle.settle._settle_teardown_bounded`.
        """
        bound = self._run.execution.ctx.teardown_timeout
        if bound is None:
            await super().__aexit__(exc_type, exc, traceback)
            return
        await _settle_teardown_bounded(
            self._stop(None),
            self._settlement.outcome,
            exc,
            bound=_TeardownBound(
                timeout=bound,
                observation=self._run.execution.observation,
                pid=self._run.process.pid,
            ),
        )
