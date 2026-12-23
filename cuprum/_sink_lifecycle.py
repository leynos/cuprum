"""Own the sink session lifecycle shared by command and pipeline runs.

Their configuration paths use the sink bracket to resolve opening, frame and
close operations, delegating adapter calls to the session-operation helpers and
bounded ownership to the delivery worker.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import threading
import typing as typ

from cuprum._bounded_opening import _BoundedOpening
from cuprum._sink_session_operations import (
    _close_sink_session,
    _open_sink_session,
    _ScheduledClose,
)
from cuprum.events import TerminalOutcome
from cuprum.sinks import base as sinks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._bounded_delivery import BoundedDelivery, _DeliveryWorker
    from cuprum._bounded_opening import _OpenedSession
    from cuprum._result_types import _AnyCommandResult
    from cuprum.sh import SafeCmd

_DEFAULT_LABEL_SEPARATOR = ": "


def _run_label(cmd: SafeCmd) -> str:
    """Build the bounded display label for one run.

    Derived from catalogue metadata as ``"<project>: <program>"``. Never
    includes argv: catalogue membership does not make arguments safe to print,
    so secrets cannot leak into the label here. An adapter that wants a
    different label applies its own configuration inside ``open_session``;
    this layer deliberately reads nothing but the declared protocol, so an
    adapter's private attributes cannot reach the shared lifecycle.

    Returns
    -------
    str
        The bounded display label for the run.
    """
    return f"{cmd.project.name}{_DEFAULT_LABEL_SEPARATOR}{cmd.program}"


def _command_session_start(cmd: SafeCmd) -> sinks.SessionStart:
    """Build the session start that frames one single-command run."""
    return sinks.SessionStart(
        label=_run_label(cmd),
        argv=cmd.argv_with_program,
    )


def _close_inline(bracket: _SinkBracket, outcome: sinks.SessionOutcome) -> None:
    """Preserve synchronous closure until a worker takes ownership."""
    _close_sink_session(bracket._take_session(), outcome=outcome)


@dc.dataclass(slots=True)
class _SessionRoutes:
    """Keep opening-time bindings independent of terminal session transfer."""

    bindings: tuple[tuple[object, typ.IO[str]], ...] | None = None

    def bind(self, worker: _DeliveryWorker, opened: _OpenedSession) -> None:
        """Preserve destination identity even when both streams share a sink."""
        _, destinations = opened
        self.bindings = tuple(
            (source, typ.cast("typ.IO[str]", destinations[stream]))
            for stream, source in worker.destinations.items()
        )

    def resolve(
        self, fallback: typ.IO[str], session: sinks.OutputSession | None
    ) -> typ.IO[str]:
        """Use pinned bounded routes or the inline session's current log."""
        if self.bindings is not None:
            return next(
                (target for source, target in self.bindings if source is fallback),
                fallback,
            )
        if session is None or getattr(session, "redirects_echo", True) is False:
            return fallback
        return session.log


