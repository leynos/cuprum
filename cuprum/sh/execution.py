"""Execution context, timeout, and stdin types for ``cuprum.sh``.

These types describe how a command or pipeline stage is run rather than what
it does: the environment overlay, working directory, process-group ownership,
cancellation grace periods, echo sinks, and encoding used to run it, alongside
the timeout exception and stdin payload types that accompany execution. The
``cuprum.sh`` package re-exports them.
"""

from __future__ import annotations

import collections.abc as cabc
import dataclasses as dc
import enum
import typing as typ
from pathlib import Path

from cuprum._enum_parse import parse_enum_member
from cuprum.context import EnvMode, UnsetType, _validate_timeout

type _EnvMapping = cabc.Mapping[str, str | UnsetType] | None
type _CwdType = str | Path | None

_DEFAULT_CANCEL_GRACE = 0.5
_DEFAULT_NATIVE_PUMP_CLEANUP_GRACE = 0.5


_DEFAULT_ENCODING = "utf-8"
_DEFAULT_ERROR_HANDLING = "replace"

__all__ = [
    "ExecutionContext",
    "ProcessGroupPolicy",
    "StdinInput",
    "StdinSource",
    "StdinSourceError",
    "StdinStream",
    "TimeoutExpired",
]


class ProcessGroupPolicy(enum.StrEnum):
    """Choose whether a run owns the process group its child starts.

    ``INHERIT`` is the default. The child joins the parent's process group and
    session, and teardown signals the direct child alone, so a run terminates
    exactly the process it spawned.

    ``OWN_GROUP`` gives the run ownership of a process group of its own. On
    POSIX the child is spawned with ``start_new_session=True``, which makes it
    the leader of a new session and a new process group, so the group is
    addressed by the child's own process identifier. Teardown then signals
    every member of that group, which lets a child's descendants reach
    end-of-file on inherited pipes instead of holding a timed-out run's drain
    open.

    The new session is inseparable from the ownership: the child does not
    inherit the caller's controlling terminal, so ``/dev/tty`` and its signals
    are not available initially. A session leader can later acquire an unused
    terminal with ``TIOCSCTTY``; an inherited stream still reaches the caller's,
    and a caller needing that session keeps ``INHERIT``.

    Ownership is bounded. A descendant that leaves the group deliberately —
    with ``setsid()`` or ``setpgid()`` — is outside it and outside the
    guarantee, as are the run's ancestors, its siblings, and any process that
    predates the spawn. Callers needing containment for a descendant that
    detaches its own session require a supervisor, a control group, or a
    container.

    ``OWN_GROUP`` is rejected with a :class:`ValueError` at spawn on Windows,
    which has no POSIX process group and no way to assign a Job Object
    atomically with process creation.
    """

    INHERIT = "inherit"
    OWN_GROUP = "own_group"


