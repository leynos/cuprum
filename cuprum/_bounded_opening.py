"""Own bounded sink initialization before subprocess creation.

The sink bracket uses this coordinator to open on its delivery worker, transfer
a timely session result, and retire late sessions on the original owner.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._delivery_admission import _DeliveryCapacityError
from cuprum._delivery_lifecycle import _record_delivery_event
from cuprum._delivery_startup import _DeliveryStartup, _OpeningTimeoutError
from cuprum._sink_session_operations import _close_owned_session
from cuprum._subprocess_deadline import _remaining_budget
from cuprum.echo_events import EchoErrorCategory, EchoStream
from cuprum.events import TerminalOutcome
from cuprum.sinks import base as sinks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._bounded_delivery import _DeliveryDestination, _DeliveryWorker
    from cuprum._pipeline_config import _PipelineRunConfig
    from cuprum._pipeline_types import _StageObservation
    from cuprum._sink_lifecycle import _SinkBracket
    from cuprum._subprocess_spawn import _SubprocessExecution
    from cuprum.sh import SafeCmd


type _OpenedSession = tuple[
    sinks.OutputSession | None, dict[EchoStream, _DeliveryDestination]
]


class _BoundedOpening:
    """Keep initialization and late retirement on the admitted delivery worker."""

    def __init__(
        self, sink: sinks.OutputSink, start: sinks.SessionStart, *, stderr: typ.IO[str]
    ) -> None:
        """Snapshot initialization before any worker can observe it."""
        self.worker: _DeliveryWorker | None = None
        self._sink = sink
        self._start = sinks._pin_session_start(sink, start, stderr)
        self._destinations: dict[EchoStream, _DeliveryDestination] = {}
        self._startup = _DeliveryStartup(self._open, _retire_late_session)

    def bind_destinations(
        self, routes: cabc.Mapping[EchoStream, _DeliveryDestination]
    ) -> cabc.Callable[[], bool]:
        """Snapshot the original routes and supply the worker entry point."""
        self._destinations = dict(routes)
        return self._startup.run

    def _open(
        self,
    ) -> tuple[sinks.OutputSession | None, dict[EchoStream, _DeliveryDestination]]:
        """Resolve every adapter property before transferring session ownership."""
        session = self._sink.open_session(self._start)
        try:
            destinations = self._destinations
            if session is not None and getattr(session, "redirects_echo", True):
                destination = session.log
                destinations = {
                    stream: typ.cast("_DeliveryDestination", destination)
                    for stream in destinations
                }
        except BaseException as error:
            try:
                _retire_late_session((session, {}))
            except BaseException as close_error:  # ruff: ignore[blind-except] - preserve initialization failure.
                error.add_note(
                    f"Session cleanup failed ({type(close_error).__name__})."
                )
            raise
        return session, destinations

    def abandon(self) -> None:
        """Detach a preparation failure without starting unused presentation."""
        self._startup.abandon()
        if self.worker is not None:
            self.worker.close(0.0)

    async def start_and_wait(self, remaining: float | None) -> _OpenedSession:
        """Start the session owner and await its result within the execution budget."""
        self._start_or_report_refusal()
        return await self._startup.claim_result(remaining)

    def _start_or_report_refusal(self) -> None:
        """Admit a worker or publish capacity exhaustion before propagating it."""
        if self.worker is None:
            msg = "bounded opening requires its delivery worker"
            raise RuntimeError(msg)

        try:
            self.worker.start()
        except _DeliveryCapacityError:
            _record_delivery_event(
                EchoStream.STDERR, EchoErrorCategory.CAPACITY_EXHAUSTED
            )
            raise


def _retire_late_session(opened: _OpenedSession) -> None:
    """Finalize an unclaimed session after its opening operation returns."""
    session, _destinations = opened
    if session is not None:
        _close_owned_session(
            session,
            sinks.SessionOutcome(outcome=TerminalOutcome.CANCELLED, detail="opening"),
        )


async def _prepare_presentation(
    bracket: _SinkBracket,
    configured_timeout: float | None,
    started_at: float,
    clock: cabc.Callable[[], float],
) -> None:
    """Spend the execution clock on initialization before any child exists."""
    worker = bracket.worker
    if worker is None:
        return
    remaining = _require_spawn_budget(configured_timeout, started_at, clock)
    opening = bracket.opening
    if opening is None:
        return
    try:
        opened = await opening.start_and_wait(remaining)
    except BaseException:
        opening.abandon()
        raise
    # Claim first so a failed deadline check still leaves one close owner.
    bracket.adopt_opening(worker, opened)
    _require_spawn_budget(configured_timeout, started_at, clock)


def _require_spawn_budget(
    timeout: float | None, started_at: float, clock: cabc.Callable[[], float]
) -> float | None:
    """Reject expired execution before starting presentation or spawning."""
    if timeout is None:
        return None
    remaining = _remaining_budget(
        configured_timeout=timeout, started_at=started_at, now=clock()
    )
    if remaining <= 0:
        raise _OpeningTimeoutError
    return remaining


def _raise_opening_timeout(
    error: _OpeningTimeoutError, timeout: float | None, command: object
) -> typ.Never:
    """Map only Cuprum's own deadline expiry to the public timeout contract."""
    from cuprum.sh import TimeoutExpired

    if timeout is None:
        raise error
    raise TimeoutExpired(cmd=command, timeout=timeout) from error


async def _prepare_execution_presentation(
    execution: _SubprocessExecution,
    started_at: float,
) -> _SubprocessExecution:
    """Initialize framing and refresh routing before this entry point spawns."""
    if execution.presentation is None:
        return execution
    try:
        await _prepare_presentation(
            execution.presentation,
            execution.timeout,
            started_at,
            execution.observation.monotonic_clock,
        )
    except _OpeningTimeoutError as error:
        _raise_opening_timeout(
            error, execution.timeout, execution.cmd.argv_with_program
        )
    return dc.replace(execution, sink_session=execution.presentation.session)


async def _prepare_pipeline_presentation(
    parts: tuple[SafeCmd, ...], config: _PipelineRunConfig, first: _StageObservation
) -> float:
    """Charge opening to stage one and surface expiry as a pipeline timeout."""
    started_at = first.monotonic_clock()
    bracket = config.sink_bracket
    try:
        await _prepare_presentation(
            bracket, config.timeout, started_at, first.monotonic_clock
        )
    except _OpeningTimeoutError as error:
        _raise_opening_timeout(
            error, config.timeout, tuple(cmd.argv_with_program for cmd in parts)
        )
    return started_at
