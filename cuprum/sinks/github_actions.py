"""GitHub Actions presentation sink.

:class:`GitHubActionsSink` frames one run's parent-facing output in a workflow
command group, shields the group from workflow-command injection with a
stop-commands lease, and annotates the run when it finishes unsuccessfully.
The adapter writes GitHub Actions workflow commands — ``::group::``,
``::endgroup::``, ``::error::``, and the stop-commands bracket — through the
session's log destination so the runner surfaces them as collapsible groups
and annotations.

Framing order per run:

1. ``::group::<title>`` opens the group (the bounded run label by default).
2. The stop-commands lease opens immediately after the group command, so the
   runner processes the group command itself and then stops interpreting
   child output as workflow commands for the rest of the run.
3. The run's mirrored output and any diagnostics flow into the group.
4. At teardown the session releases the lease *before* writing
   ``::endgroup::``, so the runner processes the group command itself.
5. A failed outcome emits exactly one ``::error::`` annotation with the
   explicit ``title`` or bounded run label and a categorical detail as the
   message, after the lease has been released so the runner interprets it.

Steps 1, 2, and 4 are the *group* half of that sequence and step 5 is the
*annotation* half; ``emit_group`` and ``emit_annotation`` switch each half off
independently. A suppressed group takes its lease with it: the lease exists
only to shield an open group, so a lease with no group would silence
workflow-command interpretation for the rest of the step and show nothing for
it.

The runner holds one stop-commands state per output stream, so overlapping
grouped sessions writing to the same destination share one lease: the first
session writes the group opening and the stop command, later sessions join it
without writing, and only the last close releases the lease and closes the
group. A joining session adopts the active token, so ``stop_token`` always
reports the token actually shielding its output. Failure annotations from
sessions that close before the lease is released are deferred and published
after the release, in close order, when the runner can interpret them. A
grouped session that is never closed therefore leaves the destination's lease
open, which is deliberate: releasing it on that session's behalf would let
child output be interpreted as workflow commands again.

The sink never changes capture, success semantics, or the returned result: it
is a presentation adapter over the same destinations a run already uses. A
caller opts in per invocation with ``RunOutputOptions(sink=GitHubActionsSink())``
and opt-out is simply omitting the sink. ``RunOutputOptions.group`` and
``RunOutputOptions.annotate_failure`` are the zero-ceremony spelling of the
same opt-in: they construct this adapter with the matching toggles and store it
as the run's sink, so the workflow commands stay here and the execution layer
learns nothing about them.

Activation is environment-gated to honour that opt-in outside CI: a sink
passed without ``force`` stays inactive unless the parent process runs on
GitHub Actions (``GITHUB_ACTIONS=true``, read at :meth:`open_session` time).
Pass ``force=True`` to frame local or non-standard-runner runs deliberately.
"""

from __future__ import annotations

import dataclasses as dc
import os
import sys
import typing as typ

from cuprum.sinks._github_actions_commands import (
    _escape_data,
    _escape_property,
    _new_stop_token,
)
from cuprum.sinks._github_actions_lease import (
    _acquire_grouped_lease,
    _release_grouped_lease,
    _submit_annotation,
)
from cuprum.sinks._github_actions_options import (
    _GitHubActionsSinkOptionsKwargs,
    _normalize_github_actions_sink_options,
)
from cuprum.sinks._github_actions_titles import (
    _redacted_session_titles,
    _session_titles,
)
from cuprum.sinks.base import (
    SessionOutcome,
    SessionStart,
    TerminalOutcome,
)

__all__ = ["GitHubActionsSession", "GitHubActionsSink"]

_GROUP_PREFIX = "::group::"
_ENDGROUP = "::endgroup::"
_ERROR_PREFIX = "::error "
_STOP_PREFIX = "::stop-commands::"
_GITHUB_ACTIONS_ENV = "GITHUB_ACTIONS"
_GITHUB_ACTIONS_TRUE = "true"


@dc.dataclass(frozen=True, slots=True)
class _Annotation:
    """Carry an annotation title and its independent framing toggles.

    Keep the error title separate from the group label, which may contain argv.
    """

    label: str
    emit_group: bool = True
    emit_annotation: bool = True