def _parse_process_group_policy(
    raw: ProcessGroupPolicy | str,
) -> ProcessGroupPolicy:
    """Coerce a raw policy value to a :class:`ProcessGroupPolicy` member.

    The pure parsing core behind :meth:`ExecutionContext.__post_init__`. It
    takes the raw value directly so a caller spelling the policy as a string
    gets the same validation a member does, and an unrecognized spelling is
    rejected here rather than silently resolving to a different policy.

    Parameters
    ----------
    raw:
        A :class:`ProcessGroupPolicy` member or its string value.

    Returns
    -------
    ProcessGroupPolicy
        The parsed policy.

    Raises
    ------
    ValueError
        If ``raw`` is not a known policy value.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError propagates from parse_enum_member
    return parse_enum_member(ProcessGroupPolicy, raw, field="process_group")


@dc.dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Execution parameters for SafeCmd runtime control.

    Attributes
    ----------
    env:
        Environment variable overlay applied to the subprocess. Under
        :class:`~cuprum.context.EnvMode`'s ``REPLACE`` policy it is the whole
        caller-supplied environment, but the child may still add variables of
        its own before its code runs.
    cwd:
        Working directory for the subprocess.
    cancel_grace:
        Seconds to wait after SIGTERM before escalating to SIGKILL.
    native_pump_cleanup_grace:
        Seconds to wait for a cancelled native-pump worker before its
        descriptor cleanup is deferred to its completion callback.
    timeout:
        Optional runtime timeout in seconds. ``None`` means no override.
    stdout_sink:
        Text sink for echoing stdout; defaults to the active ``sys.stdout``.
    stderr_sink:
        Text sink for echoing stderr; defaults to the active ``sys.stderr``.
        When no ``on_idle`` callback is supplied, it also receives the idle
        heartbeat's keepalive line, written and flushed synchronously on the
        run's event loop, so its ``write`` and ``flush`` must return promptly:
        a sink that blocks delays the run's stream reads, timeout handling,
        and cancellation. Hand a slow destination to a worker thread, an
        executor, or a genuinely non-blocking drain such as a queue fed with
        ``put_nowait``. A separate asyncio task on the run's own loop is not
        enough: draining that queue still competes with the parent's stream
        reads.
    encoding:
        Character encoding used when decoding subprocess output. UTF-8 by
        default, unlike :func:`subprocess.run` with ``text=True``, which uses
        the locale's unless UTF-8 Mode is on.
    errors:
        Decoding error handler. ``"replace"`` by default, unlike
        :func:`subprocess.run` with ``text=True``, whose strict handler raises.
    tags:
        Optional metadata attached to structured execution events.
    env_mode:
        Environment policy applied when rendering ``env`` for the subprocess.
    process_group:
        Whether the run owns the child's process group. ``INHERIT`` keeps the
        child in the parent's group and signals only the direct child on
        teardown; ``OWN_GROUP`` spawns the child as the leader of its own
        session and process group on POSIX and terminates that whole group.
        A member may be given either as a :class:`ProcessGroupPolicy` or as
        the string spelling of one, which ``__post_init__`` resolves to the
        member it names and rejects if it names none. See
        :class:`ProcessGroupPolicy`.
    teardown_timeout:
        Optional bound, in seconds, on the caller's wait for a live byte
        handle's ``async with`` teardown. ``None`` waits for that teardown to
        finish however long it takes, which is the contract every handle had
        before this option existed. A number bounds only *this caller*: when it
        expires, the stop, reap, and settlement continue under a supervised
        background task and the overrun is reported on the ``teardown_error``
        observe event with ``operation="reap"``. The child is therefore still
        reaped and no waiter is leaked, but a failure discovered after the
        bound reaches an operator through that event and the
        ``cuprum.lifecycle`` log record rather than being raised here.
        It bounds neither the child nor ``cancel_grace``: a child that does not
        act on ``SIGKILL`` keeps running, and the escalation to ``SIGKILL``
        still happens after the grace however small this bound is. Applies to
        ``start_bytes()`` handles; ``start()`` handles keep their wait-through
        teardown. See the users' guide for the full contract.

    """

    env: _EnvMapping = None
    cwd: _CwdType = None
    cancel_grace: float = _DEFAULT_CANCEL_GRACE
    native_pump_cleanup_grace: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE
    timeout: float | None = None
    stdout_sink: typ.IO[str] | None = None
    stderr_sink: typ.IO[str] | None = None
    encoding: str = _DEFAULT_ENCODING
    errors: str = _DEFAULT_ERROR_HANDLING
    tags: cabc.Mapping[str, object] | None = None
    env_mode: EnvMode = EnvMode.OVERLAY
    process_group: ProcessGroupPolicy | str = ProcessGroupPolicy.INHERIT
    # Last, so every established positional slot keeps its field. This one was
    # never positional before it existed, so appending rebinds nothing.
    teardown_timeout: float | None = None

    def __post_init__(self) -> None:
        """Normalize the process-group policy, then validate the cleanup graces.

        The field accepts a plain string so a caller can spell the policy as
        its value; ``__post_init__`` narrows it to a member, which every
        consumer in the execution layer then compares with ``is``. Without
        this step a string would compare unequal to every member and silently
        select the default, so a caller asking for an owned group would get
        the inherited one and no error to show for it.

        Raises
        ------
        ValueError
            If ``process_group`` names no member, or
            ``native_pump_cleanup_grace`` is not a valid grace period, or
            ``teardown_timeout`` is negative or not finite.
        """
        object.__setattr__(
            self,
            "process_group",
            _parse_process_group_policy(self.process_group),
        )
        cleanup_grace = _validate_timeout(
            self.native_pump_cleanup_grace,
            "ExecutionContext native_pump_cleanup_grace",
        )
        if cleanup_grace is None:
            msg = "ExecutionContext native_pump_cleanup_grace must not be None"
            raise ValueError(msg)
        object.__setattr__(self, "native_pump_cleanup_grace", cleanup_grace)
        # Coerced and range-checked here so a caller sees a rejected bound on
        # construction rather than on the teardown of a child it spent time
        # starting. ``None`` stays ``None``: it is the default wait-through
        # contract, not a zero-length bound.
        object.__setattr__(
            self,
            "teardown_timeout",
            _validate_timeout(self.teardown_timeout, "ExecutionContext"),
        )

    @property
    def resolved_process_group(self) -> ProcessGroupPolicy:
        """The policy behind the declared ``ProcessGroupPolicy | str`` field.

        ``__post_init__`` normalizes the field, but the declared type stays
        wide because a caller may spell the policy as a string. This is the
        narrow view the execution layer reads, so it never has to parse.

        Returns
        -------
        ProcessGroupPolicy
            The normalized policy member, never a string.
        """
        return _parse_process_group_policy(self.process_group)


