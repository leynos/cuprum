"""Run sink session operations under the presentation owner's serialization lock.

The sink bracket uses these adapter-facing helpers to frame, flush and close
sessions after ordered worker delivery, while keeping sink calls out of event-
loop teardown.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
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
