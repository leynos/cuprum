"""Pre-spawn ownership of a bounded sink's initialization."""

from __future__ import annotations

import copy
import dataclasses as dc
import sys
import typing as typ

from cuprum._delivery_startup import _DeliveryStartup, _OpeningTimeoutError
from cuprum.events import TerminalOutcome
from cuprum.sinks import base as sinks
from cuprum.sinks.github_actions import GitHubActionsSink

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._bounded_delivery import _DeliveryDestination, _DeliveryWorker
    from cuprum._pipeline_config import _PipelineRunConfig
    from cuprum._pipeline_types import _StageObservation
    from cuprum._sink_lifecycle import _SinkBracket
    from cuprum._subprocess_spawn import _SubprocessExecution
    from cuprum.echo_events import EchoStream
    from cuprum.sh import RunOutputOptions, SafeCmd


type _OpenedSession = tuple[
    sinks.OutputSession | None, dict[EchoStream, _DeliveryDestination]
]


class _BoundedOpening:
    """Keep initialization and late retirement on the admitted delivery worker."""

    def __init__(self, sink: sinks.OutputSink, start: sinks.SessionStart) -> None:
        """Snapshot initialization before any worker can observe it."""
        self.worker: _DeliveryWorker | None = None
        if type(sink) is GitHubActionsSink:
            sink = copy.copy(sink)
            if sink.destination is None:
                sink.destination = sys.stderr
        self._sink, self._start = sink, start
        self.destinations: dict[EchoStream, _DeliveryDestination] = {}
        self.startup = _DeliveryStartup(self._open, _retire_late_session)

    def _open(
        self,
    ) -> tuple[sinks.OutputSession | None, dict[EchoStream, _DeliveryDestination]]:
        """Resolve every adapter property before transferring session ownership."""
        session = self._sink.open_session(self._start)
        try:
            destinations = self.destinations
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
        self.startup.abandon()
        if self.worker is not None:
            self.worker.close(0.0)

    async def wait(self, remaining: float | None) -> _OpenedSession:
        """Admit opening and await its result within the execution remainder."""
        if self.worker is None:
            msg = "bounded opening requires its delivery worker"
            raise RuntimeError(msg)
        self.worker.start()
        return await self.startup.wait(remaining)


def _retire_late_session(opened: _OpenedSession) -> None:
    """Finalize an unclaimed session after its opening operation returns."""
    from cuprum._sink_lifecycle import _close_owned_session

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
    worker = bracket._worker
    if worker is None:
        return
    opening = bracket.opening
    if opening is None:
        return
    remaining = _opening_budget(configured_timeout, started_at, clock)
    try:
        session, destinations = await opening.wait(remaining)
    except BaseException:
        opening.abandon()
        raise
    bracket.session = session
    bracket.opening = None
    bracket.routes = tuple(
        (source, typ.cast("typ.IO[str]", destinations[stream]))
        for stream, source in worker.destinations.items()
    )
    worker.destinations = destinations
    bracket.attach_worker(worker)
    _opening_budget(configured_timeout, started_at, clock)


def _opening_budget(
    timeout: float | None, started_at: float, clock: cabc.Callable[[], float]
) -> float | None:
    """Reject expired execution before starting presentation or spawning."""
    from cuprum._subprocess_deadline import _remaining_budget

    if timeout is None:
        return None
    remaining = _remaining_budget(
        configured_timeout=timeout, started_at=started_at, now=clock()
    )
    if remaining <= 0:
        raise _OpeningTimeoutError
    return remaining


def _has_presentation(output: RunOutputOptions) -> bool:
    """Detect configured presentation independently of capture and timeout."""
    return any((
        any(output.resolved_echo),
        output.sink is not None,
        output.idle_after is not None,
    ))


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
) -> _PipelineRunConfig:
    """Charge opening to stage one and surface expiry as a pipeline timeout."""
    started_at = first.monotonic_clock()
    bracket = config.sink_bracket
    try:
        if bracket._worker is not None and bracket.opening is None:
            _opening_budget(config.timeout, started_at, first.monotonic_clock)
        await _prepare_presentation(
            bracket, config.timeout, started_at, first.monotonic_clock
        )
    except _OpeningTimeoutError as error:
        _raise_opening_timeout(
            error, config.timeout, tuple(cmd.argv_with_program for cmd in parts)
        )
    return dc.replace(config, presentation_started_at=started_at)