class TimeoutExpired(TimeoutError):  # ruff: ignore[error-suffix-on-exception-name] - match subprocess.TimeoutExpired naming.
    """Raised when command execution exceeds the configured timeout."""

    def __init__(
        self,
        *,
        cmd: cabc.Sequence[str] | object,
        timeout: float,
        output: str | bytes | None = None,
        stderr: str | bytes | None = None,
    ) -> None:
        """Store the command, timeout, and any captured output."""
        super().__init__(f"Command {cmd!r} timed out after {timeout} seconds")
        self.cmd = cmd
        self.timeout = timeout
        self.output = output
        self.stderr = stderr

    @property
    def stdout(self) -> str | bytes | None:
        """Captured stdout, mirroring ``subprocess.TimeoutExpired``.

        Returns
        -------
        str | bytes | None
            Captured standard output, or ``None`` when no output was
            captured before expiry.
        """
        return self.output


@dc.dataclass(frozen=True, slots=True)
class StdinInput:
    """Caller-provided data to write to a subprocess's stdin pipe.

    Exactly one of *text* or *data* may be supplied.
    """

    text: str | None = None
    data: bytes | None = None

    def __post_init__(self) -> None:
        """Reject ambiguous stdin payloads."""
        if self.text is not None and self.data is not None:
            msg = "text and data cannot both be provided"
            raise ValueError(msg)

    def resolve(self, ctx: ExecutionContext) -> bytes | None:
        """Return the bytes payload, encoding *text* with *ctx* when needed.

        Parameters
        ----------
        ctx : ExecutionContext
            The execution context whose ``encoding`` and ``errors`` encode
            ``text`` when no raw ``data`` is set.

        Returns
        -------
        bytes | None
            The raw *data* payload, or *text* encoded with ``ctx.encoding``
            and ``ctx.errors``; ``None`` when neither field is set.

        Raises
        ------
        UnicodeEncodeError
            If ``text`` cannot be encoded with ``ctx.encoding`` under
            ``ctx.errors`` (for example, ``errors="strict"``).
        """  # ruff: ignore[docstring-extraneous-exception] - UnicodeEncodeError propagates from str.encode
        if self.text is not None:
            return self.text.encode(ctx.encoding, ctx.errors)
        return self.data


class StdinSourceError(Exception):
    """Raised when a streaming stdin producer or its encoder fails.

    A caller who supplies a :class:`StdinStream` sees failures from three
    sources wrapped in this type: the producer raising while being pulled, the
    producer yielding a value that is neither ``str`` nor ``bytes``, and the
    incremental encoder rejecting a ``str`` chunk. The original exception is
    chained as ``__cause__``, so the caller can still inspect it.

    The child is terminated before this is raised, and the run's stdin
    writer and pipe are finalized, so catching this type is enough to know
    that no writer outlives the run. Cancellation is *not* wrapped: an
    ``asyncio.CancelledError`` propagates unchanged, because it is a
    control-flow signal rather than a source failure.
    """


