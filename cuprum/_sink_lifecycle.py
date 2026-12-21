"""Shared presentation-sink session lifecycle for command and pipeline runs."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import functools
import threading
import typing as typ

from cuprum._bounded_delivery import _DELIVERY_DRAIN_GRACE_S, _DeliveryWorker
from cuprum._daemon_thread import _await_daemon_thread
from cuprum._delivery_settlement import _DeliverySettlement
from cuprum.events import TerminalOutcome
from cuprum.sinks import base as sinks
from cuprum.sinks.github_actions import _wait_for_annotations

if typ.TYPE_CHECKING:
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


@dc.dataclass(slots=True)
class _SinkBracket:
    """The take-once owner of one run's presentation-sink session.

    Attributes
    ----------
    session:
        The active session, or ``None`` when no sink was configured or the
        adapter declined activation. Stream routing reads it; closing clears
        it.
    """

    session: sinks.OutputSession | None
    _worker: _DeliveryWorker | None = dc.field(default=None, init=False, repr=False)
    bounded_delivery: bool = False
    delivery_grace_s: float | None = None
    writer_lock: threading.Lock = dc.field(
        default_factory=threading.Lock,
        repr=False,
    )
    _state_lock: threading.Lock = dc.field(
        default_factory=threading.Lock,
        repr=False,
    )
    _opened: bool = dc.field(default=False, init=False, repr=False)

    @classmethod
    def open(
        cls,
        sink: sinks.OutputSink | None,
        start: sinks.SessionStart,
        *,
        delivery_grace_s: float | None = None,
        bounded_delivery: bool = False,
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
            delivery_grace_s=delivery_grace_s,
            bounded_delivery=bounded_delivery,
        )
        return bracket

    def open_session(
        self,
        sink: sinks.OutputSink | None,
        start: sinks.SessionStart,
        *,
        delivery_grace_s: float | None = None,
        bounded_delivery: bool = False,
    ) -> None:
        """Open this bracket's session in place, at most once.

        Parameters
        ----------
        sink : sinks.OutputSink | None
            The configured adapter, or ``None`` when the run has none.
        start : sinks.SessionStart
            The session start describing this run.
        delivery_grace_s : float | None, default=None
            The drain grace for a run that mirrors output through a bounded
            delivery worker.
        bounded_delivery : bool, default=False
            Whether the run uses bounded delivery, which makes closing the
            session an off-loop, serialized operation.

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
            self.bounded_delivery = bounded_delivery
            self.delivery_grace_s = delivery_grace_s
        session = _open_sink_session(sink, start)
        with self._state_lock:
            self.session = session

    def attach_worker(self, worker: _DeliveryWorker) -> None:
        """Keep this session's terminal operations on its charged worker."""
        if self.session is not None:
            worker.settlement = _DeliverySettlement()
            self._worker = worker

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
        session = self.session
        if session is None or getattr(session, "redirects_echo", True) is False:
            return fallback
        return session.log

    def close(self, *, outcome: sinks.SessionOutcome) -> None:
        """Finalize the owned session, recording *outcome* on the way out.

        Parameters
        ----------
        outcome : sinks.SessionOutcome
            The terminal report for the run.
        """
        if self._worker is not None:
            self.close_bounded(outcome=outcome)
            return
        session = self._take_session()
        _close_sink_session(session, outcome=outcome)

    def _take_session(self) -> sinks.OutputSession | None:
        """Transfer the session out of the bracket exactly once."""
        with self._state_lock:
            session, self.session = self.session, None
        return session

    async def aclose(self, *, outcome: sinks.SessionOutcome) -> None:
        """Close a bounded run's session off-loop after its worker settles."""
        if not self.bounded_delivery or self.session is None:
            self.close(outcome=outcome)
            return
        if self._worker is not None:
            allowance = self._close_grace(None)
            settlement = self._request_close(outcome, allowance)
            if settlement is not None:
                await settlement.await_close(allowance)
            return
        await _await_daemon_thread(
            functools.partial(self.close_bounded, outcome=outcome),
        )

    def close_bounded(
        self,
        *,
        outcome: sinks.SessionOutcome,
        grace: float | None = None,
    ) -> None:
        """Schedule one serialized daemon close and wait at most *grace*."""
        if self._worker is not None:
            allowance = self._close_grace(grace)
            settlement = self._request_close(outcome, allowance)
            if settlement is not None:
                settlement.wait_close(allowance)
            return
        session = self._take_session()
        if session is None:
            return

        self._close_unattached(session, outcome, grace)

    def _close_unattached(
        self,
        session: sinks.OutputSession,
        outcome: sinks.SessionOutcome,
        grace: float | None,
    ) -> None:
        """Handle a setup failure before the delivery worker was attached."""
        finished = threading.Event()
        close_errors: list[BaseException] = []
        try:
            closer = threading.Thread(
                target=self._close_after_active_write,
                args=(session, outcome, finished, close_errors),
                name="cuprum-output-session-close",
                daemon=True,
            )
            closer.start()
        except BaseException:
            with self._state_lock:
                self.session = session
            raise
        wait_s = self._close_grace(grace)
        if finished.wait(wait_s) and close_errors:
            raise close_errors[0]

    def _request_close(
        self, outcome: sinks.SessionOutcome, grace: float
    ) -> _DeliverySettlement | None:
        """Transfer the take-once session to its worker before any wait."""
        worker = self._worker
        if worker is None:
            return None
        session = self._take_session()
        settlement = worker.settlement
        if session is not None and settlement is not None:
            settlement.request(
                functools.partial(_close_owned_session, session, outcome), grace
            )
            worker.close(0.0)
        return settlement if session is not None else None

    def _close_grace(self, grace: float | None) -> float:
        """Resolve the one bounded wait allowed for a session finalizer."""
        if grace is None:
            grace = self.delivery_grace_s
        return _DELIVERY_DRAIN_GRACE_S if grace is None else grace

    def _close_after_active_write(
        self,
        session: sinks.OutputSession,
        outcome: sinks.SessionOutcome,
        finished: threading.Event,
        close_errors: list[BaseException],
    ) -> None:
        """Serialize session close after writes and report any close failure."""
        try:
            with self.writer_lock:
                _close_sink_session(session, outcome=outcome)
        except BaseException as close_error:  # ruff: ignore[blind-except] - report every daemon close failure.
            close_errors.append(close_error)
        finally:
            finished.set()


