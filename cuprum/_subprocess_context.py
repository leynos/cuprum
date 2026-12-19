"""Context and working-directory helpers for subprocess execution.

This module gathers the shared, context-aware utilities used when spawning
subprocesses, so the single-command and pipeline spawn paths stay in
agreement:

- ``_cwd_arg`` is the canonical conversion of an optional working directory
  into the ``cwd`` argument accepted by ``asyncio.create_subprocess_exec``,
  used by both the single-command and pipeline spawn sites.
- ``_ownership_spawn_kwargs`` and ``_owns_process_group`` turn a
  ``ProcessGroupPolicy`` into the spawn keyword it implies and the fact it
  records, and are the only place either decision is made.
- ``_event_cwd`` renders the directory an *event* reports, and
  ``_execution_cwd`` the absolute base a *relative* executable binding is
  anchored at; the two are kept apart because only resolution needs the
  absolute form.
- ``_resolve_timeout`` resolves the effective timeout from the explicit,
  per-call execution-context, and ambient scoped values, in that order.
- ``_sh_module`` and ``_current_context`` are lazy-import shims that break the
  circular imports between this module and ``cuprum.sh``/``cuprum.context``.
"""

from __future__ import annotations

import logging
import os
import sys
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    from cuprum.context import CuprumContext
    from cuprum.sh import (
        BytesCommandResult,
        CapturedResult,
        CommandResult,
        ExecutionContext,
        TimeoutExpired,
    )

# Imported at runtime, not under ``TYPE_CHECKING``: the enum is the parameter
# type of the helpers below and the value the platform guard compares against,
# so the name must resolve whenever either is called. ``cuprum.sh.execution``
# imports only ``cuprum.context``, so this does not close a cycle back into the
# module that imports these helpers.
from cuprum.sh.execution import ProcessGroupPolicy

_LOGGER = logging.getLogger(__name__)


class _OwnershipSpawnKwargs(typ.TypedDict, total=False):
    """Spawn keyword arguments a process-group policy implies."""

    start_new_session: bool


def _cwd_arg(cwd: str | Path | None) -> str | None:
    """Return the ``cwd`` argument for ``asyncio.create_subprocess_exec``."""
    return str(cwd) if cwd is not None else None


def _owns_process_group(policy: ProcessGroupPolicy) -> bool:
    """Report whether ``policy`` asks the run to own its child's group."""
    return policy is ProcessGroupPolicy.OWN_GROUP


def _supervises_descendants(policy: ProcessGroupPolicy) -> bool:
    """Report whether ``policy`` asks for a per-run descendant supervisor."""
    return policy is ProcessGroupPolicy.SUPERVISE_DESCENDANTS


def _require_posix_process_groups(policy: ProcessGroupPolicy) -> None:
    """Refuse ``OWN_GROUP`` where POSIX process groups do not exist.

    Raises
    ------
    ValueError
        If an owning policy is requested on a platform without POSIX groups.
    """
    if policy is not ProcessGroupPolicy.OWN_GROUP or os.name == "posix":
        return
    msg = (
        "ProcessGroupPolicy.OWN_GROUP requires POSIX process groups, "
        f"which are unavailable on this platform (os.name={os.name!r})"
    )
    raise ValueError(msg)


def _refuse_supervision(message: str) -> typ.NoReturn:
    """Record why supervision is unavailable, then raise the refusal."""
    _LOGGER.warning("cuprum.supervisor_unavailable reason=%s", message)
    raise ValueError(message)


def _require_linux() -> None:
    """Refuse the supervised policy off Linux.

    Raises
    ------
    ValueError
        If the supervised policy is requested on another platform.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError is raised by _refuse_supervision.
    if sys.platform.startswith("linux"):
        return
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS requires Linux child "
        "subreaper support, which is unavailable on this platform "
        f"(sys.platform={sys.platform!r})"
    )
    _refuse_supervision(msg)


def _require_memfd() -> None:
    """Refuse the supervised policy where its spawn descriptor cannot exist.

    Raises
    ------
    ValueError
        If the platform lacks ``os.memfd_create``.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError is raised by _refuse_supervision.
    if hasattr(os, "memfd_create"):
        return
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS requires "
        "os.memfd_create to pass the spawn descriptor to its supervisor"
    )
    _refuse_supervision(msg)


def _require_linux_supervision(policy: ProcessGroupPolicy) -> None:
    """Refuse the supervised policy where its Linux facilities are absent."""
    if policy is not ProcessGroupPolicy.SUPERVISE_DESCENDANTS:
        return
    _require_linux()
    _require_memfd()


def _validate_process_group_platform(policy: ProcessGroupPolicy) -> None:
    """Refuse a policy the current platform cannot honour.

    The refusal happens before any child exists, so a caller asking for a
    guarantee it cannot have learns that from the exception rather than from a
    descendant that outlived its run. ``OWN_GROUP`` needs POSIX process groups;
    the supervised policy needs Linux child-subreaper support and a memfd for
    its spawn descriptor.

    Raises
    ------
    ValueError
        If the platform cannot provide the guarantee the policy names.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError propagates from the requirement helpers.
    _require_posix_process_groups(policy)
    _require_linux_supervision(policy)


def reject_unsupported_supervision(
    policy: ProcessGroupPolicy,
    *,
    entry_point: str,
) -> None:
    """Reject the supervised policy at an entry point that does not implement it.

    The policy is scoped to ``run()`` / ``run_sync()`` and their byte
    counterparts. Accepting it on a line stream, a pipeline, an owned handle,
    or a detached launch would silently deliver no supervision, which is the
    one outcome the policy's design rules out.

    Parameters
    ----------
    policy : ProcessGroupPolicy
        The process-group policy the caller requested.
    entry_point : str
        The public entry-point name reported in the refusal message.

    Raises
    ------
    ValueError
        If *policy* is ``SUPERVISE_DESCENDANTS``.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError is raised by _refuse_supervision.
    if not _supervises_descendants(policy):
        return
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS is not supported by "
        f"{entry_point}; use SafeCmd.run() or SafeCmd.run_sync()"
    )
    _refuse_supervision(msg)


