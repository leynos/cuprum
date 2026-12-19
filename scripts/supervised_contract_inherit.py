"""Run a supervised command with the caller's real descriptors inherited.

Both contract-verification scripts check the same thing: a supervised run that
is handed *our* stdout and stderr descriptors really writes into them, and its
descendants keep writing into them while cleanup runs. That check needs the
process's own descriptors redirected to a pipe for the duration of one run, and
redirected back however the run ends — including when the run raises.

It lives here rather than in either script because the two scripts are separate
entry points that must not import each other, and because getting the redirect
wrong is invisible until a later case reads the wrong descriptor.

Only the standard library is imported, and nothing here imports ``cuprum``: the
caller supplies the run as a thunk.
"""

from __future__ import annotations

import os
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ExecutionContext


def run_with_inherited_output(run: cabc.Callable[[], typ.Any]) -> tuple[typ.Any, str]:
    """Run *run* with stdout and stderr redirected into a pipe, and read it back.

    Both real descriptors are saved, redirected to one pipe, and restored in a
    ``finally`` that also closes the pipe's write end, so a failure inside
    *run* leaves the process's descriptors as it found them. Every descriptor
    is closed by the frame that acquired it, so a run that raises releases the
    read end too rather than leaking it with the exception.

    Parameters
    ----------
    run:
        A zero-argument callable that performs the supervised run and returns
        its result. It must not touch the process's descriptors itself.

    Returns
    -------
    tuple[typing.Any, str]
        Whatever *run* returned, and everything written to the inherited
        descriptors, decoded as UTF-8 with replacement.
    """
    read_fd, write_fd = os.pipe()
    try:
        # Each descriptor is guarded by the frame that acquires it, so a failure
        # partway through the setup releases only what actually exists. The
        # read end is closed by the outer frame: the read happens after the
        # redirection is undone, and a run that raises must not leak it.
        saved_out = os.dup(1)
        try:
            saved_err = os.dup(2)
            try:
                os.dup2(write_fd, 1)
                os.dup2(write_fd, 2)
                os.close(write_fd)
                write_fd = -1
                result = run()
            finally:
                os.dup2(saved_out, 1)
                os.dup2(saved_err, 2)
                os.close(saved_err)
        finally:
            os.close(saved_out)
        data = os.read(read_fd, 65536).decode("utf-8", "replace")
        return result, data
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


def supervised_context(
    *,
    env: dict[str, str],
    timeout: float | None = None,
) -> ExecutionContext:
    """Return a supervised context with the caller-supplied environment.

    Parameters
    ----------
    env : dict[str, str]
        Environment variables passed to the supervised command.
    timeout : float | None, optional
        The run's timeout in seconds, or ``None`` for no deadline.

    Returns
    -------
    ExecutionContext
        A context selecting ``ProcessGroupPolicy.SUPERVISE_DESCENDANTS``.
    """
    from cuprum import ExecutionContext, ProcessGroupPolicy

    return ExecutionContext(
        process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
        cancel_grace=0.2,
        env=env,
        timeout=timeout,
    )


def require(*, condition: bool, message: str) -> None:
    """Raise ``SystemExit`` unless *condition* holds.

    Parameters
    ----------
    condition : bool
        The condition that must hold.
    message : str
        The process-exit message used when the condition is false.

    Raises
    ------
    SystemExit
        If *condition* is false.
    """
    if not condition:
        raise SystemExit(message)


def is_running(pid: int) -> bool:
    """Report whether *pid* still names a live process.

    Parameters
    ----------
    pid : int
        The process identifier to probe with a null signal.

    Returns
    -------
    bool
        ``True`` when the process exists, ``False`` when it is gone.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def require_dead(pid: int, context: str) -> None:
    """Fail unless *pid* is already gone.

    Parameters
    ----------
    pid : int
        The worker process identifier to check.
    context : str
        A description of the run used in the failure message.

    Raises
    ------
    SystemExit
        If *pid* is still running.
    """  # ruff: ignore[docstring-extraneous-exception] - SystemExit is raised by require.
    require(
        condition=not is_running(pid),
        message=f"{context} must be dead when the run returns",
    )


__all__ = [
    "is_running",
    "require",
    "require_dead",
    "run_with_inherited_output",
    "supervised_context",
]