def _open_sink_session(
    sink: sinks.OutputSink | None,
    start: sinks.SessionStart,
) -> sinks.OutputSession | None:
    """Open the presentation sink's session for this run, if any.

    Framing is the adapter's own business and is complete by the time it
    returns: the session's log destination is written before the subprocess
    starts, so child output can never appear above the adapter's opening
    frame. An adapter that declines activation returns ``None`` and the run
    keeps the plain destinations; there is no state to unwind in that case.

    Returns
    -------
    sinks.OutputSession | None
        The active session, or ``None`` when no sink is configured or the
        adapter declines activation.
    """
    if sink is None:
        return None
    return sink.open_session(start)


def _close_sink_session(
    session: sinks.OutputSession | None,
    *,
    outcome: sinks.SessionOutcome,
) -> None:
    """Finalize a presentation-sink session on any terminal path.

    Called during shielded cleanup so cancellation cannot abandon the close
    part-way. The adapter's ``close`` is idempotent by protocol, so a caller
    that inspects the result after the run cannot double-finalize the session.
    """
    if session is None:
        return
    session.close(outcome)


def _close_owned_session(
    session: sinks.OutputSession, outcome: sinks.SessionOutcome
) -> None:
    """Keep the original worker charged through deferred annotation publication."""
    _close_sink_session(session, outcome=outcome)
    _wait_for_annotations(session)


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