@dc.dataclass(slots=True)
class _SinkBracket:
    """The take-once owner of one run's presentation-sink session.

    Error cleanup can race normal completion. Taking the session under
    the state lock preserves the first outcome and prevents duplicate frames.
    The worker and routes belong here because adoption transfers the session,
    its resolved destinations and its sole finalizer together.

    Attributes
    ----------
    session:
        The active session, or ``None`` when no sink was configured or the
        adapter declined activation. Stream routing reads it; closing clears
        it.
    """

    session: sinks.OutputSession | None
    opening: _BoundedOpening | None = dc.field(default=None, init=False)
    _routes: _SessionRoutes = dc.field(default_factory=_SessionRoutes, init=False)
    _worker: _DeliveryWorker | None = dc.field(default=None, init=False, repr=False)
    delivery: BoundedDelivery | None = None
    writer_lock: threading.Lock = dc.field(
        default_factory=threading.Lock,
        repr=False,
    )
    _state_lock: threading.Lock = dc.field(
        default_factory=threading.Lock,
        repr=False,
    )
    _opened: bool = dc.field(default=False, init=False, repr=False)

    _closer: cabc.Callable[[_SinkBracket, sinks.SessionOutcome], None] = dc.field(
        default=_close_inline, init=False, repr=False, compare=False
    )

    @classmethod
    def open(
        cls,
        sink: sinks.OutputSink | None,
        start: sinks.SessionStart,
        *,
        stderr: typ.IO[str],
        delivery: BoundedDelivery | None = None,
    ) -> _SinkBracket:
        """Open the run's session, if any, under a fresh bracket.

        Called once per invocation before the subprocess starts. An adapter
        that declines activation leaves the bracket empty and the run keeps
        the plain destinations.

        Returns
        -------
        _SinkBracket
            The bracket owning this run's session, which may be empty.
        """
        bracket = cls(None)
        bracket.open_session(
            sink,
            start,
            stderr=stderr,
            delivery=delivery,
        )
        return bracket

    def open_session(
        self,
        sink: sinks.OutputSink | None,
        start: sinks.SessionStart,
        *,
        stderr: typ.IO[str],
        delivery: BoundedDelivery | None = None,
    ) -> None:
        """Open this bracket's session in place, at most once.

        Parameters
        ----------
        sink : sinks.OutputSink | None
            The configured adapter, or ``None`` when the run has none.
        start : sinks.SessionStart
            The session start describing this run.
        stderr : IO[str]
            Default framing stream captured by the caller.
        delivery : BoundedDelivery | None, default=None
            A policy selects worker ownership even when its grace is omitted.

        Raises
        ------
        RuntimeError
            If this bracket has already opened its session. Opening twice
            would duplicate the adapter's framing, and the take-once close
            guards only the far end of the lifecycle.
        """
        with self._state_lock:
            if self._opened:
                msg = "a sink bracket opens its session at most once"
                raise RuntimeError(msg)
            self._opened = True
            self.delivery = delivery
        if delivery is not None and sink is not None:
            self.opening = _BoundedOpening(sink, start, stderr=stderr)
            self._closer = _SinkBracket._abandon_opening
            return
        session = _open_sink_session(sink, start)
        with self._state_lock:
            self.session = session

    @property
    def worker(self) -> _DeliveryWorker | None:
        """The run's delivery owner, if configured."""
        return self._worker

    def attach_worker(self, worker: _DeliveryWorker) -> None:
        """Keep this session's terminal operations on its charged worker."""
        self._worker = worker
        if self.opening is not None:
            self.opening.worker = worker
        else:
            self._closer = _SinkBracket.close_bounded
        if self.session is not None:
            worker.adopt_opening(worker.destinations)

    def adopt_opening(
        self,
        worker: _DeliveryWorker,
        opened: _OpenedSession,
    ) -> None:
        """Adopt a claimed session and its routing before starting any drain."""
        self.session, destinations = opened
        self.opening = None
        self._closer = _SinkBracket.close_bounded
        self._routes.bind(worker, opened)
        worker.adopt_opening(destinations if self.session is not None else None)

    def resolve_destination(self, fallback: typ.IO[str]) -> typ.IO[str]:
        """Return the active session's log destination, or *fallback*.

        Sessions normally frame mirrored output through their log. An
        annotation-only session may opt to preserve the caller's per-stream
        echo destinations by exposing ``redirects_echo = False``; sessions
        without that optional hint keep the original routing behaviour.

        Parameters
        ----------
        fallback : typ.IO[str]
            The destination to use when no session is active.

        Returns
        -------
        typ.IO[str]
            The session's log destination, or *fallback*.
        """
        return self._routes.resolve(fallback, self.session)

    def close(self, *, outcome: sinks.SessionOutcome) -> None:
        """Finalize the owned session, recording *outcome* on the way out.

        Parameters
        ----------
        outcome : sinks.SessionOutcome
            The terminal report for the run.
        """
        self._closer(self, outcome)

    def _abandon_opening(self, _outcome: sinks.SessionOutcome) -> None:
        """Retire an unclaimed session on its original worker."""
        if self.opening is not None:
            self.opening.abandon()

    def _take_session(self) -> sinks.OutputSession | None:
        """Transfer the session out of the bracket exactly once."""
        with self._state_lock:
            session, self.session = self.session, None
        return session

    async def aclose(self, *, outcome: sinks.SessionOutcome) -> None:
        """Close a bounded run's session off-loop after its worker settles."""
        if self.delivery is None or self.session is None:
            self.close(outcome=outcome)
            return
        close = self._schedule_close(outcome, None)
        if close is not None:
            await close.drain_then_close_async()

    def close_bounded(
        self,
        outcome: sinks.SessionOutcome,
        *,
        grace: float | None = None,
    ) -> None:
        """Schedule one serialized daemon close and wait at most *grace*."""
        close = self._schedule_close(outcome, grace)
        if close is not None:
            close.drain_then_close()

    def _schedule_close(
        self, outcome: sinks.SessionOutcome, grace: float | None
    ) -> _ScheduledClose | None:
        """Transfer one owned session before the first settlement wait."""
        if self._worker is None:
            if self.session is None:
                return None
            msg = "a bounded session requires an admitted worker owner"
            raise RuntimeError(msg)
        session = self._take_session()
        if session is None:
            return None
        if grace is None and self.delivery is not None:
            grace = self.delivery.drain_grace_s
        close = _ScheduledClose(
            self._worker,
            session,
            outcome,
            grace,
        )
        close.schedule()
        return close


def _outcome_for_result(result: _AnyCommandResult) -> sinks.SessionOutcome:
    """Map a completed command's result onto the terminal-outcome set.

    Either result class is accepted: both declare ``exit_code``, which is the
    only field this reads, so the terminal outcome is the same fact whichever
    mode reported it. A pipeline stage is not one of these — its bracket is the
    pipeline's, opened around every stage at once.

    Returns
    -------
    sinks.SessionOutcome
        The terminal outcome, tagged with the run's exit code.
    """
    outcome = (
        TerminalOutcome.EXIT_ZERO
        if result.exit_code == 0
        else TerminalOutcome.EXIT_NONZERO
    )
    return sinks.SessionOutcome(outcome=outcome, exit_code=result.exit_code)


def _outcome_for_error(error: BaseException) -> sinks.SessionOutcome:
    """Map a run's terminal error onto the terminal-outcome set.

    The execution layer never passes exception text as the detail: only the
    bounded categorical categories below reach the adapter, so exception
    messages and argv cannot leak into workflow-log annotations.

    Returns
    -------
    sinks.SessionOutcome
        The terminal report for the run.
    """
    from cuprum.sh import TimeoutExpired

    match error:
        case TimeoutExpired():
            return sinks.SessionOutcome(
                outcome=TerminalOutcome.TIMEOUT,
                exit_code=None,
                detail="timeout",
            )
        case asyncio.CancelledError() | GeneratorExit():
            return sinks.SessionOutcome(outcome=TerminalOutcome.CANCELLED)
        case _:
            return sinks.SessionOutcome(outcome=TerminalOutcome.ERROR)


__all__ = [
    "_SinkBracket",
    "_close_sink_session",
    "_command_session_start",
    "_open_sink_session",
    "_outcome_for_error",
    "_outcome_for_result",
    "_run_label",
]
