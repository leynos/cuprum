"""Subprocess timeout translation and exit-event accounting.

Owns the timeout dataclasses and errors, the translation of internal
timeouts into the public :class:`~cuprum.sh.TimeoutExpired`, and the
exit-event helpers shared by the timeout and normal completion paths.
"""

from __future__ import annotations

import dataclasses as dc
import time
import typing as typ

from cuprum._pipeline_types import _EventDetails, _ExecutionInvariantError
from cuprum._rusage import ChildResourceUsage, resource_usage_mode_for
from cuprum._subprocess_context import _sh_module

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _StreamPayload, _StreamPayloadPair


class _SubprocessInvariantError(_ExecutionInvariantError):
    """Raised when an internal subprocess-execution invariant is violated.

    Subclasses the shared package-level invariant error, which itself derives
    from :class:`RuntimeError`, while retaining a distinct type for subprocess
    failures.
    """


def _require_timeout(timeout: float | None, exc: BaseException) -> float:
    """Return ``timeout`` or fail loudly when none was configured."""
    if timeout is None:
        msg = "TimeoutError without a configured timeout"
        raise _SubprocessInvariantError(msg) from exc
    return timeout


@dc.dataclass(frozen=True, slots=True)
class _SubprocessTimeoutDetails:
    """Captured subprocess timeout details."""

    timeout: float
    stdout: _StreamPayload | None
    stderr: _StreamPayload | None
    exited_at: float


class _SubprocessTimeoutError(Exception):
    """Internal wrapper for subprocess timeouts with captured output."""

    def __init__(self, details: _SubprocessTimeoutDetails) -> None:
        """Store captured output and timing from the timed-out subprocess."""
        super().__init__(f"Execution exceeded {details.timeout}s timeout")
        self.timeout = details.timeout
        self.stdout = details.stdout
        self.stderr = details.stderr
        self.exited_at = details.exited_at


def _get_exit_code(process: asyncio.subprocess.Process) -> int:
    """Return the process exit code, defaulting to -1 if unavailable."""
    return process.returncode if process.returncode is not None else -1


@dc.dataclass(frozen=True, slots=True)
class _ExitEventDetails:
    """Parameters for emitting an exit event.

    ``resource_usage`` carries the terminal child measurements when a caller
    obtained them; a caller that has none leaves it ``None`` and the event
    reports ``unavailable`` rather than implying a measured zero.
    """

    pid: int | None
    exit_code: int
    started_at: float
    exited_at: float
    resource_usage: ChildResourceUsage | None = None


def _emit_exit_event(
    observation: _StageObservation,
    details: _ExitEventDetails,
) -> None:
    """Emit an exit event with process details, duration, and resource usage."""
    usage = details.resource_usage
    observation.emit(
        "exit",
        _EventDetails(
            pid=details.pid,
            exit_code=details.exit_code,
            duration_s=max(0.0, details.exited_at - details.started_at),
            max_rss_bytes=None if usage is None else usage.max_rss_bytes,
            user_cpu_seconds=None if usage is None else usage.user_cpu_seconds,
            system_cpu_seconds=None if usage is None else usage.system_cpu_seconds,
            resource_usage_mode=resource_usage_mode_for(usage),
        ),
    )


@dc.dataclass(frozen=True, slots=True)
class _TimeoutContext:
    """Context information for a timeout exception."""

    cmd_argv: tuple[str, ...]
    timeout: float
    stdout: _StreamPayload | None
    stderr: _StreamPayload | None


def _raise_timeout_expired(
    timeout_ctx: _TimeoutContext,
    exc: BaseException,
) -> typ.NoReturn:
    """Raise TimeoutExpired with captured output and chain the original exception."""
    raise _sh_module().TimeoutExpired(
        cmd=timeout_ctx.cmd_argv,
        timeout=timeout_ctx.timeout,
        output=timeout_ctx.stdout,
        stderr=timeout_ctx.stderr,
    ) from exc


@dc.dataclass(frozen=True, slots=True)
class _SubprocessTimeoutContext:
    """Context for handling subprocess timeout exceptions."""

    execution: _SubprocessExecution
    process: asyncio.subprocess.Process
    started_at: float
    stdout_text: _StreamPayload | None
    stderr_text: _StreamPayload | None


