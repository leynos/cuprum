"""Run sink session operations under the presentation owner's serialization lock.

The sink bracket uses these adapter-facing helpers to frame, flush and close
sessions after ordered worker delivery, while keeping sink calls out of event-
loop teardown.
"""

from __future__ import annotations

import functools
import typing as typ

from cuprum._bounded_delivery import _DELIVERY_DRAIN_GRACE_S
from cuprum._delivery_drain import _drain_delivery

if typ.TYPE_CHECKING:
    from cuprum._bounded_delivery import _DeliveryWorker
    from cuprum.sinks import base as sinks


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
    wait = getattr(session, "wait_settled", None)
    if wait is not None:
        wait()


class _ScheduledClose:
    """Schedule an owned finalizer before handing its waiter to the bracket."""

    def __init__(
        self,
        worker: _DeliveryWorker,
        session: sinks.OutputSession,
        outcome: sinks.SessionOutcome,
        grace: float | None,
    ) -> None:
        """Use the original worker and the remainder of its drain allowance."""
        settlement = worker.settlement
        if settlement is None:
            msg = "bounded session has no settlement owner"
            raise RuntimeError(msg)
        self._grace = _DELIVERY_DRAIN_GRACE_S if grace is None else grace
        self._settlement = settlement
        self._worker = worker
        self._finalize = functools.partial(_close_owned_session, session, outcome)

    def schedule(self) -> None:
        """Transfer finalization before a cancellable wait can begin."""
        self._settlement.request(self._finalize, self._grace)

    async def await_completion(self) -> None:
        """Observe the original settlement without holding the writer lock."""
        await _drain_delivery(self._worker, self._grace)
        await self._settlement.await_close(self._grace)

    def wait_for_completion(self) -> None:
        """Observe the same deadline from a synchronous cleanup path."""
        self._worker.close(self._grace)
        self._settlement.wait_close(self._grace)