type StdinSource = StdinInput | StdinStream
"""Either a complete payload or a streaming producer."""


@dc.dataclass(frozen=True, slots=True)
class StdinStream:
    """A library-owned, pull-after-drain producer for stdin.

    Cuprum pulls one chunk from *chunks*, writes it to the child's stdin pipe,
    and waits for that write to drain before pulling the next. That is what
    lets a caller feed a child more data than they would ever hold in one
    buffer: the payload is never materialized whole. What it bounds is how far
    *ahead* the producer runs, not the size of a single chunk. While
    ``drain()`` waits, the chunk just pulled and its encoded payload are still
    in memory alongside the transport's write buffer and the OS pipe, so
    retained memory is roughly the largest chunk the producer yields plus those
    buffers. A caller who cares about peak memory should yield bounded-size
    chunks.

    The producer is advanced with ``aiter()``, so *chunks* may be any async
    iterable. ``str`` chunks are encoded with the run's
    :attr:`ExecutionContext.encoding` and :attr:`ExecutionContext.errors`,
    incrementally, so a multi-byte character split across two chunks is
    still encoded correctly. ``bytes`` chunks are written verbatim.

    Cuprum owns the producer for the duration of the run. On every exit path
    -- normal completion, producer failure, exceeding the timeout, and
    cancellation -- it closes the child's pipe and then calls the iterator's
    ``aclose()`` when the producer provides one. That order is deliberate: the
    pipe is cuprum's own resource and the child's EOF depends on the close
    reaching it, so releasing it first means a caller's cleanup, however slow,
    cannot hold the child's input open.

    Both steps are bounded. Closing the pipe gives a graceful shutdown a short
    window and then releases the transport unconditionally, because a writer
    whose grandchild holds the read end open would otherwise wait forever.
    The producer's ``aclose()`` gets the same window: a finalizer that suspends
    longer than that is *cancelled*, not waited out, and one that absorbs
    cancellation keeps working in the background. So cuprum bounds its own
    wait rather than promising that a caller's cleanup has completed. A caller
    therefore does not need to finalize their own generator; a caller must not
    yield from a generator that something else is concurrently driving.

    A child that closes its stdin early (``head`` is the canonical example)
    is normal rather than an error: the resulting ``BrokenPipeError`` is
    recorded as a ``stdin_error`` observation and the run continues to its
    exit code. Only producer and encoder failures raise
    :class:`StdinSourceError`.
    """

    chunks: cabc.AsyncIterable[str | bytes] | cabc.AsyncIterator[str | bytes]
    """The async iterable or iterator whose chunks become the child's stdin."""


def _resolve_stdin_source(
    stdin: StdinSource | None,
    ctx: ExecutionContext,
) -> bytes | StdinStream | None:
    """Resolve a caller's ``stdin=`` argument into what the spawn path needs.

    A payload resolves here, exactly as it always has, so the encoding error
    surfaces when the coroutine executes — before the spawn, and in the
    caller's own frame rather than from inside the writer task. It is not
    raised by the *call* to ``run()``, which only builds the coroutine. A
    stream stays unresolved: pulling it is the writer's job, and pulling it
    earlier would defeat the bound.

    Parameters
    ----------
    stdin : StdinSource | None
        The caller's argument, or ``None`` when no source was supplied. How a
        ``None`` resolves — end-of-file, an explicit pipe, or inheritance — is
        decided against the options, in
        :func:`~cuprum._stdio_plan._resolve_stdin_plan`.
    ctx : ExecutionContext
        The context whose encoding and error handling resolve a ``text``
        payload.

    Returns
    -------
    bytes | StdinStream | None
        The encoded payload, the stream to pull, or ``None`` when the caller
        supplied no source.
    """
    if stdin is None:
        return None
    if isinstance(stdin, StdinStream):
        return stdin
    return stdin.resolve(ctx)