@dc.dataclass(frozen=True, slots=True)
class _TimeoutFallback:
    """Fields for resolving a bare ``TimeoutError`` into a timeout payload.

    The stream-timeout path captures its own payload, but a bare
    ``TimeoutError`` carries none, so these are the caller-supplied fallbacks:
    the configured timeout, the captured stdout/stderr, and the clock reading
    taken as the exit time.
    """

    configured_timeout: float | None
    stdout: _StreamPayload | None
    stderr: _StreamPayload | None
    exited_at: float


def _resolve_timeout_payload(
    exc: TimeoutError | _SubprocessTimeoutError,
    fallback: _TimeoutFallback,
) -> _SubprocessTimeoutDetails:
    """Resolve the timeout payload from either timeout variant."""
    # This is the pure timeout-payload seam behind _handle_subprocess_timeout.
    # A _SubprocessTimeoutError already carries a captured payload from the
    # stream-timeout path, so it is used verbatim. A bare TimeoutError is
    # resolved from ``fallback`` — whose configured timeout must be present (a
    # missing one is an internal invariant violation). Either branch yields a
    # concrete ``timeout``, so the resulting TimeoutExpired report is
    # consistent regardless of which path timed out.
    match exc:
        case _SubprocessTimeoutError(
            timeout=timeout,
            stdout=stdout,
            stderr=stderr,
            exited_at=exited_at,
        ):
            return _SubprocessTimeoutDetails(
                timeout=timeout,
                stdout=stdout,
                stderr=stderr,
                exited_at=exited_at,
            )
        case _:
            return _SubprocessTimeoutDetails(
                timeout=_require_timeout(fallback.configured_timeout, exc),
                stdout=fallback.stdout,
                stderr=fallback.stderr,
                exited_at=fallback.exited_at,
            )


def _handle_subprocess_timeout(
    ctx: _SubprocessTimeoutContext,
    exc: TimeoutError | _SubprocessTimeoutError,
) -> typ.NoReturn:
    """Handle a subprocess timeout by emitting exit event and raising TimeoutExpired."""
    payload = _resolve_timeout_payload(
        exc,
        _TimeoutFallback(
            configured_timeout=ctx.execution.timeout,
            stdout=ctx.stdout_text,
            stderr=ctx.stderr_text,
            exited_at=time.perf_counter(),
        ),
    )

    exit_code = _get_exit_code(ctx.process)
    _emit_exit_event(
        ctx.execution.observation,
        _ExitEventDetails(
            pid=ctx.process.pid,
            exit_code=exit_code,
            started_at=ctx.started_at,
            exited_at=payload.exited_at,
            # Deliberately left unmeasured: this path signals the child and
            # hands it to the timeout teardown rather than reaping it here, so
            # there is no attributable usage to report. The event says
            # ``unavailable`` instead of reporting zeros that would read as a
            # child that consumed nothing.
        ),
    )
    _raise_timeout_expired(
        _TimeoutContext(
            cmd_argv=ctx.execution.cmd.argv_with_program,
            timeout=payload.timeout,
            stdout=payload.stdout,
            stderr=payload.stderr,
        ),
        exc,
    )


class _SettledExit(typ.Protocol):
    """The exit facts a completion record carries once its run has settled.

    A protocol rather than a required base class so the records the three
    completion paths already return — the direct run's
    :class:`~cuprum._subprocess_outcome._DirectCompletion`, the line stream's
    settled drains, and the handle's outcome — can be reported without each
    growing an inheritance relationship to a reporting helper.

    The members are read-only properties, not plain annotations. Every record
    that satisfies this protocol is a frozen dataclass, and a writable member
    would make the protocol invariant in its type: a frozen ``exit_code: int``
    is not assignable to a member that promises to accept writes of ``int``.
    """

    @property
    def exit_code(self) -> int:
        """The child's exit code, or the signal that ended it, negated."""

    @property
    def exited_at(self) -> float:
        """The monotonic instant the child's exit was observed."""