def _stderr() -> typ.IO[str]:
    """Return the parent's stderr as the default workflow-command stream."""
    return sys.stderr


class GitHubActionsSession:
    """One run's framed presentation session on GitHub Actions.

    Framing is complete the moment the session exists: the group opening and
    the stop-commands lease are written before the sink returns it, so child
    output can never appear above the group opening. The session holds that
    lease for the run's entire lifetime and closes the group with an error
    annotation when the run's terminal outcome is a failure.

    Overlapping sessions that write to the same destination share one lease.
    The first grouped session writes the group opening and the stop command
    under its own token; later sessions join that lease, write nothing, and
    report the active token through :attr:`stop_token`. The last session to
    close releases the lease, writes ``::endgroup::``, and publishes every
    deferred failure annotation in close order. The first group title therefore
    titles the merged group, and only that close ends it.

    Both halves of that frame are separately switchable. A session opened with
    ``emit_group=False`` writes no group command and takes no lease — it is a
    plain pass-through destination that may still annotate. Its failure
    annotation is deferred behind an active lease on the same destination and
    published when that lease is released, because the runner would ignore it
    inside the lease. A session opened with ``emit_annotation=False`` frames
    normally but never annotates.
    """

    def __init__(
        self,
        log: typ.IO[str],
        label: str,
        *,
        annotation_label: str | _Annotation,
    ) -> None:
        """Frame the run: the group opening, then the stop-commands lease.

        Parameters
        ----------
        log : typ.IO[str]
            The parent-facing destination for the framing and framed output.
        label : str
            The group title. Bounded by the caller and escaped here.
        annotation_label : str | _Annotation
            A string keeps the original direct-construction API and becomes
            the failure annotation title. The adapter passes a private bundle
            to include both framing toggles. The annotation title remains
            separate from *label* so a group titled with argv never republishes
            those arguments in an annotation.

        Raises
        ------
        TypeError
            If *annotation_label* is neither a string nor an annotation bundle.
        """
        match annotation_label:
            case str():
                annotation = _Annotation(label=annotation_label)
            case _Annotation() as supplied_annotation:
                annotation = supplied_annotation
            case _:
                msg = "annotation_label must be a str or _Annotation"
                raise TypeError(msg)
        self._log = log
        self._label = label
        self._annotation_label = annotation.label
        self._emit_group = annotation.emit_group
        self._emit_annotation = annotation.emit_annotation
        self._closed = False
        token = _new_stop_token()
        self._stop_token = token
        if not annotation.emit_group:
            return
        # The lease opens *inside* the group, after the ``::group::`` command,
        # so the runner processes that command itself and then stops
        # interpreting child output as workflow commands for the rest of the
        # run. Both frames are flushed together before this constructor returns;
        # child echo writes raw bytes through ``log.buffer`` and flushes it
        # immediately, so a buffered text destination would otherwise surface
        # child output above the protective frame. When another grouped session
        # already shields this destination, the opening block is not written
        # and this session adopts that lease's token.
        self._stop_token = _acquire_grouped_lease(
            log,
            token,
            opening=(
                f"{_GROUP_PREFIX}{_escape_data(self._label)}\n",
                f"{_STOP_PREFIX}{token}\n",
            ),
            write=self._write_frames,
        )

    @property
    def log(self) -> typ.IO[str]:
        """The ordered parent-facing log destination for this run."""
        return self._log

    @property
    def redirects_echo(self) -> bool:
        """Whether echoed child output uses this session's log.

        Returns
        -------
        bool
            ``True`` routes echoed output through the session log so it appears
            inside the group. ``False`` keeps echo on its configured
            destinations while workflow commands continue to use the session
            log.
        """
        return self._emit_group

    @property
    def stop_token(self) -> str:
        """The stop-commands token shielding this run's destination.

        A grouped session reports the destination lease's active token, which
        is its own token when it opened the lease and an earlier session's
        token when it joined one. A group-less session reports the token drawn
        for it, which it never writes: the alternative would make the
        property's contract depend on the toggle.
        """
        return self._stop_token

    def close(self, outcome: SessionOutcome) -> None:
        """Close the group, release the lease, and annotate failures.

        Idempotent: only the first call writes. A grouped close releases this
        session's share of the destination lease; the final holder also writes
        the lease release and ``::endgroup::``, then publishes every failure
        annotation deferred while the lease was active, including its own. A
        non-zero exit (or a timeout/cancellation/error without an exit code)
        therefore annotates exactly once, after the release so the runner
        processes it.
        """
        if self._closed:
            return
        self._closed = True
        annotation = self._failure_annotation(outcome)
        if self._emit_group:
            # Release the lease *before* closing the group: the endgroup
            # command itself must be interpreted by the runner, so it has to
            # be written after the stop-commands bracket has ended. The runner
            # resumes on reading the token as a command of its own, so this is
            # ``::<token>::``, not the stop command repeated. Flushing here
            # keeps the terminal frame ahead of any raw child bytes that still
            # reach ``log.buffer`` before the session is collected. A session
            # that is not the final holder writes nothing and defers its
            # annotation to the final holder's close.
            _release_grouped_lease(
                self._log,
                closing=(
                    f"::{self._stop_token}::\n",
                    f"{_ENDGROUP}\n",
                ),
                annotation=annotation,
                write=self._write_frames,
            )
            return
        if annotation is not None:
            _submit_annotation(
                self._log,
                annotation=annotation,
                write=self._write_frames,
            )

    def _write_frames(self, frames: tuple[str, ...]) -> None:
        """Write one framing block to the log and flush it.

        Echo writes a binary-capable destination through ``log.buffer`` and
        flushes that buffer immediately, bypassing the text layer. A buffered
        text destination therefore has to be flushed when a framing block is
        complete, or the runner can read child bytes before the workflow
        command that was meant to precede them. One flush per block publishes
        the block at the flush that ends it, without changing child echo.

        Cooperating sessions that share a destination are serialized by that
        destination's lease while a block is written, so their framing blocks
        cannot interleave. A writer that shares the stream without going
        through the lease can still interleave between a block's writes, and a
        failed flush leaves the bytes already written in the destination. That
        is an ordering guarantee between cooperating sessions, not atomicity
        against every writer.

        Parameters
        ----------
        frames : tuple[str, ...]
            Complete workflow-command lines to append to the log.

        Notes
        -----
        Nothing is flushed when *frames* is empty, so an annotation-only
        session with no framing writes performs no destination I/O at all.
        """
        if not frames:
            return
        for frame in frames:
            self._log.write(frame)
        self._log.flush()

    def _failure_annotation(
        self,
        outcome: SessionOutcome,
    ) -> tuple[str, ...] | None:
        """Build the failed run's annotation block, or ``None`` when none is due.

        The title is the explicit non-empty title after configured redaction,
        or the session's bounded annotation label when no title is set. It is
        independent of an argv-derived group title. The message contains only
        categorical detail, never exception text.

        Returns
        -------
        tuple[str, ...] | None
            One workflow-command frame for a failed run with annotations
            enabled, otherwise ``None``.
        """
        if not self._emit_annotation:
            return None
        if outcome.outcome == TerminalOutcome.EXIT_ZERO:
            return None
        title = _escape_property(self._annotation_label)
        detail = outcome.detail or outcome.outcome.value
        message = _escape_data(detail)
        return (f"{_ERROR_PREFIX}title={title}::{message}\n",)


