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

The runner holds one stop-commands state per step command processor, shared by
that step's stdout and stderr, so overlapping grouped sessions on one
destination share one lease: the first writes the group and stop command,
later sessions join without writing, and the last close releases the lease and
closes the group. Failure annotations raised
meanwhile are published after the release, in close order. An unclosed
grouped session deliberately keeps the lease open.

The sink never changes capture, success semantics, or the returned result: it
is a presentation adapter over the same destinations a run already uses. A
caller opts in with ``RunOutputOptions(sink=GitHubActionsSink())``;
``RunOutputOptions.group`` and ``RunOutputOptions.annotate_failure`` are the
zero-ceremony spelling of the same opt-in, so the workflow commands stay here
and the execution layer learns nothing about them.

Activation is environment-gated: a sink passed without ``force`` stays
inactive unless the parent runs on GitHub Actions (``GITHUB_ACTIONS=true``,
read at :meth:`open_session` time). Pass ``force=True`` to frame local runs.
"""

from __future__ import annotations

import sys
import typing as typ

from cuprum._delivery_standard import _write_standard
from cuprum.sinks._github_actions_commands import (
    _escape_data,
    _failure_annotation,
    _new_stop_token,
    _write_frame_block,
)
from cuprum.sinks._github_actions_commands import (
    _escape_property as _escape_property,  # Explicit re-export for callers.
)
from cuprum.sinks._github_actions_lease import _default_leases, _StopCommandLeases
from cuprum.sinks._github_actions_options import (
    _Annotation,
    _GitHubActionsSinkOptionsKwargs,
    _normalize_github_actions_sink_options,
    _sink_is_active,
)
from cuprum.sinks._github_actions_titles import (
    _redacted_session_titles,
    _session_titles,
)
from cuprum.sinks.base import _resolve_pinned_destination, _RoutedStart, _StderrSink

if typ.TYPE_CHECKING:
    import threading

    from cuprum.sinks.base import SessionOutcome, SessionStart

__all__ = ["GitHubActionsSession", "GitHubActionsSink"]

_GROUP_PREFIX = "::group::"
_ENDGROUP = "::endgroup::"
_STOP_PREFIX = "::stop-commands::"


class GitHubActionsSession:
    """One run's framed presentation session on GitHub Actions.

    Framing is complete the moment the session exists: the group opening and
    the stop-commands lease are written before the sink returns it, so child
    output can never appear above the group opening. The session holds that
    lease for the run's entire lifetime and closes the group with an error
    annotation when the run's terminal outcome is a failure.

    Overlapping sessions on one destination share a lease: later sessions join
    the first group without writing, and only the last close releases it and
    publishes deferred annotations. The first session's title titles the
    merged group.

    Both halves of the frame are separately switchable. A session opened with
    ``emit_group=False`` writes no group and takes no lease, but its failure
    annotation defers behind an active lease until the runner can interpret
    it. A session opened with ``emit_annotation=False`` frames normally but
    never annotates.
    """

    def __init__(
        self,
        log: typ.IO[str],
        label: str,
        *,
        annotation_label: str | _Annotation,
        leases: _StopCommandLeases | None = None,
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
        leases : _StopCommandLeases | None
            Internal coordination registry. ``None`` uses the process-wide
            registry, so sessions on one destination share a lease; tests pass
            an isolated registry.

        Raises
        ------
        TypeError
            If *annotation_label* is neither a string nor an annotation bundle.
        TimeoutError
            If the destination's lease is still publishing a frame.
        Exception
            A destination write or flush failure from the opening block,
            propagated after the failed lease retires.
        """  # ruff: ignore[docstring-extraneous-exception] - raised by the lease.
        match annotation_label:
            case str():
                annotation = _Annotation(label=annotation_label)
            case _Annotation() as supplied_annotation:
                annotation = supplied_annotation
            case _:
                msg = "annotation_label must be a str or _Annotation"
                raise TypeError(msg)
        self._bounded = annotation.bounded
        self._log = log
        self._label = label
        self._annotation_label = annotation.label
        self._emit_group = annotation.emit_group
        self._emit_annotation = annotation.emit_annotation
        self._leases = leases if leases is not None else _default_leases()
        self._closed = False
        self._settled: threading.Event | None = None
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
        self._stop_token = self._leases.acquire(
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
            ``True`` routes echoed output through the session log; ``False``
            keeps echo on its configured destinations.
        """
        return self._emit_group

    @property
    def stop_token(self) -> str:
        """The stop-commands token shielding this run's destination.

        A grouped session reports the destination lease's active token: its
        own when it opened the lease, an earlier session's when it joined. A
        group-less session reports the token drawn for it, which it never
        writes.
        """
        return self._stop_token

    def close(self, outcome: SessionOutcome) -> None:
        """Close the group, release the lease, and annotate failures.

        Only the first call writes. The final holder releases the lease and
        publishes every deferred failure annotation once, in close order.
        """
        if self._closed:
            return
        self._closed = True
        annotation = _failure_annotation(
            self._annotation_label, outcome, emit=self._emit_annotation
        )
        if self._emit_group:
            # The final holder resumes interpretation and publishes annotations.
            self._settled = self._leases.release(
                self._log,
                closing=(f"::{self._stop_token}::\n", f"{_ENDGROUP}\n"),
                annotation=annotation,
                write=self._write_frames,
            )
        elif annotation is not None:
            self._settled = self._leases.annotate(
                self._log,
                annotation=annotation,
                write=self._write_frames,
            )

    def wait_settled(self) -> None:
        """Wait for the shared lease to publish this closed session's annotation.

        Bounded delivery calls this on its worker after closing the session.
        The final participant in a group releases all waiting owners.
        """
        if self._settled is not None:
            self._settled.wait()

    def _write_frames(self, frames: tuple[str, ...]) -> None:
        """Write one framing block to the log and flush it.

        Only cooperating writers share the lease.
        """
        if self._bounded and _write_standard(self._log, "".join(frames)):
            return
        _write_frame_block(self._log, frames)


class GitHubActionsSink(_StderrSink):
    """Opt-in presentation sink for GitHub Actions CI callers.

    The sink holds only immutable configuration; every run gets a fresh
    :class:`GitHubActionsSession` from :meth:`open_session`, so one sink
    instance can serve many sequential or concurrent runs. Concurrent runs
    whose sessions share both a destination object and a lease registry share
    one stop-commands lease: the first opens a single group, later sessions
    join it without writing, and the lease shields every participant until the
    last close. Failure annotations raised meanwhile are published after the
    release, in close order. Hand concurrent runs the same stream instance and
    registry; separate wrappers over one stream, or separate registries over
    one stream, are not recognized as sharing a lease.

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
    leases:
        Internal coordination registry. ``None`` uses the process-wide one;
        sessions coordinate only when they share the destination and it.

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
        self.leases = settings.leases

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

        Raises
        ------
        TimeoutError
            If the destination's lease is still publishing a frame.
        Exception
            A destination write or flush failure from the opening block.
        """  # ruff: ignore[docstring-extraneous-exception] - raised by the session.
        if not _sink_is_active(force=self.force):
            return None
        titles = _redacted_session_titles(
            _session_titles(start, self.title, argv_title=self.argv_title),
            self.redaction,
            emit_group=self.emit_group,
            emit_annotation=self.emit_annotation,
        )
        if isinstance(start, _RoutedStart):
            log = _resolve_pinned_destination(start, self)
        else:
            log = self.destination if self.destination is not None else sys.stderr
        return GitHubActionsSession(
            log,
            titles.group,
            annotation_label=_Annotation(
                label=titles.annotation,
                bounded=isinstance(start, _RoutedStart),
                emit_group=self.emit_group,
                emit_annotation=self.emit_annotation,
            ),
            leases=self.leases,
        )