def _emit_run_exit_event(
    execution: _SubprocessExecution,
    settled: _SettledExit,
    *,
    pid: int | None,
    resource_usage: ChildResourceUsage | None = None,
) -> None:
    """Emit the exit event for a run the caller has just finished timing.

    The three completion paths — direct, streamed, and handle — all report the
    same facts about the child, and each would otherwise rebuild the details
    record. Naming them once here keeps the event's shape in step with the
    reader that projects it, and makes the optional measurement an explicit
    omission rather than a field a caller might forget to pass.

    The time base is read from the stamped execution bundle rather than taken
    as an argument. ``_start_owned_process`` stamps the bundle with exactly the
    reference the run was timed from, so the event's duration is measured
    against the same clock as the result's — a second, separately passed
    reference is what would let the two disagree.

    ``resource_usage`` stays ``None`` when the caller obtained no measurement;
    the event then reports it as unavailable instead of as a measured zero.
    """
    _emit_exit_event(
        execution.observation,
        _ExitEventDetails(
            pid=pid,
            exit_code=settled.exit_code,
            started_at=execution.started_at,
            exited_at=settled.exited_at,
            resource_usage=resource_usage,
        ),
    )


def _translate_run_timeout(
    execution: _SubprocessExecution,
    process: asyncio.subprocess.Process,
    payloads: _StreamPayloadPair,
    exc: TimeoutError | _SubprocessTimeoutError,
) -> typ.NoReturn:
    """Report a run's expiry from the run's own fields.

    Every caller reporting a live run's expiry has the same values to hand —
    the execution bundle, the process, the run's own time base, and the two
    payloads captured so far — and each would otherwise rebuild the same
    context. Building that record here keeps the field-to-field agreement in
    one place, so a run cannot be reported with another run's exit clock or
    with one stream's output in the other's slot.

    The payloads arrive in the stdout-then-stderr order every pair in this
    library uses, so a caller that captured nothing passes ``(None, None)`` and
    cannot accidentally transpose the two.

    Raises
    ------
    TimeoutExpired
        A timeout always ends the call this way. It is raised by
        :func:`_raise_timeout_expired`, which this helper reaches through
        :func:`_handle_subprocess_timeout`, so the linter cannot see the
        ``raise`` in this frame.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by _raise_timeout_expired below
    _handle_subprocess_timeout(
        _SubprocessTimeoutContext(
            execution=execution,
            process=process,
            started_at=execution.started_at,
            stdout_text=payloads[0],
            stderr_text=payloads[1],
        ),
        exc,
    )


def _timeout_timestamp(
    observed: float | None = None,
    *,
    clock: cabc.Callable[[], float] = time.perf_counter,
) -> float:
    """Supply a clock reading only if the caller has no recorded exit."""
    return clock() if observed is None else observed


def _handle_stream_timeout(
    exc: TimeoutError,
    *,
    payloads: _StreamPayloadPair,
    timeout: float | None,
    exited_at: float,
) -> typ.NoReturn:
    """Raise ``_SubprocessTimeoutError`` carrying pre-drained stream output.

    The caller drains the stream consumers exactly once and passes the decoded
    stdout/stderr pair here, so a timeout preserves whatever output was captured
    before it fired. ``timeout`` is carried metadata, not a deadline this
    function awaits on; it records the timeout the caller configured so it can
    populate the raised error. ``exited_at`` preserves an exit reading the
    caller already observed or supplied through ``_timeout_timestamp``.
    The function is synchronous, so
    ``ASYNC109`` does not apply to that parameter name.

    Raises
    ------
    _SubprocessInvariantError
        If no timeout was configured, signalling an internal inconsistency.
    _SubprocessTimeoutError
        Wrapping the captured stdout/stderr once the timeout is resolved.
    """  # ruff: ignore[docstring-extraneous-exception] - _SubprocessInvariantError propagates from _require_timeout
    raise _SubprocessTimeoutError(
        _SubprocessTimeoutDetails(
            timeout=_require_timeout(timeout, exc),
            stdout=payloads[0],
            stderr=payloads[1],
            exited_at=exited_at,
        ),
    ) from exc


__all__ = [
    "_ExitEventDetails",
    "_SettledExit",
    "_SubprocessInvariantError",
    "_SubprocessTimeoutContext",
    "_SubprocessTimeoutDetails",
    "_SubprocessTimeoutError",
    "_TimeoutContext",
    "_TimeoutFallback",
    "_emit_exit_event",
    "_emit_run_exit_event",
    "_get_exit_code",
    "_handle_stream_timeout",
    "_handle_subprocess_timeout",
    "_raise_timeout_expired",
    "_require_timeout",
    "_resolve_timeout_payload",
    "_timeout_timestamp",
    "_translate_run_timeout",
]