class GitHubActionsSink:
    """Opt-in presentation sink for GitHub Actions CI callers.

    The sink holds only immutable configuration; every run gets a fresh
    :class:`GitHubActionsSession` from :meth:`open_session`, so one sink
    instance can serve many sequential or concurrent runs. Concurrent runs
    whose sessions share a destination object also share one stop-commands
    lease: the first grouped session opens a single group and later sessions
    join it without writing, so the lease shields every participant until the
    last one closes. Failure annotations raised while that lease is active are
    published after the release, in close order. Coordination is keyed by the
    destination object, so hand concurrent runs the same stream instance;
    separate wrappers over one underlying stream are not recognised as the
    same runner-visible destination.

    ``emit_group`` and ``emit_annotation`` independently control whether the
    session writes the collapsible group frame and failure annotation.
    Single-command groups default to the bounded run label; pipelines use
    ``pipeline``. ``title`` overrides that label, while ``argv_title=True``
    explicitly opts into a plain space-joined command line.

    Parameters
    ----------
    destination:
        Writable text stream receiving the workflow commands and framed
        output. Defaults to the parent's stderr, matching where GitHub
        Actions reads workflow commands from.
    title:
        Optional explicit label for group and failure annotation. The
        single-command default is the bounded label
        (``"<project>: <program>"``). ``title`` wins over ``argv_title``. The
        annotation uses ``title or start.label``, so an empty title leaves the
        group empty and uses the bounded label for the annotation. Configured
        redaction precedes escaping; escaping does not redact.
    force:
        Activate the sink even when the parent process does not run on
        GitHub Actions. Intended for local reproduction of CI framing and
        non-standard runners; when ``False`` (the default) the sink defers
        to the environment check.
    emit_group:
        Whether a session writes the group commands and their stop-commands
        lease. ``False`` leaves the run's log destination unframed, which is
        what ``RunOutputOptions(annotate_failure=True)`` asks for: an
        annotation without collapsible logs.
    emit_annotation:
        Whether a failed outcome emits its ``::error::`` annotation. ``False``
        keeps the framing and drops the annotation, which is what
        ``RunOutputOptions(group=True)`` asks for.
    argv_title:
        Whether to use the full program and arguments as the group title when
        ``title`` is not supplied. The values are joined with plain spaces and
        no shell quoting, and the title is written before the child starts,
        regardless of echo or capture settings. Arguments can contain
        secrets; leave this disabled unless their disclosure in the job log is
        intentional.
    redaction:
        Optional policy for every emitted group and annotation title, including
        the bounded fallback label, applied before workflow-command escaping.
        Defaults to ``None``. Mirrored child output is unchanged.

    Raises
    ------
    TypeError
        If ``emit_group``, ``emit_annotation`` or ``argv_title`` is not a
        ``bool``. These flags control workflow output, so a merely truthy value
        would change what the job log receives.
    """

    def __init__(
        self,
        destination: typ.IO[str] | None = None,
        **options: typ.Unpack[_GitHubActionsSinkOptionsKwargs],
    ) -> None:
        """Store validated settings without writing workflow output."""
        settings = _normalize_github_actions_sink_options(options)
        self.destination = destination
        self.title = settings.title
        self.force = settings.force
        self.emit_group = settings.emit_group
        self.emit_annotation = settings.emit_annotation
        self.argv_title = settings.argv_title
        self.redaction = settings.redaction

    def open_session(self, start: SessionStart) -> GitHubActionsSession | None:
        """Open a framed session for one run.

        Parameters
        ----------
        start : SessionStart
            Bounded run metadata. ``start.label`` titles the group by default
            and titles failure annotations. ``start.argv`` is used for the
            group only when ``argv_title=True`` and no explicit ``title`` was
            supplied.

        Returns
        -------
        GitHubActionsSession | None
            The active session, or ``None`` when the sink stays inactive: the
            parent process is not GitHub Actions (``GITHUB_ACTIONS`` unset or
            not ``true``) and ``force`` was not requested. An inactive sink
            writes nothing and the run keeps its plain destinations.
        """
        if not self._is_active():
            return None
        titles = _redacted_session_titles(
            _session_titles(start, self.title, argv_title=self.argv_title),
            self.redaction,
            emit_group=self.emit_group,
            emit_annotation=self.emit_annotation,
        )
        log = self.destination if self.destination is not None else _stderr()
        return GitHubActionsSession(
            log,
            titles.group,
            annotation_label=_Annotation(
                label=titles.annotation,
                emit_group=self.emit_group,
                emit_annotation=self.emit_annotation,
            ),
        )

    def _is_active(self) -> bool:
        """Check activation against the current parent environment."""
        # A reused sink must observe environment changes between runs.
        return self.force or (
            os.environ.get(_GITHUB_ACTIONS_ENV) == _GITHUB_ACTIONS_TRUE
        )