def _ownership_spawn_kwargs(
    policy: ProcessGroupPolicy,
) -> _OwnershipSpawnKwargs:
    """Return the spawn keywords ``policy`` implies for a child process.

    ``INHERIT`` implies none, leaving the child in the parent's process group
    and session exactly as before. ``OWN_GROUP`` implies ``start_new_session``,
    which makes the child the leader of a new session and process group on
    POSIX. ``SUPERVISE_DESCENDANTS`` implies none here: its supervisor is
    spawned in the caller's session, and the command it starts inherits that
    session rather than becoming a group leader.

    Returns
    -------
    _OwnershipSpawnKwargs
        The keyword arguments to pass to the spawn call, empty for
        ``INHERIT`` and ``SUPERVISE_DESCENDANTS``.

    Raises
    ------
    ValueError
        If the policy's guarantee is unavailable on this platform.
    """  # ruff: ignore[docstring-extraneous-exception] - ValueError propagates from _validate_process_group_platform.
    _validate_process_group_platform(policy)
    if not _owns_process_group(policy):
        return {}
    # The child becomes a session and process-group leader, so its group is
    # addressed by its own process identifier: no lookup is needed, and the
    # identifier can never name the caller's own group.
    return {"start_new_session": True}


class _ShModule(typ.Protocol):
    """Structural view of the ``cuprum.sh`` members reached lazily.

    The names below are the ones accessed through :func:`_sh_module`:
    ``CommandResult``, ``CapturedResult``, and ``BytesCommandResult`` in
    ``cuprum._subprocess_execution``, where the run's mode picks between them,
    ``TimeoutExpired`` in ``cuprum._subprocess_timeout``, and
    ``StdinSourceError`` in ``cuprum._subprocess_stdin_errors``, so naming
    them keeps the lazy-import shim typed without reintroducing the import
    cycle.
    """

    CommandResult: type[CommandResult]
    CapturedResult: type[CapturedResult]
    BytesCommandResult: type[BytesCommandResult]
    TimeoutExpired: type[TimeoutExpired]
    StdinSourceError: type[Exception]


def _sh_module() -> _ShModule:
    """Lazy import sh module to avoid circular imports."""
    from cuprum import sh

    # ty models module attributes as read-only, so a module object never
    # matches a protocol structurally; the cast records the checked surface
    # instead of widening the return type to ``Any``.
    return typ.cast("_ShModule", sh)


def _current_context() -> CuprumContext:
    """Get the current context via lazy import to avoid circular imports."""
    from cuprum.context import current_context

    return current_context()


def _event_cwd(cwd: str | Path | None) -> Path | None:
    """Return the working directory an *event* reports: the configured one.

    Both observation builders record the run's directory on ``ExecEvent.cwd``
    (and, through the adapters, as ``cuprum_cwd`` / ``cuprum.cwd``). That field
    is a report of what the caller configured, not a resolution input, so it is
    never anchored against the process directory. Anchoring it here would make
    the event disagree with both the caller and the spawn — the spawn receives
    the same directory through :func:`_cwd_arg`.

    "Configured directory" means the value the caller passed, represented as a
    :class:`~pathlib.Path` — not a verbatim copy of their string. ``Path``
    normalizes lexical detail such as a trailing ``/`` or a ``./`` segment, so
    this is the caller's *directory*, faithfully, rather than their spelling of
    it; a caller comparing strings should not expect their bytes back.

    Only *resolution* needs the absolute form, which is what
    :func:`_execution_cwd` exists for. Keeping the two side by side states the
    distinction once, where a reader comparing them will find it.

    Returns
    -------
    Path | None
        The caller's directory as configured, or ``None`` when they named none.
    """
    return None if cwd is None else Path(cwd)


def _execution_cwd(cwd: str | Path | None) -> Path | None:
    """Return the directory a *relative* binding may be anchored at, absolutely.

    A caller may supply the working directory relative to the process's own, and
    a relative binding is anchored at it. Composing those naively yields a
    relative ``argv[0]``, which the child then resolves against the very
    directory it was already anchored to — applying the same prefix a second
    time. The child would execute one file while ``resolved_path`` named
    another, disagreeing exactly where a caller audits which file ran.

    Anchoring here makes the composed path absolute, so it is anchored once, by
    us, and the child cannot re-anchor it. The spawn keeps its own spelling of
    the same directory, which is what ``_cwd_arg`` already renders. ``""`` falls
    through as any relative spelling does — ``Path("")`` is ``Path(".")`` — and
    that answer is unobservable because ``asyncio`` refuses an empty ``cwd``
    before a child starts; it is left as it falls rather than mapped to ``None``,
    which would claim the caller named no directory when they named one.

    Returns
    -------
    Path | None
        The absolute anchoring base, or ``None`` when *cwd* is ``None``, since
        an unspecified working directory means the process's own and both
        consumers already apply that.
    """
    if cwd is None:
        return None
    path = Path(cwd)
    if path.is_absolute():
        return path
    return Path.cwd() / path


def _resolve_timeout(
    *,
    timeout: float | None,
    context: ExecutionContext | None,
) -> float | None:
    """Resolve the effective timeout from explicit, context, and scoped values."""
    if timeout is not None:
        return timeout
    if context is not None and context.timeout is not None:
        return context.timeout
    return _current_context().timeout
