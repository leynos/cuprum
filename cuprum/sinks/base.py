"""Typed output-adapter protocol for presentation sinks.

An adapter opts a run into an alternative *presentation* of the parent-facing
output: framing, annotations, or routing. It never changes capture, success
semantics, or the returned result. The protocol is deliberately narrow — a
run opens a session, writes through the writers the session hands back, and
closes the session with a terminal outcome. All protocol knowledge (for
example, GitHub Actions workflow commands) stays inside the adapter
implementation, which is why :mod:`cuprum.sinks` has no Actions imports here.

Lifecycle contract for implementations:

1. :meth:`OutputSink.open_session` is called once per invocation, before the
   subprocess starts. It returns a fresh :class:`OutputSession` (or ``None``
   to decline activation for this run). Mutable framing state belongs to the
   session, never to the adapter instance, so one adapter can serve many
   sequential runs and concurrent runs remain independent.
2. The run writes child output and its own diagnostics through
   :attr:`OutputSession.log` only. Capture is unaffected.
3. :meth:`OutputSession.close` is called exactly once, on every terminal
   path — success, non-zero exit, timeout, cancellation, or an earlier
   failure — through the execution layer's shielded finalization. It must be
   idempotent in case a caller-inspected run is finalized twice.

An adapter is inactive for a run when it returns ``None`` from
``open_session``; the run then uses the plain destinations unchanged.
"""

from __future__ import annotations

import dataclasses as dc
import inspect
import typing as typ

from cuprum.events import TerminalOutcome


@dc.dataclass(frozen=True, slots=True)
class SessionStart:
    """Immutable inputs an adapter needs to frame one run.

    Attributes
    ----------
    label:
        Bounded, already-safe display label for the group (for example
        ``"project: program"``). The execution layer builds it from catalogue
        metadata, not from argv, so secrets never reach it.
    argv:
        The full command vector (program followed by arguments) the run will
        execute. Adapters that frame a run per command may use this directly.
        The GitHub Actions adapter uses it for a group title only when
        ``argv_title=True`` and no explicit ``title`` is set. It is
        caller-controlled input: an adapter that surfaces it opts the caller
        into displaying it.

    """

    label: str
    argv: tuple[str, ...]


@dc.dataclass(frozen=True, slots=True)
class SessionOutcome:
    """Immutable terminal report for one run.

    Attributes
    ----------
    outcome:
        The closed-set terminal category.
    exit_code:
        The actual exit code when the run produced one, otherwise ``None``.
        Adapters must not synthesize shell-style codes.
    detail:
        Optional bounded, categorical detail (for example ``"timeout"``).
        The execution layer never passes exception text or argv here.

    """

    outcome: TerminalOutcome
    exit_code: int | None = None
    detail: str | None = None


class OutputSession(typ.Protocol):
    """The write side of one active adapter run.

    Implementations keep their framing state here and remain safe for the
    serialized single-writer use the execution layer guarantees. Without
    bounded delivery, child-output and control writes run from the run task.
    With bounded delivery, opening, child-output writes and session
    close run on the original daemon worker, which keeps them ordered.

    An adapter emits its opening framing as the session is constructed, so it
    is already written when :meth:`OutputSink.open_session` returns; the
    execution layer offers no framing hook and never reaches into an adapter's
    internals. :attr:`log` is therefore a pure accessor. A session may expose an
    optional ``redirects_echo`` boolean attribute; when it is ``False``, the
    shared lifecycle leaves echoed output on the caller's original destinations
    while the session still handles its terminal annotation. Sessions without
    this hint continue to route echoed output through :attr:`log`.

    A session deferring work beyond close may expose ``wait_settled()``.
    The bounded worker calls it after close and retains its permit until it
    returns. Sessions without this optional method settle on close. Inline
    callers never wait for deferred publication.

    A session that redirects echo must flush :attr:`log` after writing each
    framing block, both when it opens and when it closes. Echo detects a
    ``buffer`` attribute on the destination and writes the child's raw bytes
    below the text layer, flushing that buffer itself; without the framing
    flush, a buffered custom text destination can surface child output before
    the group opening or stop-commands frame that was meant to precede it.
    """

    @property
    def log(self) -> typ.IO[str]:
        """The ordered parent-facing log destination for this run.

        Mirrored child output and run diagnostics are routed through this one
        writer so their relative order in the log is the order the adapter
        received them. Implementations may back it with the parent's stderr
        or a caller-supplied sink. A session that opts out of echo redirection
        with ``redirects_echo = False`` still uses this writer for its own
        workflow commands.

        Returns
        -------
        IO[str]
            A writable text destination.
        """

    def close(self, outcome: SessionOutcome) -> None:
        """Finish the session, emitting any terminal framing and annotation.

        Implementations must be idempotent: a second call with any outcome
        performs no further writes and swallows no error twice. This is the
        only method that may emit failure annotations. With bounded delivery,
        the finalizer waits behind any active sink write and the run waits only
        for the configured grace. If that write never returns, terminal
        framing may remain unfinished rather than racing the active writer.

        Parameters
        ----------
        outcome : SessionOutcome
            The terminal report for the run.
        """


class OutputSink(typ.Protocol):
    """A factory for per-run presentation sessions.

    Implementations hold only immutable configuration. All mutable state
    lives on the :class:`OutputSession` returned by
    :meth:`open_session`, which the execution layer creates fresh for every
    invocation.
    """

    def open_session(self, start: SessionStart) -> OutputSession | None:
        """Begin a presentation session for one run, or decline.

        Returning ``None`` deactivates the adapter for this run without
        affecting other runs; the execution layer then routes output exactly
        as if no sink had been supplied.

        Parameters
        ----------
        start : SessionStart
            Bounded run metadata (the display label for the group).

        Returns
        -------
        OutputSession | None
            The active session, or ``None`` when the adapter stays inactive
            for this run.
        """


__all__ = [
    "OutputSession",
    "OutputSink",
    "SessionOutcome",
    "SessionStart",
    "TerminalOutcome",
]


class _StderrSink:
    """Opt an adapter and its subclasses into bounded stderr routing."""

    __slots__ = ()
    destination: typ.IO[str] | None


@dc.dataclass(frozen=True, slots=True)
class _RoutedStart(SessionStart):
    """Keep a run's destination out of shared adapter state and display text."""

    destination: typ.IO[str] = dc.field(repr=False, compare=False)
    dynamic: bool = dc.field(repr=False, compare=False)


def _resolve_pinned_destination(start: _RoutedStart, sink: _StderrSink) -> typ.IO[str]:
    """Resolve subclass descriptors only on the admitted owner."""
    if start.dynamic:
        value = sink.destination
        if value is not None:
            return value
    return start.destination


def _pin_session_start(
    sink: OutputSink, start: SessionStart, stderr: typ.IO[str]
) -> SessionStart:
    """Snapshot a plain adapter field without entering user code on the loop."""
    if not issubclass(type(sink), _StderrSink):
        return start
    destination = inspect.getattr_static(sink, "destination", None)
    descriptor = inspect.getattr_static(type(sink), "destination", None)
    # Static lookup returns the class descriptor only when an instance
    # value does not shadow it. Never bind its __get__ on the run loop.
    dynamic = (
        destination is descriptor
        and inspect.getattr_static(type(descriptor), "__get__", None) is not None
    )
    if destination is None or dynamic:
        destination = stderr
    return _RoutedStart(start.label, start.argv, destination, dynamic)
